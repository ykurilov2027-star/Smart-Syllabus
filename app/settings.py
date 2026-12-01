from dataclasses import dataclass, field
from functools import lru_cache
import math
import os
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    llm_provider: str
    llm_model: str
    llm_api_key: str | None = field(repr=False)
    llm_timeout_s: float
    db_path: Path
    log_file: Path
    app_version: str
    mock_delay_ms: int
    mock_failure_rate: float
    mock_failure_kind: str
    llm_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/"
    llm_daily_budget_usd: float = 1.0
    llm_daily_call_limit: int = 50
    llm_input_usd_per_million: float = 0.1
    llm_output_usd_per_million: float = 0.4
    llm_context_token_budget: int = 12000
    llm_max_tokens: int = 2048
    llm_temperature: float = 0.0
    record_mode: str = "replay"
    recordings_path: Path = Path("eval/recordings")
    ai_enabled: bool = True
    llm_fallback: str | None = None
    llm_idle_timeout_s: float = 10.0
    llm_total_timeout_s: float = 60.0
    llm_max_retries: int = 2
    llm_validation_retries: int = 1
    llm_max_concurrency: int = 4
    llm_semaphore_timeout_s: float = 5.0
    rate_limit_requests: int = 20
    rate_limit_window_s: float = 60.0
    circuit_failure_threshold: int = 3
    circuit_failure_window_s: float = 60.0
    circuit_recovery_s: float = 30.0
    cache_enabled: bool = True
    cache_ttl_s: int = 3600
    cache_bypass_header: str = "X-Cache-Bypass"

    @property
    def max_model_calls_per_user_request(self) -> int:
        return (
            (1 + self.llm_max_retries)
            * (1 + self.llm_validation_retries)
            * (2 if self.llm_fallback else 1)
        )

    @classmethod
    def from_env(cls) -> "Settings":
        provider = os.getenv("LLM_PROVIDER", "mock").strip().lower()
        if provider not in {"mock", "gemini_compat", "recorded"}:
            raise ValueError("Invalid LLM_PROVIDER. Allowed values: mock, gemini_compat, recorded.")

        record_mode = os.getenv("RECORD_MODE", "replay").strip().lower()
        if record_mode not in {"replay", "record", "passthrough"}:
            raise ValueError("RECORD_MODE must be replay, record, or passthrough.")
        base_url = os.getenv(
            "LLM_BASE_URL",
            "https://generativelanguage.googleapis.com/v1beta/openai/",
        ).strip()
        if not base_url:
            raise ValueError("LLM_BASE_URL cannot be empty.")
        parsed_base_url = urlparse(base_url)
        if parsed_base_url.scheme not in {"http", "https"} or not parsed_base_url.hostname:
            raise ValueError("LLM_BASE_URL must be an HTTP(S) URL.")
        local_host = parsed_base_url.hostname in {"localhost", "127.0.0.1", "::1"}
        key = (
            os.getenv("LLM_API_KEY", "").strip()
            or os.getenv("GEMINI_API_KEY", "").strip()
            or None
        )
        needs_key = not local_host
        if provider == "gemini_compat" and needs_key and not key:
            raise ValueError(
                "LLM_API_KEY or GEMINI_API_KEY is required when LLM_PROVIDER=gemini_compat."
            )
        if (
            provider == "recorded"
            and record_mode in {"record", "passthrough"}
            and needs_key
            and not key
        ):
            raise ValueError(
                "LLM_API_KEY or GEMINI_API_KEY is required for recorded record/passthrough mode."
            )

        try:
            timeout = float(os.getenv("LLM_TIMEOUT_S", "30"))
            idle_timeout = float(os.getenv("LLM_IDLE_TIMEOUT_S", "10"))
            total_timeout = float(os.getenv("LLM_TOTAL_TIMEOUT_S", "60"))
            delay = int(os.getenv("MOCK_DELAY_MS", "0"))
            failure_rate = float(os.getenv("MOCK_FAILURE_RATE", "0"))
            daily_budget = float(os.getenv("BUDGET_DAILY_USD", "1.0"))
            input_rate = float(os.getenv("LLM_INPUT_USD_PER_MILLION", "0.1"))
            output_rate = float(os.getenv("LLM_OUTPUT_USD_PER_MILLION", "0.4"))
            temperature = float(os.getenv("LLM_TEMPERATURE", "0"))
            daily_calls = int(os.getenv("LLM_DAILY_CALL_LIMIT", "50"))
            context_tokens = int(os.getenv("LLM_CONTEXT_TOKEN_BUDGET", "12000"))
            max_tokens = int(os.getenv("LLM_MAX_TOKENS", "2048"))
            max_retries = int(os.getenv("LLM_MAX_RETRIES", "2"))
            validation_retries = int(os.getenv("LLM_VALIDATION_RETRIES", "1"))
            max_concurrency = int(os.getenv("LLM_MAX_CONCURRENT", "4"))
            semaphore_timeout = float(os.getenv("LLM_SEMAPHORE_TIMEOUT_S", "5"))
            rate_requests = int(os.getenv("RATE_LIMIT_REQUESTS", "20"))
            rate_window = float(os.getenv("RATE_LIMIT_WINDOW_S", "60"))
            circuit_threshold = int(os.getenv("CIRCUIT_FAILURE_THRESHOLD", "3"))
            circuit_window = float(os.getenv("CIRCUIT_FAILURE_WINDOW_S", "60"))
            circuit_recovery = float(os.getenv("CIRCUIT_RECOVERY_S", "30"))
            cache_ttl = int(os.getenv("CACHE_TTL_S", "3600"))
        except ValueError as exc:
            raise ValueError("LLM and budget settings must be numeric.") from exc

        if any(
            not math.isfinite(value) or value <= 0
            for value in (timeout, idle_timeout, total_timeout, semaphore_timeout)
        ):
            raise ValueError("Timeout settings must be finite and greater than zero.")
        if delay < 0:
            raise ValueError("MOCK_DELAY_MS cannot be negative.")
        if not math.isfinite(failure_rate) or not 0 <= failure_rate <= 1:
            raise ValueError("MOCK_FAILURE_RATE must be between 0 and 1.")
        if not math.isfinite(daily_budget) or daily_budget < 0:
            raise ValueError("BUDGET_DAILY_USD cannot be negative.")
        if any(not math.isfinite(rate) or rate < 0 for rate in (input_rate, output_rate)):
            raise ValueError("LLM token rates cannot be negative.")
        if not math.isfinite(temperature) or not 0 <= temperature <= 2:
            raise ValueError("LLM_TEMPERATURE must be between zero and two.")
        if daily_calls < 1 or context_tokens < 1 or max_tokens < 1:
            raise ValueError("LLM call and token limits must be positive.")
        if max_retries < 0 or validation_retries < 0:
            raise ValueError("Retry limits cannot be negative.")
        if max_concurrency < 1 or rate_requests < 1 or not math.isfinite(rate_window) or rate_window <= 0:
            raise ValueError("Concurrency and rate limits must be positive.")
        if (
            circuit_threshold < 1
            or not math.isfinite(circuit_window)
            or circuit_window <= 0
            or not math.isfinite(circuit_recovery)
            or circuit_recovery <= 0
        ):
            raise ValueError("Circuit breaker settings must be positive.")
        if cache_ttl < 1:
            raise ValueError("CACHE_TTL_S must be greater than zero.")

        failure_kind = os.getenv("MOCK_FAILURE_KIND", "unavailable").strip().lower()
        if failure_kind not in {"timeout", "rate_limit", "unavailable", "invalid_json", "mid_stream"}:
            raise ValueError("Invalid MOCK_FAILURE_KIND.")

        return cls(
            llm_provider=provider,
            llm_model=os.getenv("LLM_MODEL", "mock-syllabus-v1").strip() or "mock-syllabus-v1",
            llm_api_key=key,
            llm_timeout_s=timeout,
            db_path=Path(os.getenv("DB_PATH", "data/smart_syllabus.sqlite3")),
            log_file=Path(os.getenv("LOG_FILE", "logs/app.log")),
            app_version=os.getenv("APP_VERSION", "dev").strip() or "dev",
            mock_delay_ms=delay,
            mock_failure_rate=failure_rate,
            mock_failure_kind=failure_kind,
            llm_base_url=base_url,
            llm_daily_budget_usd=daily_budget,
            llm_daily_call_limit=daily_calls,
            llm_input_usd_per_million=input_rate,
            llm_output_usd_per_million=output_rate,
            llm_context_token_budget=context_tokens,
            llm_max_tokens=max_tokens,
            llm_temperature=temperature,
            record_mode=record_mode,
            recordings_path=Path(os.getenv("RECORDINGS_PATH", "eval/recordings")),
            ai_enabled=os.getenv("AI_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"},
            llm_fallback=os.getenv("LLM_FALLBACK", "").strip() or None,
            llm_idle_timeout_s=idle_timeout,
            llm_total_timeout_s=total_timeout,
            llm_max_retries=max_retries,
            llm_validation_retries=validation_retries,
            llm_max_concurrency=max_concurrency,
            llm_semaphore_timeout_s=semaphore_timeout,
            rate_limit_requests=rate_requests,
            rate_limit_window_s=rate_window,
            circuit_failure_threshold=circuit_threshold,
            circuit_failure_window_s=circuit_window,
            circuit_recovery_s=circuit_recovery,
            cache_enabled=os.getenv("CACHE_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"},
            cache_ttl_s=cache_ttl,
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings.from_env()
