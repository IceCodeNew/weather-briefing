from __future__ import annotations

import re

import pendulum

_OFFSET_SUFFIX = re.compile(r"(?:Z|[+-][0-9]{2}:?[0-9]{2})$")


def require_aware_datetime(value: pendulum.DateTime, *, context: str) -> pendulum.DateTime:
    if value.tzinfo is None:
        msg = f"{context} must include explicit timezone information"
        raise ValueError(msg)
    return value


def _parse_dt(value: str, *, tz: str | None = None, context: str) -> pendulum.DateTime:
    parsed = pendulum.parse(value, strict=True) if tz is None else pendulum.parse(value, strict=True, tz=tz)
    if not isinstance(parsed, pendulum.DateTime):
        msg = f"{context} must include a date and time"
        raise ValueError(msg)  # noqa: TRY004
    return require_aware_datetime(parsed, context=context)


def parse_aware_datetime(value: str, *, context: str) -> pendulum.DateTime:
    if not _OFFSET_SUFFIX.search(value):
        msg = f"{context} must include an explicit UTC offset or Z suffix"
        raise ValueError(msg)
    return _parse_dt(value, context=context)


def parse_datetime_with_default_timezone(value: str, default_timezone: str, *, context: str) -> pendulum.DateTime:
    if _OFFSET_SUFFIX.search(value):
        return parse_aware_datetime(value, context=context)
    if not default_timezone:
        msg = f"{context} requires a provider default timezone"
        raise ValueError(msg)
    if _OFFSET_SUFFIX.fullmatch(default_timezone):
        return parse_aware_datetime(f"{value}{default_timezone}", context=context)
    return _parse_dt(value, tz=default_timezone, context=context)


def datetime_timezone_specifier(value: pendulum.DateTime, *, context: str) -> str:
    aware = require_aware_datetime(value, context=context)
    return aware.timezone_name or aware.format("Z")
