from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
SyllabusSourceText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100000)]


def _validate_completeness(
    completeness: Literal["complete", "incomplete"],
    missing_information: list[str],
) -> None:
    if completeness == "incomplete" and not missing_information:
        raise ValueError("Incomplete output must describe missing information.")
    if completeness == "complete" and missing_information:
        raise ValueError("Complete output cannot list missing information.")


class Deadline(ContractModel):
    title: NonEmptyText
    due_date: date | None
    description: str | None = None


class Topic(ContractModel):
    title: NonEmptyText
    description: str | None = None


class Score(ContractModel):
    name: NonEmptyText
    points: float = Field(ge=0, allow_inf_nan=False)
    max_points: float = Field(gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def points_do_not_exceed_maximum(self) -> "Score":
        if self.points > self.max_points:
            raise ValueError("points cannot exceed max_points.")
        return self


class SyllabusExtraction(ContractModel):
    deadlines: list[Deadline] = Field(default_factory=list)
    topics: list[Topic] = Field(default_factory=list)
    scores: list[Score] = Field(default_factory=list)
    completeness: Literal["complete", "incomplete"] = "complete"
    missing_information: list[NonEmptyText] = Field(default_factory=list)

    @model_validator(mode="after")
    def completeness_is_explicit(self) -> "SyllabusExtraction":
        _validate_completeness(self.completeness, self.missing_information)
        return self


class SyllabusParseOutput(ContractModel):
    deadlines: list[Deadline]
    topics: list[Topic]
    scores: list[Score]
    completeness: Literal["complete", "incomplete"]
    missing_information: list[NonEmptyText]

    @model_validator(mode="after")
    def completeness_is_explicit(self) -> "SyllabusParseOutput":
        _validate_completeness(self.completeness, self.missing_information)
        return self

    def to_extraction(self) -> SyllabusExtraction:
        return SyllabusExtraction(
            deadlines=self.deadlines,
            topics=self.topics,
            scores=self.scores,
            completeness=self.completeness,
            missing_information=self.missing_information,
        )


class ParseRequest(ContractModel):
    source_text: SyllabusSourceText
    case_id: NonEmptyText | None = None


class SyllabusUpdateRequest(ContractModel):
    source_text: SyllabusSourceText
    result: SyllabusExtraction
    expected_revision: int = Field(ge=1)
    confirmed: bool


class ParseResponse(ContractModel):
    record_id: str
    result: SyllabusExtraction
    revision: int = 1
    provider_kind: Literal["main", "fallback", "cache", "degraded", "mock", "recorded", "gemini_compat"] = "mock"
    confirmed: bool = False


class UIConfigResponse(ContractModel):
    parse_request_schema: dict[str, object]
    file_upload_enabled: bool = False


class SyllabusRevision(ContractModel):
    revision: int
    result: SyllabusExtraction
    saved_at: datetime
    confirmed: bool
    provider_kind: Literal["main", "fallback", "cache", "degraded", "mock", "recorded", "gemini_compat"]
    validation_signals: list[str]


class SyllabusHistoryResponse(ContractModel):
    record_id: str
    revisions: list[SyllabusRevision]


class ProviderRequest(ContractModel):
    request_id: str
    source_text: str
    case_id: str | None = None
    owner_id: str = "local"
    model: str
    messages: list[dict[str, str]] = Field(default_factory=list)
    response_schema: dict[str, object] = Field(default_factory=dict)
    temperature: float = 0
    max_tokens: int = 1024
    template_version: str = "v1"
    context_metadata: list[dict[str, object]] = Field(default_factory=list)
    validation_feedback: str | None = None
    cache_bypass: bool = False


class ProviderResponse(ContractModel):
    output_json: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = Field(default=0, ge=0, allow_inf_nan=False)
    latency_ms: float = Field(default=0, ge=0, allow_inf_nan=False)
    time_to_first_chunk_ms: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class ApiError(ContractModel):
    kind: str
    message: str
    retryable: bool
    request_id: str
    field_errors: dict[str, str] | None = None


class ErrorResponse(ContractModel):
    error: ApiError


class StoredRecord(ContractModel):
    record_id: str
    result: SyllabusExtraction
    created_at: datetime
    revision: int = 1
    provider_kind: Literal["main", "fallback", "cache", "degraded", "mock", "recorded", "gemini_compat"] = "mock"
    confirmed: bool = False
    validation_signals: list[str] = Field(default_factory=list)
    idempotency_key: str | None = None


class HealthResponse(ContractModel):
    status: str
    version: str
    provider: str
    model: str
    mode: str
    storage: str
    additional_component: str
    uptime_s: float
    ai_enabled: bool = True
    circuit_breaker: str = "closed"
    cache_enabled: bool = False
