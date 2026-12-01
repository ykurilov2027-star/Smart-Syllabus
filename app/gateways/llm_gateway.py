from datetime import date, datetime, timezone
import json
import re
import time
from dataclasses import replace
from typing import NoReturn

from pydantic import ValidationError

from app.cache import build_cache_key
from app.errors import AppError
from app.models import (
    ProviderRequest,
    ProviderResponse,
    SyllabusExtraction,
    SyllabusParseOutput,
)
from app.providers.base import Provider, ProviderError
from app.providers.factory import create_provider
from app.reliability import CircuitBreaker, ProviderSemaphore, retry_delay_seconds
from app.settings import Settings
from app.storage import SQLiteStorage
from app.telemetry import log_event


class ValidationRuleError(ValueError):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


class LLMGateway:
    def __init__(
        self,
        provider: Provider,
        storage: SQLiteStorage,
        settings: Settings,
    ) -> None:
        self.provider = provider
        self.storage = storage
        self.last_provider_kind = settings.llm_provider
        self.cache_bypass = False
        self.circuit_breaker = CircuitBreaker(
            settings.circuit_failure_threshold,
            settings.circuit_failure_window_s,
            settings.circuit_recovery_s,
        )
        self.fallback_circuit_breaker = CircuitBreaker(
            settings.circuit_failure_threshold,
            settings.circuit_failure_window_s,
            settings.circuit_recovery_s,
        )
        self.semaphore = ProviderSemaphore(
            settings.llm_max_concurrency,
            settings.llm_semaphore_timeout_s,
        )
        self.settings = settings
        self._fallback_provider: Provider | None = None
        if settings.llm_fallback:
            fallback_settings = replace(
                settings,
                llm_provider="gemini_compat",
                llm_model=settings.llm_fallback,
            )
            self._fallback_provider = create_provider(fallback_settings)

    def extract(self, request: ProviderRequest) -> SyllabusExtraction:
        extraction, _ = self.extract_with_metadata(request)
        return extraction

    def extract_with_metadata(self, request: ProviderRequest) -> tuple[SyllabusExtraction, str]:
        if not self.settings.ai_enabled:
            self.last_provider_kind = "degraded"
            return (
                SyllabusExtraction(
                    deadlines=[],
                    topics=[],
                    scores=[],
                    completeness="incomplete",
                    missing_information=["AI feature is disabled. Enable AI to run the extraction."],
                ),
                "degraded",
            )

        deadline = time.monotonic() + self.settings.llm_total_timeout_s
        cache_key = self._cache_key(request)
        bypass = request.cache_bypass or self.cache_bypass
        cacheable = self.settings.cache_enabled and request.temperature <= 0
        if cacheable and not bypass:
            cached = self.storage.get_cached_result(cache_key, request.request_id)
            if cached is not None:
                result, provider_kind = cached
                self.last_provider_kind = "cache"
                log_event(
                    request.request_id,
                    "cache",
                    cached=True,
                    provider_kind=provider_kind,
                    status="hit",
                )
                return result, "cache"

        validation_attempts = 1 + self.settings.llm_validation_retries
        last_validation_error: Exception | None = None
        for validation_attempt in range(validation_attempts):
            if time.monotonic() >= deadline:
                raise AppError("timeout", "The request deadline was reached.", 504, True)
            try:
                result, provider_kind, cost = self._generate_with_retries(
                    request,
                    deadline,
                    self.provider,
                    (
                        "mock"
                        if self.settings.llm_provider == "mock"
                        else "recorded"
                        if self.settings.llm_provider == "recorded"
                        else "main"
                    ),
                    self.circuit_breaker,
                )
            except ProviderError as exc:
                if exc.kind in {"timeout", "unavailable", "rate_limit"} and self.settings.llm_fallback:
                    try:
                        result, provider_kind, cost = self._generate_fallback(request, deadline)
                    except ProviderError as fallback_exc:
                        self._raise_provider_error(fallback_exc)
                    if result is None:
                        self.last_provider_kind = "degraded"
                        log_event(
                            request.request_id,
                            "gateway",
                            "Fallback unavailable; returning degraded extraction",
                            status="warning",
                            provider_kind="degraded",
                        )
                        return (
                            SyllabusExtraction(
                                deadlines=[],
                                topics=[],
                                scores=[],
                                completeness="incomplete",
                                missing_information=["Model service is unavailable. Try again later."],
                            ),
                            "degraded",
                        )
                else:
                    self._raise_provider_error(exc)

            log_event(
                request.request_id,
                "gateway",
                "Provider output received",
                provider=self.settings.llm_provider,
                model=request.model,
                prompt_version=request.template_version,
                schema_version="SyllabusParseOutput",
                attempt=validation_attempt + 1,
                provider_kind=provider_kind,
                cost=round(cost, 8),
            )
            try:
                output = SyllabusParseOutput.model_validate_json(result.output_json)
                _validate_business_rules(output)
                _validate_content(output, request.source_text)
            except (ValidationError, ValueError, TypeError) as exc:
                last_validation_error = exc
                if validation_attempt < validation_attempts - 1:
                    request = request.model_copy(update={"validation_feedback": _validation_feedback(exc)})
                    continue
                log_event(
                    request.request_id,
                    "gateway",
                    "Output validation failed",
                    status="failed",
                    kind="invalid_output",
                    provider_kind=provider_kind,
                    context={"raw_output": "[REDACTED]"},
                )
                raise AppError(
                    "invalid_output",
                    "The model could not produce a valid syllabus extraction. Please try again.",
                    422,
                    False,
                ) from exc

            extraction = output.to_extraction()
            self.last_provider_kind = provider_kind
            if cacheable:
                self.storage.put_cached_result(
                    cache_key,
                    extraction,
                    provider_kind,
                    self.settings.cache_ttl_s,
                )
            log_event(
                request.request_id,
                "gateway",
                "Provider output passed validation",
                status="success",
                provider_kind=provider_kind,
                cached=False,
            )
            return extraction, provider_kind
        if last_validation_error is not None:
            raise AppError("invalid_output", "The model returned invalid output.", 422, False)
        raise AppError("internal", "The request could not be completed.", 500, False)

    def _cache_key(self, request: ProviderRequest) -> str:
        return build_cache_key(
            model=request.model,
            template_version=request.template_version,
            schema=request.response_schema,
            temperature=request.temperature,
            max_tokens=request.max_tokens,
            normalized_source=" ".join(request.source_text.strip().casefold().split()),
            owner_id=request.owner_id,
        )

    def _generate_with_retries(
        self,
        request: ProviderRequest,
        deadline: float,
        provider: Provider,
        provider_kind: str,
        circuit_breaker: CircuitBreaker | None = None,
    ) -> tuple[ProviderResponse, str, float]:
        breaker = circuit_breaker or self.circuit_breaker
        last_error: ProviderError | None = None
        for attempt in range(1 + self.settings.llm_max_retries):
            reservation = None
            if time.monotonic() >= deadline:
                raise ProviderError("timeout", True)
            if not breaker.allow_request():
                raise ProviderError("unavailable", True)
            if not self.semaphore.acquire():
                raise ProviderError("unavailable", True)
            try:
                reservation = self._reserve_budget(request)
                started = time.monotonic()
                try:
                    response = provider.generate(request)
                finally:
                    duration_ms = (time.monotonic() - started) * 1000
                    log_event(
                        request.request_id,
                        "provider",
                        "Provider request completed",
                        provider=self.settings.llm_provider,
                        model=request.model,
                        attempt=attempt + 1,
                        duration_ms=round(duration_ms, 2),
                        provider_kind=provider_kind,
                    )
                cost = response.cost_usd or self._cost_from_tokens(
                    response.input_tokens,
                    response.output_tokens,
                )
                self._settle_budget(reservation, cost)
                breaker.record_success()
                return response, provider_kind, cost
            except ProviderError as exc:
                if reservation is not None:
                    self._settle_budget(reservation, 0)
                breaker.record_failure(exc.kind)
                last_error = exc
                if not exc.retryable or exc.kind not in {"timeout", "rate_limit", "unavailable"}:
                    raise
            finally:
                self.semaphore.release()

            if attempt >= self.settings.llm_max_retries:
                break
            delay = retry_delay_seconds(attempt, getattr(last_error, "retry_after_s", None))
            if time.monotonic() + delay >= deadline:
                break
            log_event(
                request.request_id,
                "gateway",
                "Temporary provider failure; retry scheduled",
                attempt=attempt + 2,
                kind=last_error.kind if last_error else None,
                status="retry",
            )
            time.sleep(delay)
        if last_error is not None:
            raise last_error
        raise ProviderError("unavailable", True)

    def _generate_fallback(
        self,
        request: ProviderRequest,
        deadline: float,
    ) -> tuple[ProviderResponse | None, str, float]:
        fallback_model = self.settings.llm_fallback or ""
        fallback_provider = self._fallback_provider
        if fallback_provider is None:
            fallback_settings = replace(
                self.settings,
                llm_provider="gemini_compat",
                llm_model=fallback_model,
            )
            fallback_provider = create_provider(fallback_settings)
            self._fallback_provider = fallback_provider
        fallback_request = request.model_copy(update={"model": fallback_model})
        try:
            response, _, cost = self._generate_with_retries(
                fallback_request,
                deadline,
                fallback_provider,
                "fallback",
                self.fallback_circuit_breaker,
            )
            return response, "fallback", cost
        except ProviderError as exc:
            if exc.kind in {"timeout", "unavailable", "rate_limit"}:
                return None, "degraded", 0.0
            raise

    def _reserve_budget(self, request: ProviderRequest) -> tuple[str, float]:
        day = datetime.now(timezone.utc).date().isoformat()
        estimated = self._cost_from_tokens(
            sum(int(item.get("tokens", 0)) for item in request.context_metadata),
            request.max_tokens,
        )
        if request.validation_feedback:
            estimated += self._cost_from_tokens(
                len(request.validation_feedback.encode("utf-8")),
                0,
            )
        if not self.storage.reserve_llm_call(
            day,
            self.settings.llm_daily_call_limit,
            self.settings.llm_daily_budget_usd,
            estimated,
        ):
            log_event(request.request_id, "gateway", "Daily model budget exhausted")
            raise AppError(
                "budget",
                "The daily model usage budget has been reached. Try again tomorrow.",
                429,
                False,
            )
        return day, estimated

    def _settle_budget(self, reservation: tuple[str, float], cost: float) -> None:
        day, reserved = reservation
        self.storage.settle_llm_call(day, reserved, cost)

    def _cost_from_tokens(self, input_tokens: int, output_tokens: int) -> float:
        return (
            input_tokens * self.settings.llm_input_usd_per_million
            + output_tokens * self.settings.llm_output_usd_per_million
        ) / 1_000_000

    @staticmethod
    def _raise_provider_error(exc: ProviderError) -> NoReturn:
        errors = {
            "timeout": ("timeout", "The model provider timed out.", 504, True),
            "rate_limit": ("rate_limit", "The model provider rate limit was reached.", 429, True),
            "unavailable": ("unavailable", "The model provider is unavailable.", 503, True),
            "auth": ("auth", "The model provider rejected its credentials.", 401, False),
            "bad_request": ("bad_request", "The model provider rejected the request.", 400, False),
        }
        kind, message, status, default_retryable = errors.get(
            exc.kind,
            ("unavailable", "The model provider is unavailable.", 503, False),
        )
        raise AppError(
            kind,
            message,
            status,
            default_retryable if exc.retryable is None else exc.retryable,
            retry_after_s=exc.retry_after_s,
        ) from exc


