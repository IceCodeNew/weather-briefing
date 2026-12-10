from __future__ import annotations

import json
import re
from functools import cache
from importlib import resources
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

_LANGUAGE_TAG = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*")


def normalize_language_tag(value: str) -> str:
    value = value.strip()
    if _LANGUAGE_TAG.fullmatch(value) is None:
        msg = "Language must be a basic BCP 47-like language tag"
        raise ValueError(msg)
    parts = value.split("-")
    return "-".join([parts[0].lower(), *(p.title() if len(p) == 4 else p.upper() for p in parts[1:])])  # noqa: PLR2004


def match_language(requested: str | None, supported: Collection[str], default: str) -> str:
    if requested is None:
        return default
    parts = normalize_language_tag(requested).split("-")
    while parts:
        if (candidate := "-".join(parts)) in supported:
            return candidate
        parts.pop()
    return default


def localized_labels(language: str, translations: Mapping[str, Mapping[str, str]]) -> Mapping[str, str]:
    normalized = normalize_language_tag(language)
    for candidate in (normalized, normalized.split("-", maxsplit=1)[0]):
        if candidate in translations:
            return translations[candidate]
    msg = f"No document scaffold labels for language: {normalized}"
    raise ValueError(msg)


@cache
def _raw_localization() -> dict[str, Any]:
    return json.loads(resources.files("weather_briefing.data").joinpath("localization.json").read_text("utf-8"))


@cache
def localization_table(name: str) -> Mapping[str, Mapping[str, str]]:
    data = _raw_localization()
    table: dict[str, Mapping[str, str]] = dict(data["tables"][name])
    for alias, target in data["aliases"].get(name, {}).items():
        table[alias] = table[target]
    return table
