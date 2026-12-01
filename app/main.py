import logging
from pathlib import Path
from time import perf_counter
from uuid import UUID, uuid4

from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.ai.orchestration import AIOrchestrator
from app.errors import AppError, StorageConflict
from app.gateways.llm_gateway import LLMGateway, format_pydantic_errors
from app.models import (
    ErrorResponse,
    HealthResponse,
    ParseRequest,
    ParseResponse,
    SyllabusHistoryResponse,
    SyllabusUpdateRequest,
    UIConfigResponse,
)
from app.ai.orchestration import AIOrchestrator
from app.providers.factory import create_provider
from app.reliability import ClientRateLimiter
from app.services.syllabus_service import SyllabusService
from app.settings import Settings, get_settings
from app.storage import SQLiteStorage
from app.telemetry import configure_logging, log_event

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


def create_app(
    settings: Settings | None = None,
    storage: SQLiteStorage | None = None,
) -> FastAPI:
    config = settings or get_settings()
    configure_logging(config.log_file)
    record_store = storage or SQLiteStorage(config.db_path)
    started_at = perf_counter()
    application = FastAPI(title="Smart Syllabus", version=config.app_version)
    application.state.settings = config
    application.state.storage = record_store
    application.state.rate_limiter = ClientRateLimiter(
        config.rate_limit_requests,
        config.rate_limit_window_s,
    )
    application.state.service = SyllabusService(
        AIOrchestrator(
            LLMGateway(create_provider(config), record_store, config),
            config,
        ),
        record_store,
        config.llm_model,
        config.llm_provider,
    )

    @application.middleware("http")
    async def request_context(request: Request, call_next):
        request_id = str(uuid4())
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response

    @application.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        request_id = getattr(request.state, "request_id", str(uuid4()))
        log_event(request_id, "controller", f"Request failed: {exc.kind}")
        body = ErrorResponse(
            error={
                "kind": exc.kind,
                "message": exc.message,
                "retryable": exc.retryable,
                "request_id": request_id,
                "field_errors": exc.field_errors,
            }
        )
        headers = (
            {"Retry-After": str(exc.retry_after_s)}
            if exc.retry_after_s is not None
            else None
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=body.model_dump(mode="json", exclude_none=True),
            headers=headers,
        )

    @application.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        request_id = getattr(request.state, "request_id", str(uuid4()))
        log_event(request_id, "controller", "Request validation failed")
        field_errors = format_pydantic_errors(
            exc.errors(),
            default_field="request",
            ignore_locs={"body", "query", "path"},
        )
        body = ErrorResponse(
            error={
                "kind": "validation_error",
                "message": "Request validation failed.",
                "retryable": False,
                "request_id": request_id,
                "field_errors": field_errors,
            }
        )
        return JSONResponse(
            status_code=400,
            content=body.model_dump(mode="json", exclude_none=True),
        )

    @application.exception_handler(StorageConflict)
    async def handle_storage_conflict(request: Request, exc: StorageConflict) -> JSONResponse:
        request_id = getattr(request.state, "request_id", str(uuid4()))
        body = ErrorResponse(
            error={
                "kind": "conflict",
                "message": "A record with this identifier already exists.",
                "retryable": False,
                "request_id": request_id,
            }
        )
        return JSONResponse(
            status_code=409,
            content=body.model_dump(mode="json", exclude_none=True),
        )

    @application.exception_handler(StarletteHTTPException)
    async def handle_http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        request_id = getattr(request.state, "request_id", str(uuid4()))
        status_code = exc.status_code if exc.status_code in {404, 405, 409} else 400
        kind = (
            "not_found"
            if status_code == 404
            else "conflict"
            if status_code == 409
            else "bad_request"
        )
        message = (
            "Resource not found."
            if status_code == 404
            else "Method not allowed."
            if status_code == 405
            else "Request could not be completed."
        )
        body = ErrorResponse(
            error={
                "kind": kind,
                "message": message,
                "retryable": False,
                "request_id": request_id,
            }
        )
        return JSONResponse(
            status_code=status_code,
            content=body.model_dump(mode="json", exclude_none=True),
        )

    @application.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        request_id = getattr(request.state, "request_id", str(uuid4()))
        logging.getLogger("smart_syllabus").error(
            "Unhandled request failure",
            extra={"request_id": request_id, "layer": "controller"},
        )
        body = ErrorResponse(
            error={
                "kind": "internal",
                "message": "The request could not be completed.",
                "retryable": False,
                "request_id": request_id,
            }
        )
        return JSONResponse(
            status_code=500,
            content=body.model_dump(mode="json", exclude_none=True),
        )

    @application.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @application.get("/api/ui-config", response_model=UIConfigResponse)
    def ui_config(request: Request) -> UIConfigResponse:
        log_event(request.state.request_id, "controller", "UI configuration requested")
        return UIConfigResponse(parse_request_schema=ParseRequest.model_json_schema())

    @application.get("/api/health", response_model=HealthResponse)
    def health(request: Request) -> HealthResponse:
        request_id = request.state.request_id
        log_event(request_id, "controller", "Health check requested")
        if not request.app.state.storage.check():
            raise AppError("unavailable", "Storage is unavailable.", 503, True)
        log_event(request_id, "storage", "Storage health check passed")
        gateway = request.app.state.service.orchestrator.gateway
        return HealthResponse(
            status="ok",
            version=config.app_version,
            provider=config.llm_provider,
            model=config.llm_model,
            mode="mock" if config.llm_provider == "mock" else "configured",
            storage="ok",
            additional_component="not_loaded",
            uptime_s=round(perf_counter() - started_at, 2),
            ai_enabled=config.ai_enabled,
            circuit_breaker=gateway.circuit_breaker.snapshot(),
            cache_enabled=config.cache_enabled,
        )

    @application.post("/api/v1/syllabi/parse", response_model=ParseResponse)
    def parse_syllabus(
        payload: ParseRequest,
        request: Request,
        owner_id: str | None = Header(default=None, alias="X-Owner-ID"),
        cache_bypass: bool = Header(default=False, alias="X-Cache-Bypass"),
        idempotency_key: str | None = Header(
            default=None,
            alias="Idempotency-Key",
            min_length=8,
            max_length=128,
        ),
    ) -> ParseResponse:
        request_id = request.state.request_id
        log_event(request_id, "controller", "Syllabus parse requested")
        normalized_owner = owner_id.strip() if owner_id else ""
        owner = normalized_owner or (request.client.host if request.client else "local")
        limiter_result = request.app.state.rate_limiter.check(owner)
        if not limiter_result.allowed:
            raise AppError(
                "rate_limit",
                "Too many requests. Wait before trying again.",
                429,
                True,
                retry_after_s=limiter_result.retry_after_s,
            )
        return request.app.state.service.parse(
            payload,
            request_id,
            idempotency_key,
            owner,
            cache_bypass,
        )

    @application.put("/api/v1/syllabi/{record_id}", response_model=ParseResponse)
    def update_syllabus(
        record_id: UUID,
        payload: SyllabusUpdateRequest,
        request: Request,
    ) -> ParseResponse:
        request_id = request.state.request_id
        log_event(request_id, "controller", "Syllabus result update requested")
        return request.app.state.service.update(str(record_id), payload, request_id)

    @application.get(
        "/api/v1/syllabi/{record_id}/history",
        response_model=SyllabusHistoryResponse,
    )
    def syllabus_history(record_id: UUID, request: Request) -> SyllabusHistoryResponse:
        request_id = request.state.request_id
        record = request.app.state.storage.get(str(record_id), request_id)
        if record is None:
            raise AppError("not_found", "Syllabus record not found.", 404)
        return SyllabusHistoryResponse(
            record_id=record.record_id,
            revisions=request.app.state.storage.history(record.record_id, request_id),
        )

    @application.get("/api/v1/syllabi/{record_id}", response_model=ParseResponse)
    def get_syllabus(record_id: UUID, request: Request) -> ParseResponse:
        request_id = request.state.request_id
        log_event(request_id, "controller", "Syllabus record requested")
        record = request.app.state.storage.get(str(record_id), request_id)
        if record is None:
            raise AppError("not_found", "Syllabus record not found.", 404)
        return ParseResponse(
            record_id=record.record_id,
            result=record.result,
            revision=record.revision,
            provider_kind=record.provider_kind,
            confirmed=record.confirmed,
        )

    return application


app = create_app()