def _validate_business_rules(output: SyllabusParseOutput) -> None:
    if any(len(values) > 50 for values in (output.deadlines, output.topics, output.scores)):
        raise ValidationRuleError("result", "Too many extracted items.")
    if (
        not any((output.deadlines, output.topics, output.scores))
        and output.completeness != "incomplete"
    ):
        raise ValidationRuleError(
            "result.completeness",
            "Empty extraction must be marked incomplete.",
        )
    if (
        output.completeness == "complete"
        and any(deadline.due_date is None for deadline in output.deadlines)
    ):
        raise ValidationRuleError(
            "result.completeness",
            "A deadline with an unknown date must be marked incomplete.",
        )
    earned = sum(score.points for score in output.scores)
    maximum = sum(score.max_points for score in output.scores)
    if earned - maximum > 1e-9:
        raise ValidationRuleError(
            "result.scores",
            "Aggregated points exceed the aggregate maximum.",
        )


def _validate_content(output: SyllabusParseOutput, source_text: str) -> None:
    normalized_source = _normalize(source_text)
    for index, deadline in enumerate(output.deadlines):
        if len(deadline.title) > 160:
            raise ValidationRuleError(
                f"result.deadlines.{index}.title",
                "A deadline title exceeds the length limit.",
            )
        if deadline.description and len(deadline.description) > 500:
            raise ValidationRuleError(
                f"result.deadlines.{index}.description",
                "A deadline description exceeds the length limit.",
            )
        if deadline.due_date and not _date_is_evidenced(deadline.due_date, source_text):
            raise ValidationRuleError(
                f"result.deadlines.{index}.due_date",
                "A deadline date is not evidenced by the source.",
            )
        _require_source_terms(
            deadline.title,
            normalized_source,
            f"result.deadlines.{index}.title",
        )
        if deadline.description:
            _require_source_terms(
                deadline.description,
                normalized_source,
                f"result.deadlines.{index}.description",
            )
    for index, topic in enumerate(output.topics):
        if len(topic.title) > 160:
            raise ValidationRuleError(
                f"result.topics.{index}.title",
                "A topic title exceeds the length limit.",
            )
        if topic.description and len(topic.description) > 500:
            raise ValidationRuleError(
                f"result.topics.{index}.description",
                "A topic description exceeds the length limit.",
            )
        _require_source_terms(topic.title, normalized_source, f"result.topics.{index}.title")
        if topic.description:
            _require_source_terms(
                topic.description,
                normalized_source,
                f"result.topics.{index}.description",
            )
    for index, score in enumerate(output.scores):
        if len(score.name) > 160:
            raise ValidationRuleError(
                f"result.scores.{index}.name",
                "A score name exceeds the length limit.",
            )
        _require_source_terms(score.name, normalized_source, f"result.scores.{index}.name")
        if not _number_is_evidenced(score.points, source_text):
            raise ValidationRuleError(
                f"result.scores.{index}.points",
                "A score value is not evidenced by the source.",
            )
        if not _number_is_evidenced(score.max_points, source_text):
            raise ValidationRuleError(
                f"result.scores.{index}.max_points",
                "A score maximum is not evidenced by the source.",
            )
    for index, item in enumerate(output.missing_information):
        if len(item) > 240:
            raise ValidationRuleError(
                f"result.missing_information.{index}",
                "A missing-information item exceeds the length limit.",
            )


