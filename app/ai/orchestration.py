import json

from app.ai.prompts import escape_untrusted_text, render_syllabus_prompt
from app.errors import AppError
from app.gateways.llm_gateway import LLMGateway
from app.models import ProviderRequest, SyllabusExtraction, SyllabusParseOutput
from app.settings import Settings
from app.telemetry import log_event


class AIOrchestrator:
    def __init__(self, gateway: LLMGateway, settings: Settings) -> None:
        self.gateway = gateway
        self.settings = settings

    def extract(self, request: ProviderRequest) -> SyllabusExtraction:
        result, _ = self.extract_with_metadata(request)
        return result

    def extract_with_metadata(self, request: ProviderRequest) -> tuple[SyllabusExtraction, str]:
        schema = SyllabusParseOutput.model_json_schema()
        empty_prompt = render_syllabus_prompt("", schema)
        fixed_tokens = (
            _token_count(empty_prompt.system_message + "\n" + empty_prompt.user_message)
            + 32
        )
        if fixed_tokens >= self.settings.llm_context_token_budget:
            raise AppError(
                "budget",
                "The configured context token budget is too small for the prompt.",
                429,
                False,
            )
        available_tokens = self.settings.llm_context_token_budget - fixed_tokens
        source_text = _fit_source_budget(request.source_text, available_tokens)
        prompt = render_syllabus_prompt(source_text, schema)
        maximum_tokens = min(self.settings.llm_max_tokens, prompt.max_tokens)
        context_metadata = [
            {
                "source": "prompt_template",
                "version": prompt.version,
                "tokens": fixed_tokens,
            },
            {
                "source": "syllabus_text",
                "version": "source-v1",
                "tokens": _token_count(escape_untrusted_text(source_text)),
            },
        ]
        log_event(
            request.request_id,
            "orchestration",
            "Context assembled "
            + json.dumps(
                {
                    "template_version": prompt.version,
                    "sources": context_metadata,
                    "token_estimator": "utf8_bytes_upper_bound",
                    "truncated": source_text != request.source_text,
                },
                separators=(",", ":"),
            ),
        )
        provider_request = request.model_copy(
            update={
                "source_text": request.source_text,
                "messages": [
                    {"role": "system", "content": prompt.system_message},
                    {"role": "user", "content": prompt.user_message},
                ],
                "response_schema": schema,
                "temperature": self.settings.llm_temperature,
                "max_tokens": maximum_tokens,
                "template_version": prompt.version,
                "context_metadata": context_metadata,
            }
        )
        if hasattr(self.gateway, "extract_with_metadata"):
            return self.gateway.extract_with_metadata(provider_request)
        extraction = self.gateway.extract(provider_request)
        provider_kind = getattr(self.gateway, "last_provider_kind", self.settings.llm_provider)
        return extraction, provider_kind


def _token_count(text: str) -> int:
    return len(text.encode("utf-8"))


def _fit_source_budget(source_text: str, token_budget: int) -> str:
    encoded_source = source_text.encode("utf-8")
    if _token_count(escape_untrusted_text(source_text)) <= token_budget:
        return source_text
    marker = "\n[...syllabus text truncated...]\n"
    marker_size = len(marker.encode("utf-8"))

    def candidate(byte_budget: int) -> str:
        if byte_budget <= 0:
            return ""
        if len(encoded_source) <= byte_budget:
            return source_text
        if byte_budget <= marker_size + 1:
            return encoded_source[:byte_budget].decode("utf-8", errors="ignore")
        content_budget = byte_budget - marker_size
        head_size = content_budget * 3 // 4
        tail_size = content_budget - head_size
        head = encoded_source[:head_size].decode("utf-8", errors="ignore")
        tail = encoded_source[-tail_size:].decode("utf-8", errors="ignore") if tail_size > 0 else ""
        return head + marker + tail

    low, high = 0, min(token_budget, len(encoded_source))
    best = ""
    while low <= high:
        middle = (low + high) // 2
        attempt = candidate(middle)
        if _token_count(escape_untrusted_text(attempt)) <= token_budget:
            best = attempt
            low = middle + 1
        else:
            high = middle - 1
    return best
