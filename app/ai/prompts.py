import json
import re
from dataclasses import dataclass
from pathlib import Path


_TEMPLATE_PATH = Path(__file__).resolve().parents[2] / "prompts" / "syllabus_parse" / "v1.md"
_METADATA_PATTERN = re.compile(r"^([a-z_]+):\s*(.*?)\s*$")
_VALUE_PATTERN = re.compile(r"\{\{([a-z_]+)\}\}")


@dataclass(frozen=True)
class RenderedPrompt:
    version: str
    model_role: str
    temperature: float
    max_tokens: int
    system_message: str
    user_message: str


def render_syllabus_prompt(
    source_text: str,
    output_schema: dict[str, object],
    *,
    template_path: Path = _TEMPLATE_PATH,
) -> RenderedPrompt:
    raw = template_path.read_text(encoding="utf-8")
    if not raw.startswith("---\n"):
        raise ValueError("Prompt metadata header is missing.")
    _, metadata_block, body = raw.split("---\n", 2)
    metadata: dict[str, str] = {}
    for line in metadata_block.splitlines():
        match = _METADATA_PATTERN.fullmatch(line)
        if match is None:
            raise ValueError("Prompt metadata is malformed.")
        metadata[match.group(1)] = match.group(2)
    required = {"version", "model_role", "temperature", "max_tokens", "output_schema_version"}
    if set(metadata) != required:
        raise ValueError("Prompt metadata fields are invalid.")

    values = {
        "syllabus_text": escape_untrusted_text(source_text),
        "output_schema": json.dumps(output_schema, ensure_ascii=False, separators=(",", ":")),
    }

    def substitute(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in values:
            raise ValueError("Prompt template contains an unsupported placeholder.")
        return values[name]

    rendered = _VALUE_PATTERN.sub(substitute, body).strip()
    if _VALUE_PATTERN.search(rendered):
        raise ValueError("Prompt template contains an unresolved placeholder.")
    if "---USER DATA---" not in rendered:
        raise ValueError("Prompt template is missing the untrusted-data boundary.")
    system_message, user_message = rendered.split("---USER DATA---", 1)
    try:
        temperature = float(metadata["temperature"])
        max_tokens = int(metadata["max_tokens"])
    except ValueError as exc:
        raise ValueError("Prompt generation settings are invalid.") from exc
    return RenderedPrompt(
        version=metadata["version"],
        model_role=metadata["model_role"],
        temperature=temperature,
        max_tokens=max_tokens,
        system_message=system_message.strip(),
        user_message=user_message.strip(),
    )


def escape_untrusted_text(source_text: str) -> str:
    return source_text.replace("<<<", r"\u003c\u003c\u003c").replace(
        ">>>", r"\u003e\u003e\u003e"
    )