def _require_source_terms(value: str, normalized_source: str, field: str) -> None:
    terms = [term for term in _normalize(value).split() if len(term) > 1]
    if terms and sum(term in normalized_source for term in terms) / len(terms) < 0.5:
        raise ValidationRuleError(
            field,
            "An extracted term is not sufficiently supported by the source.",
        )


def validate_saved_extraction(
    result: SyllabusExtraction,
    source_text: str,
) -> list[str]:
    output = SyllabusParseOutput.model_validate(result.model_dump())
    _validate_business_rules(output)
    _validate_content(output, source_text)
    return [
        "schema_validated",
        "business_rules_validated",
        "source_evidence_validated",
    ]


_PYDANTIC_ERROR_MESSAGES = {
    "missing": "Обов'язкове поле.",
    "string_too_long": "Перевищено максимальну довжину.",
    "string_too_short": "Введіть значення.",
    "greater_than": "Значення має бути більшим.",
    "greater_than_equal": "Значення менше за дозволене.",
    "less_than_equal": "Значення більше за дозволене.",
    "extra_forbidden": "Невідоме поле.",
    "value_error": "Значення порушує правила перевірки.",
    "date_from_datetime_parsing": "Невірний формат дати (очікується РРРР-ММ-ДД).",
    "date_parsing": "Невірний формат дати (очікується РРРР-ММ-ДД).",
    "float_parsing": "Введіть коректне число.",
    "int_parsing": "Введіть ціле число.",
    "finite_type": "Число має бути скінченним.",
    "uuid_parsing": "Невірний формат ідентифікатора UUID.",
}


