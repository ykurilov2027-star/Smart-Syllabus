from time import perf_counter

from openai import (
    APIError,
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    OpenAI,
    RateLimitError,
)

from app.models import ProviderRequest, ProviderResponse
from app.providers.base import Provider, ProviderError
from app.settings import Settings
from app.telemetry import log_event


class GeminiCompatibleProvider(Provider):
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.client = OpenAI(
            api_key=settings.llm_api_key or "local-no-auth",
            base_url=settings.llm_base_url,
            timeout=settings.llm_timeout_s,
            max_retries=0,
        )

    def generate(self, request: ProviderRequest) -> ProviderResponse:
        messages = [
            {"role": message["role"], "content": message["content"]}
            for message in request.messages
            if message.get("role") in {"system", "user", "assistant"} and "content" in message
        ]
        if not messages:
            messages = [{"role": "user", "content": request.source_text}]
        if request.validation_feedback:
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "Correct the previous response using these validation issues. "
                        "Return only a corrected JSON object: " + request.validation_feedback
                    ),
                }
            )
        log_event(request.request_id, "provider", "OpenAI-compatible model request started")
        started = perf_counter()
        try:
            completion = self.client.chat.completions.create(
                model=request.model,
                messages=messages,
                temperature=request.temperature,
                max_tokens=request.max_tokens,
                response_format={"type": "json_object"},
            )
        except APITimeoutError as exc:
            raise ProviderError("timeout", True) from exc
        except RateLimitError as exc:
            retry_after = (
                exc.response.headers.get("retry-after") if exc.response is not None else None
            )
            try:
                retry_after_s = max(0, int(float(retry_after))) if retry_after else None
            except ValueError:
                retry_after_s = None
            raise ProviderError("rate_limit", True, retry_after_s) from exc
        except AuthenticationError as exc:
            raise ProviderError("auth", False) from exc
        except BadRequestError as exc:
            raise ProviderError("bad_request", False) from exc
        except APIConnectionError as exc:
            raise ProviderError("unavailable", True) from exc
        except APIStatusError as exc:
            if exc.status_code == 408:
                raise ProviderError("timeout", True) from exc
            if exc.status_code == 401:
                raise ProviderError("auth", False) from exc
            retryable = exc.status_code >= 500
            raise ProviderError("unavailable" if retryable else "bad_request", retryable) from exc
        except APIError as exc:
            raise ProviderError("unavailable", True) from exc

        message = completion.choices[0].message.content if completion.choices else ""
        usage = completion.usage
        input_tokens = usage.prompt_tokens if usage else 0
        output_tokens = usage.completion_tokens if usage else 0
        cost = (
            input_tokens * self.settings.llm_input_usd_per_million
            + output_tokens * self.settings.llm_output_usd_per_million
        ) / 1_000_000
        return ProviderResponse(
            output_json=message or "",
            model=completion.model or request.model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost,
            latency_ms=(perf_counter() - started) * 1000,
        )
