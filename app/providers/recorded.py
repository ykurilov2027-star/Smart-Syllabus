import hashlib
import json
from pathlib import Path

from app.models import ProviderRequest, ProviderResponse, SyllabusExtraction, SyllabusParseOutput
from app.providers.base import Provider, ProviderError


def recording_key(request: ProviderRequest) -> str:
    messages = list(request.messages)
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
    payload = {
        "model": request.model,
        "messages": messages,
        "temperature": request.temperature,
        "max_tokens": request.max_tokens,
        "response_schema": request.response_schema,
        "template_version": request.template_version,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class RecordedProvider(Provider):
    def __init__(
        self,
        mode: str,
        recordings_path: Path,
        passthrough: Provider | None = None,
    ) -> None:
        self.mode = mode
        self.recordings_path = recordings_path
        self.passthrough = passthrough
        if mode not in {"replay", "record", "passthrough"}:
            raise ValueError("Invalid recorded provider mode.")
        if mode != "replay" and passthrough is None:
            raise ValueError("Recorded provider passthrough is not configured.")

    def generate(self, request: ProviderRequest) -> ProviderResponse:
        key = recording_key(request)
        if self.mode == "replay":
            path = self.recordings_path / f"{key}.json"
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError as exc:
                raise ProviderError("bad_request", False) from exc
            return ProviderResponse.model_validate(data)

        if self.passthrough is None:
            raise ProviderError("unavailable", False)
        response = self.passthrough.generate(request)
        if self.mode == "record":
            self._record_safe_fixture(key, request, response)
        return response

    def _record_safe_fixture(
        self,
        key: str,
        request: ProviderRequest,
        response: ProviderResponse,
    ) -> None:
        cases_path = Path(__file__).resolve().parents[2] / "eval" / "cases.json"
        with cases_path.open(encoding="utf-8") as cases_file:
            cases = json.load(cases_file)
        case = next(
            (
                item
                for item in cases
                if item["source_text"] == request.source_text
                and item["case_id"] == request.case_id
            ),
            None,
        )
        if case is None:
            return
        try:
            actual = SyllabusParseOutput.model_validate_json(response.output_json)
            expected_result = SyllabusExtraction.model_validate(case["expected"])
            expected = SyllabusParseOutput(
                **expected_result.model_dump(
                    exclude={"completeness", "missing_information"}
                ),
                completeness="complete",
                missing_information=[],
            )
        except (ValueError, TypeError):
            return
        if actual != expected:
            return
        self.recordings_path.mkdir(parents=True, exist_ok=True)
        destination = self.recordings_path / f"{key}.json"
        destination.write_text(
            response.model_dump_json(),
            encoding="utf-8",
        )