def format_pydantic_errors(
    issues: list[dict],
    *,
    default_field: str = "result",
    ignore_locs: set[str] | None = None,
) -> dict[str, str]:
    ignored = ignore_locs if ignore_locs is not None else {"body"}
    fields: dict[str, str] = {}
    for issue in issues:
        path = ".".join(str(part) for part in issue["loc"] if part not in ignored)
        fields[path or default_field] = _PYDANTIC_ERROR_MESSAGES.get(
            issue["type"],
            "Поле має некоректне значення.",
        )
    return fields


def validation_field_errors(exc: Exception) -> dict[str, str]:
    if isinstance(exc, ValidationError):
        return format_pydantic_errors(
            exc.errors(include_input=False),
            default_field="result",
            ignore_locs={"body"},
        )
    if isinstance(exc, ValidationRuleError):
        return {exc.field: str(exc)}
    return {"result": "Перевірте введені значення."}


_MONTH_NAMES: dict[int, tuple[str, ...]] = {
    1: ("january", "jan", "січень", "січня"),
    2: ("february", "feb", "лютий", "лютого"),
    3: ("march", "mar", "березень", "березня"),
    4: ("april", "apr", "квітень", "квітня"),
    5: ("may", "травень", "травня"),
    6: ("june", "jun", "червень", "червня"),
    7: ("july", "jul", "липень", "липня"),
    8: ("august", "aug", "серпень", "серпня"),
    9: ("september", "sep", "sept", "вересень", "вересня"),
    10: ("october", "oct", "жовтень", "жовтня"),
    11: ("november", "nov", "листопад", "листопада"),
    12: ("december", "dec", "грудень", "грудня"),
}


