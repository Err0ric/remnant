"""What the browser extension may send, and the line each record is stored as (ADR-0056).

Metadata only (owner, 2026-11-22): the site, the account where the browser shows it, prompt
count and length, attachment name, type, and size, paste size. Never prompt text, file
contents, or keystrokes. Every model ignores fields it does not name, so a `text`,
`prompt`, `content`, or `title` key is dropped before anything is written, and each field
has a strict type and bounds. The stored line is built from the validated model only, so
the event's `raw` is exactly what was stored (CLAUDE.md rule 5).
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)
from pydantic_core import PydanticCustomError

from app.ai.catalog import DOMAIN
from app.core.errors import ParamInvalidError

MAX_RECORDS = 500  # records in one request
MAX_FUTURE = timedelta(days=1)  # a record dated later than this is refused
ACTIVE_SLACK_S = 60  # a visit's active seconds may pass its length by this much (rounding)
_STRICT = ConfigDict(extra="ignore", strict=True, frozen=True)
_PRINTABLE = r"^[^\x00-\x1f\x7f]+$"
_BOUNDS = ("min_length", "max_length", "ge", "le")  # the only context a refusal repeats


def _host(value: object) -> object:
    """The host name alone: any scheme, user, port, path, query, or fragment cut off."""
    if not isinstance(value, str):
        return value
    text = value.strip().lower().split("://", 1)[-1]
    text = re.split(r"[/?#\\]", text, maxsplit=1)[0].rsplit("@", 1)[-1]
    return text.split(":", 1)[0].rstrip(".")


def _domain(value: str) -> str:
    if not DOMAIN.fullmatch(value):
        raise ValueError("host must be a host name")
    return value


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


Host = Annotated[str, BeforeValidator(_host), AfterValidator(_domain)]
Time = Annotated[AwareDatetime, AfterValidator(_utc)]
Text = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200, pattern=_PRINTABLE)
]
Count = Annotated[int, Field(ge=1, le=10_000)]
Chars = Annotated[int, Field(ge=0, le=10_000_000)]
Bytes = Annotated[int, Field(ge=0, le=100 * 2**30)]


class _Record(BaseModel):
    model_config = _STRICT

    time: Time
    host: Host
    account: Text | None = None  # as the browser profile or policy shows it
    device: Text | None = None  # from policy
    extension_version: Annotated[str, StringConstraints(pattern=r"^\d{1,5}(\.\d{1,5}){0,3}$")]

    def latest(self) -> datetime:
        return self.time


class Visit(_Record):
    kind: Literal["visit"]
    start: Time
    end: Time
    active_seconds: Annotated[int, Field(ge=0, le=86_400)]

    @model_validator(mode="after")
    def _span(self) -> Self:
        # Named error types, so a refusal says which rule without repeating a value.
        span = (self.end - self.start).total_seconds()
        if span < 0:
            raise PydanticCustomError("end_before_start", "A visit ends after it starts")
        if span > 86_400:
            raise PydanticCustomError("visit_over_a_day", "A visit lasts at most a day")
        if self.active_seconds > span + ACTIVE_SLACK_S:
            raise PydanticCustomError("active_over_visit", "Active time is within the visit")
        return self

    def latest(self) -> datetime:
        return max(self.time, self.end)


class Prompt(_Record):
    kind: Literal["prompt"]
    count: Count
    total_chars: Chars


class Paste(_Record):
    kind: Literal["paste"]
    count: Count
    total_chars: Chars


def _extension(name: str) -> str | None:
    stem, dot, ext = name.rpartition(".")
    return ext.lower() if dot and stem and re.fullmatch(r"[A-Za-z0-9]{1,16}", ext) else None


class File(BaseModel):
    model_config = _STRICT

    name: Annotated[str, StringConstraints(min_length=1, max_length=200, pattern=_PRINTABLE)]
    type: str | None = None  # from the name's extension only, never from the content
    size: Bytes

    @model_validator(mode="before")
    @classmethod
    def _from_name(cls, data: Any) -> Any:
        if isinstance(data, dict) and isinstance(data.get("name"), str):
            name = data["name"].strip()[:200]
            return {**data, "name": name, "type": _extension(name)}
        return data


class Upload(_Record):
    kind: Literal["upload"]
    count: Count
    total_bytes: Bytes
    files: list[File] = Field(default_factory=list, max_length=100)


Record = Annotated[Visit | Prompt | Upload | Paste, Field(discriminator="kind")]


class Batch(BaseModel):
    model_config = _STRICT

    records: list[Record] = Field(min_length=1, max_length=MAX_RECORDS)


def parse(data: bytes) -> Batch:
    """The request's records, or ParamInvalidError naming the first problem's place and
    rule only: never the value sent, which could be text that must not be kept (T96).
    Pydantic's own messages can quote it (an unknown `kind`), so only the error type and
    our own numeric bounds are used."""
    try:
        return Batch.model_validate_json(data)
    except ValidationError as exc:
        err = exc.errors(include_url=False, include_input=False)[0]
        where = ".".join(str(p) for p in err["loc"]) or "body"
        ctx = err.get("ctx") or {}
        bounds = [f"{k} {ctx[k]}" for k in _BOUNDS if isinstance(ctx.get(k), int)]
        raise ParamInvalidError(
            f"{where}: {err['type']}" + (f" ({', '.join(bounds)})" if bounds else "")
        ) from exc


def line(record: Visit | Prompt | Upload | Paste, client: str | None, token_id: str) -> bytes:
    """One stored line: the validated fields, the address it came from, and the token id
    (never the token), so a browser row shows who reported it (ADR-0056, T97)."""
    fields = record.model_dump(mode="json", exclude={"kind"}, exclude_none=True)
    out = {
        "event": f"browser.{record.kind}",
        **fields,
        "client": client or "",
        "token_id": token_id,
    }
    return json.dumps(out, separators=(",", ":"), ensure_ascii=False).encode() + b"\n"
