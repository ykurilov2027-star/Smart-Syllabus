from datetime import date
import json
from pathlib import Path
import random
import re
import time

from app.models import (
    Deadline,
    ProviderRequest,
    ProviderResponse,
    Score,
    SyllabusExtraction,
    SyllabusParseOutput,
    Topic,
)
from app.providers.base import Provider, ProviderError
from app.settings import Settings
from app.telemetry import log_event


def _normalize_text(value: str) -> str:
    return " ".join(value.strip().casefold().split())


class MockProvider(Provider):
    def __init__(self, settings: Settings, cases_path: Path | None = None) -> None:
        self.settings = settings
        path = cases_path or Path(__file__).resolve().parents[2] / "eval" / "cases.json"
        with path.open(encoding="utf-8") as cases_file:
            cases = json.load(cases_file)
        self.case_data = {case["case_id"]: case for case in cases}
        self.cases = {
            case["case_id"]: SyllabusExtraction.model_validate(case["expected"])
            for case in cases
        }
        self._source_to_case_id = {
            _normalize_text(case["source_text"]): case["case_id"]
            for case in cases
        }

    def generate(self, request: ProviderRequest) -> ProviderResponse:
        log_event(request.request_id, "provider", "Mock provider invoked")
        delay_s = self.settings.mock_delay_ms / 1000
        if delay_s > self.settings.llm_timeout_s:
            time.sleep(self.settings.llm_timeout_s)
            raise ProviderError("timeout")
        if delay_s:
            time.sleep(delay_s)

        if random.random() < self.settings.mock_failure_rate:
            failure_kind = self.settings.mock_failure_kind
            if failure_kind in {"timeout", "rate_limit", "unavailable"}:
                raise ProviderError(
                    failure_kind,
                    True,
                    1 if failure_kind == "rate_limit" else None,
                )
            malformed = "not-json" if failure_kind == "invalid_json" else '{"deadlines":['
            return ProviderResponse(output_json=malformed, model=request.model)

        resolved_case_id = request.case_id
        if resolved_case_id is None:
            resolved_case_id = self._source_to_case_id.get(_normalize_text(request.source_text))

        if resolved_case_id is None:
            output = _heuristic_mock_extract(request.source_text)
        else:
            result = self.cases.get(resolved_case_id)
            if result is None:
                raise ProviderError("bad_request", False)
            case_data = self.case_data[resolved_case_id]
            completeness = case_data.get("completeness", "complete")
            output = SyllabusParseOutput(
                **result.model_dump(exclude={"completeness", "missing_information"}),
                completeness=completeness,
                missing_information=case_data.get(
                    "missing_information",
                    ["The syllabus does not specify dates, topics, or scores."]
                    if completeness == "incomplete"
                    else [],
                ),
            )
        return ProviderResponse(output_json=output.model_dump_json(), model=request.model)


def _heuristic_mock_extract(source_text: str) -> SyllabusParseOutput:
    """Deterministic fallback extractor for ad-hoc mock text without a case_id."""
    deadlines: list[Deadline] = []
    scores: list[Score] = []
    topics: list[Topic] = []

    for line in source_text.splitlines():
        for sentence in re.split(r"[.!?\n]+", line):
            segment = sentence.strip()
            if not segment:
                continue
            date_match = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", segment)
            if date_match:
                try:
                    parsed_date = date.fromisoformat(date_match.group(1))
                    prefix = segment[:date_match.start()].strip(" :-–—")
                    title = (prefix or segment)[:160]
                    if title:
                        deadlines.append(Deadline(title=title, due_date=parsed_date, description=None))
                except ValueError:
                    pass

            score_match = re.search(
                r"(\d+(?:\.\d+)?)\s*(?:/|of|з|із)\s*(\d+(?:\.\d+)?)\s*(?:points?|балів|бал|pts)\b",
                segment,
                flags=re.IGNORECASE,
            )
            if score_match:
                points = float(score_match.group(1))
                max_points = float(score_match.group(2))
                if max_points > 0 and points <= max_points:
                    prefix = segment[:score_match.start()].strip(" :-–—")
                    name = (prefix or score_match.group(0))[:160]
                    if name:
                        scores.append(Score(name=name, points=points, max_points=max_points))

    if not any((deadlines, topics, scores)):
        return SyllabusParseOutput(
            deadlines=[],
            topics=[],
            scores=[],
            completeness="incomplete",
            missing_information=["No syllabus details could be identified."],
        )

    missing: list[str] = []
    if not deadlines:
        missing.append("Explicit deadline dates were not found.")
    if not topics:
        missing.append("Course topics were not explicitly matched in mock mode.")
    if not scores:
        missing.append("Point breakdown was not found.")
    return SyllabusParseOutput(
        deadlines=deadlines[:50],
        topics=topics[:50],
        scores=scores[:50],
        completeness="incomplete" if missing else "complete",
        missing_information=missing,
    )
