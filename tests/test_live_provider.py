import os

import pytest

from app.ai.prompts import render_syllabus_prompt
from app.models import ProviderRequest, SyllabusParseOutput
from app.providers.gemini_compat import GeminiCompatibleProvider
from app.settings import Settings


@pytest.mark.live
def test_real_provider_returns_structured_output() -> None:
    if os.getenv("LIVE_TESTS") != "1":
        pytest.skip("Set LIVE_TESTS=1 to allow a real model call.")
    settings = Settings.from_env()
    if settings.llm_provider != "gemini_compat" or not settings.llm_api_key:
        pytest.skip("Configure gemini_compat and its API key in the local environment.")

    source = "Final exam on 2026-12-01 is worth 20 of 100 points."
    schema = SyllabusParseOutput.model_json_schema()
    prompt = render_syllabus_prompt(source, schema)
    response = GeminiCompatibleProvider(settings).generate(
        ProviderRequest(
            request_id="live-test",
            source_text=source,
            model=settings.llm_model,
            messages=[
                {"role": "system", "content": prompt.system_message},
                {"role": "user", "content": prompt.user_message},
            ],
            response_schema=schema,
            temperature=prompt.temperature,
            max_tokens=min(settings.llm_max_tokens, prompt.max_tokens),
            template_version=prompt.version,
        )
    )

    assert SyllabusParseOutput.model_validate_json(response.output_json)
