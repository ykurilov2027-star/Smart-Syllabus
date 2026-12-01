import json
import re
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.main import create_app
from app.models import ParseRequest, Score
from app.services.syllabus_service import SyllabusService
from app.settings import Settings
from app.storage import SQLiteStorage
from app.reliability import CircuitBreaker, ClientRateLimiter, ProviderSemaphore
from app.cache import build_cache_key


def make_settings(
    tmp_path: Path,
    *,
    failure_rate: float = 0,
    failure_kind: str = "unavailable",
) -> Settings:
    return Settings(
        llm_provider="mock",
        llm_model="test-mock",
        llm_api_key=None,
        llm_timeout_s=1,
        db_path=tmp_path / "records.sqlite3",
        log_file=tmp_path / "app.log",
        app_version="test",
        mock_delay_ms=0,
        mock_failure_rate=failure_rate,
        mock_failure_kind=failure_kind,
    )


def test_api_parse_uses_mock_and_correlates_layer_logs(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    application = create_app(settings, SQLiteStorage(settings.db_path))

    with TestClient(application) as client:
        response = client.post(
            "/api/v1/syllabi/parse",
            json={
                "source_text": (
                    "Final essay due 2026-12-10. Weekly topics: Research methods. "
                    "Essay is worth 30 of 100 points."
                ),
                "case_id": "intro-course",
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"record_id", "result", "revision", "provider_kind", "confirmed"}
    assert body["revision"] == 1
    assert body["confirmed"] is False
    assert body["provider_kind"] in {"mock", "gemini_compat", "recorded"}
    assert body["result"]["deadlines"][0]["due_date"] == "2026-12-10"
    assert body["result"]["topics"][0]["title"] == "Research methods"
    assert body["result"]["scores"][0]["points"] == 30
    with TestClient(application) as client:
        stored_response = client.get(f"/api/v1/syllabi/{body['record_id']}")
    assert stored_response.status_code == 200
    assert stored_response.json()["result"] == body["result"]

    request_id = response.headers["X-Request-ID"]
    log_lines = settings.log_file.read_text(encoding="utf-8").splitlines()
    request_lines = [json.loads(line) for line in log_lines if json.loads(line).get("request_id") == request_id]
    stages = {event["stage"] for event in request_lines}
    assert {"controller", "service", "orchestration", "gateway", "provider", "storage"} <= stages
    assert all(event["request_id"] == request_id for event in request_lines)


def test_application_service_runs_without_http(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    application = create_app(settings, SQLiteStorage(settings.db_path))
    service = application.state.service

    assert isinstance(service, SyllabusService)
    response = service.parse(
        ParseRequest(
            source_text="Project demonstration on 2026-11-30. Project: 50/100 points.",
            case_id="project-course",
        ),
        request_id="direct-service-request",
    )

    assert response.result.deadlines[0].title == "Project demonstration"
    stored = application.state.storage.get(response.record_id, "direct-service-request")
    assert stored is not None
    assert stored.result.scores[0].max_points == 100


@pytest.mark.parametrize(
    ("failure_kind", "status_code", "error_kind"),
    [
        ("timeout", 504, "timeout"),
        ("rate_limit", 429, "rate_limit"),
        ("unavailable", 503, "unavailable"),
        ("invalid_json", 422, "invalid_output"),
        ("mid_stream", 422, "invalid_output"),
    ],
)
def test_mock_failures_use_unified_error_contract(
    tmp_path: Path,
    failure_kind: str,
    status_code: int,
    error_kind: str,
) -> None:
    settings = make_settings(tmp_path, failure_rate=1, failure_kind=failure_kind)
    application = create_app(settings, SQLiteStorage(settings.db_path))

    with TestClient(application) as client:
        response = client.post(
            "/api/v1/syllabi/parse",
            json={"source_text": "A course syllabus"},
        )

    assert response.status_code == status_code
    body = response.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == {"kind", "message", "retryable", "request_id"}
    assert body["error"]["kind"] == error_kind
    assert body["error"]["request_id"] == response.headers["X-Request-ID"]


def test_health_reports_mock_without_calling_model(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, failure_rate=1, failure_kind="unavailable")
    application = create_app(settings, SQLiteStorage(settings.db_path))

    with TestClient(application) as client:
        page = client.get("/")
        response = client.get("/api/health")

    assert "Smart Syllabus" in page.text
    assert response.status_code == 200
    assert response.json()["provider"] == "mock"
    assert response.json()["storage"] == "ok"
    assert response.json()["additional_component"] == "not_loaded"
    assert "llm_api_key" not in response.text.lower()
    assert response.json()["ai_enabled"] is True
    assert response.json()["circuit_breaker"] in {"closed", "open", "half_open"}


def test_secret_is_not_exposed_in_health_errors_or_logs(tmp_path: Path) -> None:
    secret = "private-" + "key-sentinel"
    settings = replace(make_settings(tmp_path), llm_api_key=secret)
    application = create_app(settings, SQLiteStorage(settings.db_path))

    with TestClient(application) as client:
        health = client.get("/api/health")
        failed = client.post(
            "/api/v1/syllabi/parse",
            json={"source_text": "Course syllabus", "case_id": "missing-case"},
        )

    assert secret not in repr(settings)
    assert secret not in health.text
    assert secret not in failed.text
    assert secret not in settings.log_file.read_text(encoding="utf-8")


def test_http_cache_bypass_forces_fresh_provider_call(tmp_path: Path) -> None:
    settings = replace(make_settings(tmp_path), cache_enabled=True)
    application = create_app(settings, SQLiteStorage(settings.db_path))
    payload = {
        "source_text": (
            "Final essay due 2026-12-10. Weekly topics: Research methods. "
            "Essay is worth 30 of 100 points."
        ),
        "case_id": "intro-course",
    }

    with TestClient(application) as client:
        first = client.post("/api/v1/syllabi/parse", json=payload)
        cached = client.post("/api/v1/syllabi/parse", json=payload)
        bypassed = client.post(
            "/api/v1/syllabi/parse",
            headers={"X-Cache-Bypass": "true"},
            json=payload,
        )

    assert first.status_code == 200
    assert first.json()["provider_kind"] == "mock"
    assert cached.status_code == 200
    assert cached.json()["provider_kind"] == "cache"
    assert bypassed.status_code == 200
    assert bypassed.json()["provider_kind"] == "mock"


def test_unknown_route_uses_unified_error_contract(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    application = create_app(settings, SQLiteStorage(settings.db_path))

    with TestClient(application) as client:
        response = client.get("/api/does-not-exist")

    assert response.status_code == 404
    body = response.json()
    assert body["error"]["kind"] == "not_found"
    assert body["error"]["request_id"] == response.headers["X-Request-ID"]


def test_sample_text_without_case_id_extracts_mock_case(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    application = create_app(settings, SQLiteStorage(settings.db_path))

    with TestClient(application) as client:
        response = client.post(
            "/api/v1/syllabi/parse",
            json={
                "source_text": (
                    "Final essay due 2026-12-10. Weekly topics: Research methods. "
                    "Essay is worth 30 of 100 points."
                )
            },
        )

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["completeness"] == "complete"
    assert result["deadlines"][0]["due_date"] == "2026-12-10"
    assert result["topics"][0]["title"] == "Research methods"
    assert result["scores"][0]["points"] == 30


def test_health_reports_503_when_storage_check_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = make_settings(tmp_path)
    storage = SQLiteStorage(settings.db_path)
    application = create_app(settings, storage)
    monkeypatch.setattr(storage, "check", lambda: False)

    with TestClient(application) as client:
        response = client.get("/api/health")

    assert response.status_code == 503
    assert response.json()["error"]["kind"] == "unavailable"


def test_settings_require_key_for_non_mock_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "gemini_compat")
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    with pytest.raises(ValueError, match="LLM_API_KEY or GEMINI_API_KEY is required"):
        Settings.from_env()


def test_settings_accept_gemini_compatibility_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "gemini_compat")
    monkeypatch.setenv("LLM_API_KEY", " ")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-logged")

    assert Settings.from_env().llm_api_key == "test-key-not-logged"


def test_settings_allow_local_compatible_provider_without_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "gemini_compat")
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:8000/v1")
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    settings = Settings.from_env()

    assert settings.llm_api_key is None
    assert settings.llm_base_url == "http://127.0.0.1:8000/v1"


def test_score_validation_rejects_points_above_maximum() -> None:
    with pytest.raises(ValidationError):
        Score(name="Exam", points=101, max_points=100)


def test_ui_config_comes_from_parse_request_schema(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    application = create_app(settings, SQLiteStorage(settings.db_path))

    with TestClient(application) as client:
        response = client.get("/api/ui-config")

    assert response.status_code == 200
    body = response.json()
    source_schema = body["parse_request_schema"]["properties"]["source_text"]
    assert source_schema["maxLength"] == 100000
    assert body["file_upload_enabled"] is False


def test_full_api_journey_is_persistent_idempotent_and_has_history(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    application = create_app(settings, SQLiteStorage(settings.db_path))
    source_text = (
        "Final essay due 2026-12-10. Weekly topics: Research methods. "
        "Essay is worth 30 of 100 points."
    )

    with TestClient(application) as client:
        first = client.post(
            "/api/v1/syllabi/parse",
            headers={"Idempotency-Key": "ui-full-path-key"},
            json={"source_text": source_text, "case_id": "intro-course"},
        )
        second = client.post(
            "/api/v1/syllabi/parse",
            headers={"Idempotency-Key": "ui-full-path-key"},
            json={"source_text": source_text, "case_id": "intro-course"},
        )

        assert first.status_code == 200
        assert second.status_code == 200
        first_body = first.json()
        assert second.json()["record_id"] == first_body["record_id"]

        updated = client.put(
            f"/api/v1/syllabi/{first_body['record_id']}",
            json={
                "source_text": source_text,
                "result": first_body["result"],
                "expected_revision": first_body["revision"],
                "confirmed": True,
            },
        )
        assert updated.status_code == 200
        updated_body = updated.json()
        assert updated_body["revision"] == 2
        assert updated_body["confirmed"] is True

        loaded = client.get(f"/api/v1/syllabi/{first_body['record_id']}")
        assert loaded.status_code == 200
        assert loaded.json() == updated_body

        history = client.get(
            f"/api/v1/syllabi/{first_body['record_id']}/history"
        )

    assert history.status_code == 200
    revisions = history.json()["revisions"]
    assert [revision["revision"] for revision in revisions] == [2, 1]
    assert revisions[0]["confirmed"] is True
    assert "user_changes_validated" in revisions[0]["validation_signals"]


def test_full_api_journey_reports_field_validation_and_stable_request_id(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    application = create_app(settings, SQLiteStorage(settings.db_path))

    with TestClient(application) as client:
        invalid = client.post(
            "/api/v1/syllabi/parse",
            json={"source_text": ""},
        )
        not_found = client.get("/api/v1/syllabi/00000000-0000-0000-0000-000000000000")

    assert invalid.status_code == 400
    assert invalid.json()["error"]["kind"] == "validation_error"
    assert "source_text" in invalid.json()["error"]["field_errors"]
    assert invalid.json()["error"]["request_id"] == invalid.headers["X-Request-ID"]

    assert not_found.status_code == 404
    assert not_found.json()["error"]["kind"] == "not_found"
    assert not_found.json()["error"]["request_id"] == not_found.headers["X-Request-ID"]


def test_static_ui_renders_user_data_as_text_and_has_accessibility_hooks(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    application = create_app(settings, SQLiteStorage(settings.db_path))

    with TestClient(application) as client:
        page = client.get("/")

    html = page.text
    assert "<label for=\"source-text\">" in html
    assert 'aria-describedby="source-help source-error"' in html
    assert 'aria-live="polite"' in html
    assert 'aria-busy="false"' in html
    assert "textContent" in html
    assert "innerHTML" not in html


def test_own_rate_limit_has_retry_after(tmp_path: Path) -> None:
    settings = replace(make_settings(tmp_path), rate_limit_requests=1, rate_limit_window_s=60)
    application = create_app(settings, SQLiteStorage(settings.db_path))

    with TestClient(application) as client:
        first = client.post(
            "/api/v1/syllabi/parse",
            headers={"X-Owner-ID": "owner-a"},
            json={"source_text": "A course syllabus"},
        )
        second = client.post(
            "/api/v1/syllabi/parse",
            headers={"X-Owner-ID": "owner-a"},
            json={"source_text": "A course syllabus"},
        )

    assert first.status_code == 200
    assert second.status_code == 429
    assert second.json()["error"]["kind"] == "rate_limit"
    assert second.headers["Retry-After"]


def test_circuit_breaker_opens_and_recovers() -> None:
    breaker = CircuitBreaker(threshold=2, window_s=60, recovery_s=0.01)

    breaker.record_failure("timeout")
    assert breaker.snapshot() == "closed"
    breaker.record_failure("unavailable")
    assert breaker.snapshot() == "open"

    import time

    time.sleep(0.02)
    assert breaker.allow_request() is True
    assert breaker.snapshot() == "half_open"
    breaker.record_success()
    assert breaker.snapshot() == "closed"


def test_circuit_breaker_half_open_limits_concurrent_probes() -> None:
    import time

    breaker = CircuitBreaker(threshold=1, window_s=60, recovery_s=0.01)
    breaker.record_failure("timeout")
    assert breaker.snapshot() == "open"

    time.sleep(0.02)
    assert breaker.allow_request() is True
    assert breaker.snapshot() == "half_open"
    assert breaker.allow_request() is False
    breaker.record_success()
    assert breaker.snapshot() == "closed"
    assert breaker.allow_request() is True


def test_settings_reject_non_finite_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setenv("CIRCUIT_RECOVERY_S", "nan")
    with pytest.raises(ValueError, match="Circuit breaker settings must be positive"):
        Settings.from_env()


def test_circuit_breaker_ignores_non_availability_errors() -> None:
    breaker = CircuitBreaker(threshold=1, window_s=60, recovery_s=30)
    breaker.record_failure("auth")
    breaker.record_failure("bad_request")
    breaker.record_failure("invalid_output")
    assert breaker.snapshot() == "closed"


def test_cache_key_is_normalized_owner_and_parameter_sensitive() -> None:
    base = build_cache_key(
        model="gemini",
        template_version="v1",
        schema={"type": "object"},
        temperature=0,
        max_tokens=1024,
        normalized_source="course syllabus",
        owner_id="owner-a",
    )
    changed_owner = build_cache_key(
        model="gemini",
        template_version="v1",
        schema={"type": "object"},
        temperature=0,
        max_tokens=1024,
        normalized_source="course syllabus",
        owner_id="owner-b",
    )
    assert len(base) == 64
    assert base != changed_owner


def test_provider_semaphore_bounds_concurrency() -> None:
    semaphore = ProviderSemaphore(max_concurrency=1, acquire_timeout_s=0.01)
    assert semaphore.acquire() is True
    assert semaphore.acquire() is False
    semaphore.release()


def test_model_call_limit_includes_retries_and_validation() -> None:
    settings = make_settings(tmp_path=Path("unused"))
    assert settings.max_model_calls_per_user_request == (
        (1 + settings.llm_max_retries)
        * (1 + settings.llm_validation_retries)
    )


def test_structured_logs_mask_api_key_and_user_text(tmp_path: Path) -> None:
    secret = "private-log-key-sentinel"
    settings = replace(make_settings(tmp_path), llm_api_key=secret)
    application = create_app(settings, SQLiteStorage(settings.db_path))
    private_text = "PERSONAL-SENTENCE-<script>alert(1)</script>"

    with TestClient(application) as client:
        client.post("/api/v1/syllabi/parse", json={"source_text": private_text})

    log_text = settings.log_file.read_text(encoding="utf-8")
    assert secret not in log_text
    assert "PERSONAL-SENTENCE" not in log_text
    for line in log_text.splitlines():
        event = json.loads(line)
        assert set(event) <= {
            "request_id", "stage", "provider", "model", "prompt_version",
            "schema_version", "attempt", "duration_ms", "ttft_ms", "status",
            "kind", "provider_kind", "cached", "tokens", "cost", "context",
        }
