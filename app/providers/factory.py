from app.providers.base import Provider
from app.providers.gemini_compat import GeminiCompatibleProvider
from app.providers.mock import MockProvider
from app.providers.recorded import RecordedProvider
from app.settings import Settings


def create_provider(settings: Settings) -> Provider:
    if settings.llm_provider == "mock":
        return MockProvider(settings)
    if settings.llm_provider == "gemini_compat":
        return GeminiCompatibleProvider(settings)
    if settings.llm_provider == "recorded":
        passthrough = (
            None
            if settings.record_mode == "replay"
            else GeminiCompatibleProvider(settings)
        )
        return RecordedProvider(
            settings.record_mode,
            settings.recordings_path,
            passthrough,
        )
    raise ValueError("Unsupported LLM provider configuration.")
