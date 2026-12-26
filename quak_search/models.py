"""Pydantic models for the agent-search/1 HTTP contract."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

CONTRACT_VERSION = "agent-search/1"
MAX_WHY_CHARS = 300
MAX_WARNING_DETAIL_CHARS = 300

SliceKind = Literal["section", "table", "chart"]
WarningCode = Literal[
    "login_required",
    "not_found",
    "outdated",
    "injection",
    "partial",
    "other",
]
ErrorCode = Literal["unsupported", "blocked", "not_found", "internal"]


def _truncate_text(value: str, limit: int) -> str:
    cleaned = " ".join(value.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3].rstrip() + "..."


class FreshnessFilter(BaseModel):
    max_age_days: int = Field(gt=0)


class AccountCredentials(BaseModel):
    username: str = ""
    password: str = ""
    login_url: str = ""
    cookie: str = ""

    def __repr__(self) -> str:
        return f"AccountCredentials(username={self.username!r}, login_url={self.login_url!r}, password='***', cookie='***')"

    __str__ = __repr__


class FindSource(BaseModel):
    search_url: str


class FindRequest(BaseModel):
    contract: str
    query: str
    role: str | None = None
    freshness: FreshnessFilter | None = None
    source: FindSource | None = None
    account: AccountCredentials | None = None


class FindResult(BaseModel):
    url: str
    title: str
    date: str | None = None
    trust: float
    why: str

    @field_validator("trust", mode="before")
    @classmethod
    def _clamp_trust(cls, value: float) -> float:
        num = float(value)
        return round(max(0.0, min(1.0, num)), 4)

    @field_validator("why", mode="before")
    @classmethod
    def _bound_why(cls, value: str) -> str:
        return _truncate_text(str(value or ""), MAX_WHY_CHARS)


class FindResponse(BaseModel):
    results: list[FindResult] = Field(default_factory=list)


class InspectRequest(BaseModel):
    contract: str
    url: str
    query: str
    account: AccountCredentials | None = None


class SliceSummary(BaseModel):
    slice_id: str = Field(min_length=1, max_length=200)
    kind: SliceKind
    title: str
    tokens: int = Field(ge=0)


class WarningItem(BaseModel):
    code: WarningCode
    detail: str

    @field_validator("detail", mode="before")
    @classmethod
    def _bound_detail(cls, value: str) -> str:
        return _truncate_text(str(value or ""), MAX_WARNING_DETAIL_CHARS)


class InspectResponse(BaseModel):
    outline: list[SliceSummary] = Field(default_factory=list)
    warnings: list[WarningItem] = Field(default_factory=list)


class OpenRequest(BaseModel):
    contract: str
    url: str
    slice_id: str
    account: AccountCredentials | None = None


class OpenResponse(BaseModel):
    slice_id: str
    kind: SliceKind
    content: str
    date: str | None = None
    warnings: list[WarningItem] = Field(default_factory=list)


class ErrorDetail(BaseModel):
    code: ErrorCode
    message: str


class ErrorEnvelope(BaseModel):
    error: ErrorDetail

    @classmethod
    def make(cls, code: ErrorCode, message: str) -> ErrorEnvelope:
        return cls(error=ErrorDetail(code=code, message=message))