def _date_is_evidenced(due_date: date, source_text: str) -> bool:
    y, m, d = due_date.year, due_date.month, due_date.day
    numeric_candidates = {
        due_date.isoformat(),
        f"{y}/{m:02d}/{d:02d}",
        f"{y}.{m:02d}.{d:02d}",
        f"{d:02d}.{m:02d}.{y}",
        f"{d}.{m}.{y}",
        f"{d:02d}/{m:02d}/{y}",
        f"{d}/{m}/{y}",
        f"{m:02d}/{d:02d}/{y}",
        f"{m}/{d}/{y}",
    }
    if any(
        re.search(rf"(?<!\d){re.escape(candidate)}(?!\d)", source_text)
        for candidate in numeric_candidates
    ):
        return True
    lowered = source_text.casefold()
    months = _MONTH_NAMES.get(m, ())
    day_pattern = rf"(?:0?{d})"
    for month_name in months:
        if re.search(
            rf"\b{re.escape(month_name)}\.?\s+{day_pattern}(?:st|nd|rd|th)?(?:,?\s+{y})?\b",
            lowered,
        ) or re.search(
            rf"\b{day_pattern}\s+{re.escape(month_name)}(?:\s+{y})?\b",
            lowered,
        ):
            if str(y) in lowered:
                return True
    return False


def _number_is_evidenced(value: float, source_text: str) -> bool:
    candidates = {str(value), f"{value:.10g}"}
    if value.is_integer():
        candidates.add(str(int(value)))
    expanded = set(candidates)
    for candidate in candidates:
        if "." in candidate:
            expanded.add(candidate.replace(".", ","))
    return any(
        re.search(rf"(?<![\d.,]){re.escape(candidate)}(?![\d.,])", source_text)
        for candidate in expanded
    )


def _normalize(value: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", value.casefold(), flags=re.UNICODE))


def _validation_feedback(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        issues = exc.errors(include_input=False)
        details = [
            f"{'.'.join(str(part) for part in issue['loc'])}: {issue['type']}"
            for issue in issues[:8]
        ]
    else:
        details = [str(exc)]
    return "Output validation issues: " + "; ".join(details)


def _masked_excerpt(raw_output: str) -> str:
    try:
        parsed = json.loads(raw_output)

        def redact(value: object) -> object:
            if isinstance(value, dict):
                return {str(key): redact(item) for key, item in value.items()}
            if isinstance(value, list):
                return [redact(item) for item in value]
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                return "[REDACTED]"
            return value

        masked = json.dumps(redact(parsed), ensure_ascii=False, separators=(",", ":"))
    except (json.JSONDecodeError, TypeError):
        masked = re.sub(r"[\w.@+-]+", "[REDACTED]", raw_output, flags=re.UNICODE)
    return json.dumps(masked[:240], ensure_ascii=False)
