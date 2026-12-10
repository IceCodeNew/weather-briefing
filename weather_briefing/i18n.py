from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import cache
from importlib import resources
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

_LANGUAGE_TAG = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*")


def normalize_language_tag(value: str) -> str:
    value = value.strip()
    if _LANGUAGE_TAG.fullmatch(value) is None:
        msg = "Language must be a basic BCP 47-like language tag"
        raise ValueError(msg)
    parts = value.split("-")
    return "-".join([parts[0].lower(), *(p.title() if len(p) == 4 else p.upper() for p in parts[1:])])  # noqa: PLR2004


@dataclass(frozen=True, slots=True)
class LanguageSupport:
    default: str
    supported: tuple[str, ...]
    api_codes: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        default = normalize_language_tag(self.default)
        supported = tuple(normalize_language_tag(v) for v in self.supported)
        if not supported or default not in supported or len(set(supported)) != len(supported):
            msg = "Language support must contain a unique supported default language"
            raise ValueError(msg)
        codes = tuple((normalize_language_tag(lang), code.strip()) for lang, code in self.api_codes)
        if codes and (
            any(not code for _, code in codes)
            or len({lang for lang, _ in codes}) != len(codes)
            or {lang for lang, _ in codes} != set(supported)
        ):
            msg = "Language API codes must uniquely cover every supported language"
            raise ValueError(msg)
        object.__setattr__(self, "default", default)
        object.__setattr__(self, "supported", supported)
        object.__setattr__(self, "api_codes", codes)

    def match(self, requested: str | None) -> str:
        if requested is None:
            return self.default
        parts = normalize_language_tag(requested).split("-")
        while parts:
            candidate = "-".join(parts)
            if candidate in self.supported:
                return candidate
            parts.pop()
        return self.default

    def api_code(self, selected: str | None = None) -> str:
        lang = self.default if selected is None else normalize_language_tag(selected)
        if lang not in self.supported:
            msg = f"Provider does not support output language: {lang}"
            raise ValueError(msg)
        return dict(self.api_codes)[lang] if self.api_codes else lang

    @classmethod
    def fixed(cls, language: str) -> LanguageSupport:
        return cls(default=language, supported=(language,))


def localized_labels(language: str, translations: Mapping[str, Mapping[str, str]]) -> Mapping[str, str]:
    normalized = normalize_language_tag(language)
    for candidate in (normalized, normalized.split("-", maxsplit=1)[0]):
        if candidate in translations:
            return translations[candidate]
    msg = f"No document scaffold labels for language: {normalized}"
    raise ValueError(msg)


@cache
def _raw_localization() -> dict[str, dict[str, dict[str, str]]]:
    return json.loads(resources.files("weather_briefing.data").joinpath("localization.json").read_text("utf-8"))


@cache
def localization_table(name: str) -> Mapping[str, Mapping[str, str]]:
    data = _raw_localization()
    table: dict[str, Mapping[str, str]] = dict(data["tables"][name])
    for alias, target in data["aliases"].get(name, {}).items():
        table[alias] = table[target]
    return table
