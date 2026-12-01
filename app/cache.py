import hashlib
import json


def build_cache_key(
    *,
    model: str,
    template_version: str,
    schema: dict,
    temperature: float,
    max_tokens: int,
    normalized_source: str,
    owner_id: str,
) -> str:
    payload = {
        "model": model,
        "template_version": template_version,
        "schema": schema,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "owner_id": owner_id,
        "source_text": normalized_source,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
