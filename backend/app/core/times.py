"""A time without a zone means UTC, everywhere (owner order 2026-11-14).

Python reads a naive datetime as the server's local time in `astimezone`, while the
engine's scope filter wrote it as UTC: on a server outside UTC a naive start or end chose
other day folders and rollup days than the rows it filtered, so a window near midnight
skipped or added a day. Request times are read with `UtcDateTime` at the API's edge, and
the engine's `QueryScope` applies `utc` again, so nothing downstream sees a naive time.
"""

from datetime import UTC, datetime
from typing import Annotated

from pydantic import AfterValidator


def utc(value: datetime) -> datetime:
    """The same instant in UTC; a time without a zone is taken to be UTC."""
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC)


def utc_of(value: object) -> datetime:
    """`utc` of a datetime or of its ISO text (a result cell)."""
    return utc(value if isinstance(value, datetime) else datetime.fromisoformat(str(value)))


def zoned(value: datetime) -> datetime:
    """A time without a zone as UTC (as `utc` reads it); one with a zone stays as given."""
    return value if value.tzinfo else utc(value)


def aware(v: object) -> datetime | None:
    """A result cell as a datetime, without a zone taken as UTC (a zone given is kept)."""
    if v is None:
        return None
    d = v if isinstance(v, datetime) else datetime.fromisoformat(str(v))
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def on_the_hour(t: datetime | None) -> bool:
    """Facts are per hour, so a range read from them must start on an hour. A start inside
    an hour (a half-hour zone's midnight, a range that is not a page window) reads that
    day from events instead: the hour would otherwise count events from before the start
    (a 20-hour AI usage range counted one more use than events did; 2026-11-01). The hour is
    the UTC hour the facts are kept by: 17:00 at +05:30 is inside one."""
    if t is None:
        return True
    u = t.astimezone(UTC)
    return u == u.replace(minute=0, second=0, microsecond=0)


def start_day(t: datetime | None) -> str | None:
    """The UTC day a range's start falls in when it is not on the hour, else None."""
    return None if on_the_hour(t) or t is None else t.astimezone(UTC).date().isoformat()


# Every time a request sends (query, path, or body). A zone given is kept as given.
UtcDateTime = Annotated[datetime, AfterValidator(zoned)]
