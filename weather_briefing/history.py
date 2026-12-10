from __future__ import annotations

import hashlib
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from .llm import serialize_llm_payload

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .models import SourceDocument

_FINGERPRINT_CHUNK_SIZE = 64 * 1024

Role = Literal["latest", "retention_baseline", "recent_change"]


@dataclass(frozen=True, slots=True)
class HistoricalContextOverflow:
    source_id: str
    role: Literal["latest", "retention_baseline"]
    reason: Literal["document_limit", "character_limit"]
    fingerprint: str


@dataclass(frozen=True, slots=True)
class BoundedContextHistory:
    payload: list[dict[str, object]]
    documents: tuple[SourceDocument, ...]
    overflows: tuple[HistoricalContextOverflow, ...]


def _doc_value(doc: SourceDocument) -> tuple[str, str, str, str, str | None]:
    if doc.history_value is not None:
        return doc.name, doc.url, doc.language, doc.history_value, None
    return doc.name, doc.url, doc.language, doc.content, doc.history_summary


def _encoded_chunks(text: str) -> Iterator[bytes]:
    for start in range(0, len(text), _FINGERPRINT_CHUNK_SIZE):
        yield text[start : start + _FINGERPRINT_CHUNK_SIZE].encode()


def _fingerprint(role: str, doc: SourceDocument) -> str:
    h = hashlib.sha256()
    for part in (role, *_doc_value(doc)):
        text = part or ""
        if len(text) <= _FINGERPRINT_CHUNK_SIZE:
            encoded = text.encode()
            h.update(len(encoded).to_bytes(8, "big"))
            h.update(encoded)
        else:
            size = sum(len(chunk) for chunk in _encoded_chunks(text))
            h.update(size.to_bytes(8, "big"))
            for chunk in _encoded_chunks(text):
                h.update(chunk)
    return h.hexdigest()


def serialize_context_document(doc: SourceDocument, *, history_role: Role, compact: bool = False) -> dict[str, object]:
    entry: dict[str, object] = {
        "source_id": doc.id,
        "name": doc.name,
        "url": doc.url,
        "language": doc.language,
        "content": doc.history_summary if compact else doc.content,
        "history_role": history_role,
    }
    if compact:
        entry["content_compacted"] = True
        entry["original_content_characters"] = len(doc.content)
    return entry


def context_budget_fingerprints(overflows: tuple[HistoricalContextOverflow, ...]) -> dict[str, str]:
    grouped: dict[str, list[str]] = {}
    for ov in overflows:
        grouped.setdefault(ov.source_id, []).append(ov.fingerprint)
    return {sid: hashlib.sha256("\0".join(sorted(fps)).encode()).hexdigest() for sid, fps in grouped.items()}


def _select_candidates(  # noqa: C901
    documents: tuple[SourceDocument, ...], max_documents: int
) -> tuple[list[tuple[SourceDocument, Role]], list[HistoricalContextOverflow]]:
    by_source: dict[str, tuple[tuple[int, SourceDocument], deque[tuple[int, SourceDocument]]]] = {}
    for idx, doc in enumerate(documents):
        if (entry := by_source.get(doc.id)) is None:
            snap = (idx, doc)
            by_source[doc.id] = (snap, deque((snap,), maxlen=max_documents))
        elif _doc_value(entry[1][-1][1]) != _doc_value(doc):
            entry[1].append((idx, doc))
    ordered = sorted(by_source.values(), key=lambda item: item[1][-1][0], reverse=True)
    mandatory: list[tuple[int, SourceDocument, Literal["latest", "retention_baseline"]]] = []
    seen: set[int] = set()
    for role in ("latest", "retention_baseline"):
        for baseline, recent in ordered:
            idx, doc = recent[-1] if role == "latest" else baseline
            if idx not in seen:
                mandatory.append((idx, doc, role))
                seen.add(idx)
    candidates: list[tuple[SourceDocument, Role]] = [(doc, role) for _, doc, role in mandatory[:max_documents]]
    omitted = [
        HistoricalContextOverflow(doc.id, role, "document_limit", _fingerprint(role, doc))
        for _, doc, role in mandatory[max_documents:]
    ]
    depth = 2
    while len(candidates) < max_documents:
        added = False
        for _, recent in ordered:
            if len(recent) > depth:
                candidates.append((recent[-depth][1], "recent_change"))
                if len(candidates) == max_documents:
                    break
                added = True
        if not added:
            break
        depth += 1
    return candidates, omitted


def bounded_context_history(
    documents: tuple[SourceDocument, ...], *, max_documents: int, max_characters: int
) -> BoundedContextHistory:
    candidates, overflows = _select_candidates(documents, max_documents)
    selected: list[tuple[SourceDocument, Role, dict[str, object]]] = []
    for doc, role in candidates:
        entry = serialize_context_document(doc, history_role=role)
        if len(serialize_llm_payload([*(e for _, _, e in selected), entry])) <= max_characters:
            selected.append((doc, role, entry))
            continue
        if doc.history_summary:
            entry = serialize_context_document(doc, history_role=role, compact=True)
            if len(serialize_llm_payload([*(e for _, _, e in selected), entry])) <= max_characters:
                selected.append((doc, role, entry))
                continue
        if role == "recent_change":
            continue
        compactable = sorted(
            (
                (saved, idx, c_entry)
                for idx, (s_doc, s_role, s_entry) in enumerate(selected)
                if s_doc.history_summary
                and not s_entry.get("content_compacted")
                and (
                    saved := len(serialize_llm_payload(s_entry))
                    - len(
                        serialize_llm_payload(
                            c_entry := serialize_context_document(s_doc, history_role=s_role, compact=True)
                        )
                    )
                )
                > 0
            ),
            key=lambda item: item[0],
            reverse=True,
        )
        for _, idx, c_entry in compactable:
            selected[idx] = (selected[idx][0], selected[idx][1], c_entry)
            if len(serialize_llm_payload([*(e for _, _, e in selected), entry])) <= max_characters:
                selected.append((doc, role, entry))
                break
        else:
            overflows.append(HistoricalContextOverflow(doc.id, role, "character_limit", _fingerprint(role, doc)))
    references: dict[str, SourceDocument] = {}
    for doc, _, _ in selected:
        references.setdefault(doc.id, doc)
    return BoundedContextHistory(
        payload=[e for _, _, e in selected],
        documents=tuple(references.values()),
        overflows=tuple(overflows),
    )
