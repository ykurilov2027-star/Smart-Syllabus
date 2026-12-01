from pydantic import ValidationError

from app.ai.orchestration import AIOrchestrator
from app.errors import AppError
from app.gateways.llm_gateway import validate_saved_extraction, validation_field_errors
from app.models import (
    ParseRequest,
    ParseResponse,
    ProviderRequest,
    StoredRecord,
    SyllabusUpdateRequest,
)
from app.storage import SQLiteStorage
from app.telemetry import log_event


class SyllabusService:
    def __init__(
        self,
        orchestrator: AIOrchestrator,
        storage: SQLiteStorage,
        model: str,
        provider_kind: str = "mock",
    ) -> None:
        self.orchestrator = orchestrator
        self.storage = storage
        self.model = model
        self.provider_kind = provider_kind

    def parse(
        self,
        request: ParseRequest,
        request_id: str,
        idempotency_key: str | None = None,
        owner_id: str = "local",
        cache_bypass: bool = False,
    ) -> ParseResponse:
        log_event(request_id, "service", "Starting syllabus extraction")
        if idempotency_key:
            previous = self.storage.get_by_idempotency_key(idempotency_key, request_id)
            if previous is not None:
                return _parse_response(previous)
        provider_request = ProviderRequest(
            request_id=request_id,
            source_text=request.source_text,
            case_id=request.case_id,
            model=self.model,
            owner_id=owner_id,
            cache_bypass=cache_bypass,
        )
        if hasattr(self.orchestrator, "extract_with_metadata"):
            result, provider_kind = self.orchestrator.extract_with_metadata(provider_request)
        else:
            result = self.orchestrator.extract(provider_request)
            provider_kind = getattr(
                self.orchestrator.gateway,
                "last_provider_kind",
                self.provider_kind,
            )
        record = self.storage.save(
            result,
            request_id,
            provider_kind=provider_kind,
            validation_signals=[
                "schema_validated",
                "business_rules_validated",
                "source_evidence_validated",
            ],
            idempotency_key=idempotency_key,
        )
        log_event(request_id, "service", "Syllabus extraction completed")
        return _parse_response(record)

    def update(
        self,
        record_id: str,
        request: SyllabusUpdateRequest,
        request_id: str,
    ) -> ParseResponse:
        self.storage.clear_cache()
        try:
            signals = validate_saved_extraction(request.result, request.source_text)
        except (ValidationError, ValueError, TypeError) as exc:
            raise AppError(
                "validation_error",
                "The edited result did not pass validation.",
                400,
                False,
                field_errors=validation_field_errors(exc),
            ) from exc
        signals.append("user_changes_validated")
        record = self.storage.update(
            record_id,
            request.expected_revision,
            request.result,
            request_id,
            signals,
            request.confirmed,
        )
        if record is None:
            raise AppError("not_found", "Syllabus record not found.", 404)
        log_event(request_id, "service", "Edited syllabus revision saved")
        return _parse_response(record)


def _parse_response(record: StoredRecord) -> ParseResponse:
    return ParseResponse(
        record_id=record.record_id,
        result=record.result,
        revision=record.revision,
        provider_kind=record.provider_kind,
        confirmed=record.confirmed,
    )
