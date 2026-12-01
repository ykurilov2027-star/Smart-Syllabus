import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator
from uuid import uuid4

from app.errors import StorageConflict
from app.models import StoredRecord, SyllabusExtraction, SyllabusRevision
from app.telemetry import log_event


class SQLiteStorage:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as connection:
            if str(self.path) != ":memory:":
                connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS syllabus_records (
                    record_id TEXT PRIMARY KEY,
                    result_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(syllabus_records)")
            }
            migrations = {
                "revision": "INTEGER NOT NULL DEFAULT 1",
                "provider_kind": "TEXT NOT NULL DEFAULT 'mock'",
                "confirmed": "INTEGER NOT NULL DEFAULT 0",
                "validation_signals_json": "TEXT NOT NULL DEFAULT '[]'",
                "idempotency_key": "TEXT",
            }
            for name, definition in migrations.items():
                if name not in columns:
                    connection.execute(
                        f"ALTER TABLE syllabus_records ADD COLUMN {name} {definition}"
                    )
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS
                    idx_syllabus_records_idempotency_key
                ON syllabus_records (idempotency_key)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS syllabus_record_history (
                    record_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    result_json TEXT NOT NULL,
                    saved_at TEXT NOT NULL,
                    confirmed INTEGER NOT NULL,
                    provider_kind TEXT NOT NULL,
                    validation_signals_json TEXT NOT NULL,
                    PRIMARY KEY (record_id, revision)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS llm_daily_usage (
                    usage_date TEXT PRIMARY KEY,
                    call_count INTEGER NOT NULL,
                    spent_usd REAL NOT NULL,
                    reserved_usd REAL NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS model_cache (
                    cache_key TEXT PRIMARY KEY,
                    result_json TEXT NOT NULL,
                    provider_kind TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                )
                """
            )
            legacy = connection.execute(
                """
                SELECT record_id, result_json, created_at, revision, confirmed,
                       provider_kind, validation_signals_json
                FROM syllabus_records
                WHERE NOT EXISTS (
                    SELECT 1 FROM syllabus_record_history history
                    WHERE history.record_id = syllabus_records.record_id
                )
                """
            ).fetchall()
            for row in legacy:
                connection.execute(
                    """
                    INSERT INTO syllabus_record_history (
                        record_id, revision, result_json, saved_at, confirmed,
                        provider_kind, validation_signals_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["record_id"],
                        row["revision"],
                        row["result_json"],
                        row["created_at"],
                        row["confirmed"],
                        row["provider_kind"],
                        row["validation_signals_json"],
                    ),
                )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def check(self) -> bool:
        try:
            with self._connection() as connection:
                connection.execute("SELECT 1").fetchone()
            return True
        except (sqlite3.Error, OSError):
            return False

    def reserve_llm_call(
        self,
        usage_date: str,
        max_calls: int,
        max_daily_usd: float,
        reserve_usd: float,
    ) -> bool:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT call_count, spent_usd, reserved_usd
                FROM llm_daily_usage WHERE usage_date = ?
                """,
                (usage_date,),
            ).fetchone()
            if row is None:
                calls, spent, reserved = 0, 0.0, 0.0
            else:
                calls, spent, reserved = (
                    row["call_count"],
                    row["spent_usd"],
                    row["reserved_usd"],
                )
            if calls >= max_calls or spent + reserved + reserve_usd > max_daily_usd:
                return False
            connection.execute(
                """
                INSERT INTO llm_daily_usage (usage_date, call_count, spent_usd, reserved_usd)
                VALUES (?, 1, 0, ?)
                ON CONFLICT(usage_date) DO UPDATE SET
                    call_count = call_count + 1,
                    reserved_usd = reserved_usd + excluded.reserved_usd
                """,
                (usage_date, reserve_usd),
            )
        return True

    def settle_llm_call(self, usage_date: str, reserved_usd: float, actual_usd: float) -> None:
        with self._connection() as connection:
            connection.execute(
                """
                UPDATE llm_daily_usage
                SET reserved_usd = MAX(0, reserved_usd - ?),
                    spent_usd = spent_usd + ?
                WHERE usage_date = ?
                """,
                (reserved_usd, actual_usd, usage_date),
            )

    def get_cached_result(
        self,
        cache_key: str,
        request_id: str,
    ) -> tuple[SyllabusExtraction, str] | None:
        now = datetime.now(timezone.utc)
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT result_json, provider_kind, expires_at
                FROM model_cache WHERE cache_key = ?
                """,
                (cache_key,),
            ).fetchone()
        if row is None:
            return None
        if datetime.fromisoformat(row["expires_at"]) <= now:
            self.invalidate_cached_result(cache_key)
            return None
        log_event(request_id, "cache", "Cache hit")
        return (
            SyllabusExtraction.model_validate(json.loads(row["result_json"])),
            row["provider_kind"],
        )

    def put_cached_result(
        self,
        cache_key: str,
        result: SyllabusExtraction,
        provider_kind: str,
        ttl_s: int,
    ) -> None:
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        expires_at = now.timestamp() + ttl_s
        expires_iso = datetime.fromtimestamp(expires_at, timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute(
                "DELETE FROM model_cache WHERE expires_at <= ?",
                (now_iso,),
            )
            connection.execute(
                """
                INSERT INTO model_cache (
                    cache_key, result_json, provider_kind, expires_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    result_json = excluded.result_json,
                    provider_kind = excluded.provider_kind,
                    expires_at = excluded.expires_at
                """,
                (cache_key, result.model_dump_json(), provider_kind, expires_iso),
            )

    def invalidate_cached_result(self, cache_key: str) -> None:
        with self._connection() as connection:
            connection.execute(
                "DELETE FROM model_cache WHERE cache_key = ?",
                (cache_key,),
            )

    def clear_cache(self) -> None:
        with self._connection() as connection:
            connection.execute("DELETE FROM model_cache")

    def save(
        self,
        result: SyllabusExtraction,
        request_id: str,
        record_id: str | None = None,
        *,
        provider_kind: str = "mock",
        validation_signals: list[str] | None = None,
        idempotency_key: str | None = None,
    ) -> StoredRecord:
        record_id = record_id or str(uuid4())
        created_at = datetime.now(timezone.utc)
        signals = validation_signals or []
        log_event(request_id, "storage", "Saving structured result")
        try:
            with self._connection() as connection:
                if idempotency_key:
                    existing = connection.execute(
                        "SELECT * FROM syllabus_records WHERE idempotency_key = ?",
                        (idempotency_key,),
                    ).fetchone()
                    if existing is not None:
                        return self._stored_record(existing)
                connection.execute(
                    """
                    INSERT INTO syllabus_records (
                        record_id, result_json, created_at, revision,
                        provider_kind, confirmed, validation_signals_json,
                        idempotency_key
                    ) VALUES (?, ?, ?, 1, ?, 0, ?, ?)
                    """,
                    (
                        record_id,
                        result.model_dump_json(),
                        created_at.isoformat(),
                        provider_kind,
                        json.dumps(signals),
                        idempotency_key,
                    ),
                )
                self._insert_history(
                    connection,
                    record_id,
                    1,
                    result,
                    created_at,
                    False,
                    provider_kind,
                    signals,
                )
        except sqlite3.IntegrityError as exc:
            if idempotency_key:
                existing_record = self.get_by_idempotency_key(idempotency_key, request_id)
                if existing_record is not None:
                    return existing_record
            raise StorageConflict from exc
        return StoredRecord(
            record_id=record_id,
            result=result,
            created_at=created_at,
            revision=1,
            provider_kind=provider_kind,
            confirmed=False,
            validation_signals=signals,
            idempotency_key=idempotency_key,
        )

    def get_by_idempotency_key(
        self,
        idempotency_key: str,
        request_id: str,
    ) -> StoredRecord | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM syllabus_records WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        if row is None:
            return None
        log_event(request_id, "storage", "Idempotent result found")
        return self._stored_record(row)

    def get(self, record_id: str, request_id: str) -> StoredRecord | None:
        log_event(request_id, "storage", "Reading structured result")
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM syllabus_records WHERE record_id = ?",
                (record_id,),
            ).fetchone()
        if row is None:
            return None
        return self._stored_record(row)

    def update(
        self,
        record_id: str,
        expected_revision: int,
        result: SyllabusExtraction,
        request_id: str,
        validation_signals: list[str],
        confirmed: bool,
    ) -> StoredRecord | None:
        now = datetime.now(timezone.utc)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM syllabus_records WHERE record_id = ?",
                (record_id,),
            ).fetchone()
            if row is None:
                return None
            if row["revision"] != expected_revision:
                raise StorageConflict
            revision = expected_revision + 1
            connection.execute(
                """
                UPDATE syllabus_records
                SET result_json = ?, revision = ?, confirmed = ?,
                    validation_signals_json = ?
                WHERE record_id = ? AND revision = ?
                """,
                (
                    result.model_dump_json(),
                    revision,
                    int(confirmed),
                    json.dumps(validation_signals),
                    record_id,
                    expected_revision,
                ),
            )
            self._insert_history(
                connection,
                record_id,
                revision,
                result,
                now,
                confirmed,
                row["provider_kind"],
                validation_signals,
            )
            stored = StoredRecord(
                record_id=record_id,
                result=result,
                created_at=datetime.fromisoformat(row["created_at"]),
                revision=revision,
                provider_kind=row["provider_kind"],
                confirmed=confirmed,
                validation_signals=validation_signals,
                idempotency_key=row["idempotency_key"],
            )
        log_event(request_id, "storage", "Validated result revision saved")
        return stored

    def history(self, record_id: str, request_id: str) -> list[SyllabusRevision]:
        log_event(request_id, "storage", "Reading saved result history")
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT revision, result_json, saved_at, confirmed, provider_kind,
                       validation_signals_json
                FROM syllabus_record_history
                WHERE record_id = ?
                ORDER BY revision DESC
                """,
                (record_id,),
            ).fetchall()
        return [
            SyllabusRevision(
                revision=row["revision"],
                result=SyllabusExtraction.model_validate(json.loads(row["result_json"])),
                saved_at=datetime.fromisoformat(row["saved_at"]),
                confirmed=bool(row["confirmed"]),
                provider_kind=row["provider_kind"],
                validation_signals=json.loads(row["validation_signals_json"]),
            )
            for row in rows
        ]

    @staticmethod
    def _insert_history(
        connection: sqlite3.Connection,
        record_id: str,
        revision: int,
        result: SyllabusExtraction,
        saved_at: datetime,
        confirmed: bool,
        provider_kind: str,
        validation_signals: list[str],
    ) -> None:
        connection.execute(
            """
            INSERT INTO syllabus_record_history (
                record_id, revision, result_json, saved_at, confirmed,
                provider_kind, validation_signals_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record_id,
                revision,
                result.model_dump_json(),
                saved_at.isoformat(),
                int(confirmed),
                provider_kind,
                json.dumps(validation_signals),
            ),
        )

    @staticmethod
    def _stored_record(row: sqlite3.Row) -> StoredRecord:
        return StoredRecord(
            record_id=row["record_id"],
            result=SyllabusExtraction.model_validate(json.loads(row["result_json"])),
            created_at=datetime.fromisoformat(row["created_at"]),
            revision=row["revision"],
            provider_kind=row["provider_kind"],
            confirmed=bool(row["confirmed"]),
            validation_signals=json.loads(row["validation_signals_json"]),
            idempotency_key=row["idempotency_key"],
        )
