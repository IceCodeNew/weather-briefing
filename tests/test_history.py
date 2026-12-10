from __future__ import annotations

from weather_briefing.history import (
    bounded_context_history,
    context_budget_fingerprints,
    serialize_context_document,
)
from weather_briefing.models import SourceDocument


def _doc(sid: str, val: str, *, summary: str | None = None, history_value: str | None = None) -> SourceDocument:
    return SourceDocument(
        id=sid,
        name=f"Source {sid}",
        url=f"https://example.com/{sid}",
        content=val,
        history_summary=summary,
        history_value=history_value,
    )


def test_bounded_context_history_deduplicates_and_orders_latest_before_baseline() -> None:
    docs = (
        _doc("a", "v1", history_value="steady-1"),
        _doc("a", "v1-later-ts", history_value="steady-1"),
        _doc("a", "v2", history_value="steady-2"),
        _doc("a", "v3", history_value="steady-3"),
        _doc("b", "b1"),
    )
    result = bounded_context_history(docs, max_documents=4, max_characters=10_000)
    assert [(e["source_id"], e["history_role"], e["content"]) for e in result.payload] == [
        ("b", "latest", "b1"),
        ("a", "latest", "v3"),
        ("a", "retention_baseline", "v1"),
        ("a", "recent_change", "v2"),
    ]
    assert result.overflows == ()


def test_bounded_context_history_reports_document_limit_overflow_for_mandatory_roles() -> None:
    docs = (_doc("a", "a1"), _doc("a", "a2"), _doc("b", "b1"))
    result = bounded_context_history(docs, max_documents=2, max_characters=10_000)
    assert [(e["source_id"], e["history_role"]) for e in result.payload] == [("b", "latest"), ("a", "latest")]
    assert len(result.overflows) == 1
    assert result.overflows[0].source_id == "a"
    assert result.overflows[0].role == "retention_baseline"
    assert result.overflows[0].reason == "document_limit"
    fps = context_budget_fingerprints(result.overflows)
    assert set(fps) == {"a"}


def test_bounded_context_history_compacts_prior_entries_before_recording_character_overflow() -> None:
    big = "X" * 300
    d1 = _doc("a", big, summary="short-a")
    d2 = _doc("b", "Y" * 160, summary="short-b")
    d3 = _doc("c", "Z" * 400)
    # Budget allows d1 compacted + d2, but not d3
    result = bounded_context_history((d1, d2, d3), max_documents=5, max_characters=480)
    by_id = {e["source_id"]: e for e in result.payload}
    assert "a" in by_id
    assert "b" in by_id
    assert by_id["b"].get("content_compacted") is True or by_id["a"].get("content_compacted") is True
    assert any(o.source_id == "c" and o.reason == "character_limit" for o in result.overflows)

    compact_entry = serialize_context_document(d1, history_role="latest", compact=True)
    assert compact_entry["content"] == "short-a"
    assert compact_entry["content_compacted"] is True
    assert compact_entry["original_content_characters"] == 300
