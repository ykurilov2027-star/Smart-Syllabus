import json
import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

_LOGGER_NAME = "smart_syllabus"


def configure_logging(log_file: Path) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(_LOGGER_NAME)
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()
    handler = RotatingFileHandler(
        log_file,
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def mask_secrets(value: object) -> object:
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            key_text = str(key).lower()
            if any(secret in key_text for secret in ("key", "secret", "token", "authorization")):
                result[str(key)] = "[REDACTED]"
            else:
                result[str(key)] = mask_secrets(item)
        return result
    if isinstance(value, list):
        return [mask_secrets(item) for item in value]
    if isinstance(value, str):
        return re.sub(
            r"(?i)(api[_-]?key|authorization|secret|token)\s*[:=]\s*[^\s,;]+",
            r"\1=[REDACTED]",
            value,
        )
    return value


def log_event(
    request_id: str,
    stage: str,
    message: str = "",
    *,
    provider: str | None = None,
    model: str | None = None,
    prompt_version: str | None = None,
    schema_version: str | None = None,
    attempt: int | None = None,
    duration_ms: float | None = None,
    ttft_ms: float | None = None,
    status: str | None = None,
    kind: str | None = None,
    provider_kind: str | None = None,
    cached: bool | None = None,
    tokens: object | None = None,
    cost: float | None = None,
    context: object | None = None,
) -> None:
    event: dict[str, object] = {
        "request_id": str(request_id),
        "stage": str(stage),
    }
    optional = {
        "provider": provider,
        "model": model,
        "prompt_version": prompt_version,
        "schema_version": schema_version,
        "attempt": attempt,
        "duration_ms": duration_ms,
        "ttft_ms": ttft_ms,
        "status": status,
        "kind": kind,
        "provider_kind": provider_kind,
        "cached": cached,
        "tokens": tokens,
        "cost": cost,
        "context": context,
    }
    for key, value in optional.items():
        if value is not None:
            event[key] = mask_secrets(value)
    level = logging.WARNING if status == "warning" else logging.INFO
    logging.getLogger(_LOGGER_NAME).log(level, json.dumps(mask_secrets(event), ensure_ascii=False))
