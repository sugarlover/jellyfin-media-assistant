"""Shortlist-nomination regression tests for the decorative ``[Explicit]`` fold.

The decorative ``[Explicit]`` fold in the ranking layer is already correct; the
bug lives one layer up.  When a bare title such as ``Legacy`` is searched and
the catalog contains BOTH a clean twin (``Legacy`` / Kutless) and a tagged copy
(``Legacy [Explicit]`` / Eminem), the tagged copy is dropped at the
shortlist-NOMINATION layer before the (correct) decorative-qualifier fold in the
ranking layer ever sees it, so the bare title auto-selects the clean twin
instead of surfacing ``ambiguous`` (prompt to pick).

These tests drive the full ``CatalogIndex.build`` + ``search`` shortlist path
(the live shortlist layer), not the ranking layer, so they pin the nomination
fix.  They complement -- and must not replace -- the ranking-level
``tests/matching/test_explicit_qualifier_fold.py`` suite.
"""

from __future__ import annotations

from custom_components.jellyfin_assist.matching.context import MediaSearchContext
from custom_components.jellyfin_assist.matching.decision import MatchDecisionStatus
from custom_components.jellyfin_assist.search.catalog_index import (
    CatalogIndex,
    CatalogShortlistMethod,
)

_KUTLESS_CLEAN = "Legacy"
_EMINEM_TAGGED = "Legacy [Explicit]"


def _item(item_id: str, name: str, media_type: str, artist: str) -> dict[str, object]:
    return {
        "Id": item_id,
        "Name": name,
        "Type": media_type,
        "Artists": [artist],
    }


def _audio_index(*items: dict[str, object]) -> "CatalogIndex":
    return CatalogIndex.build(list(items))


def test_bare_title_with_clean_and_tagged_twin_is_ambiguous_at_shortlist() -> None:
    index = _audio_index(
        _item("kutless", _KUTLESS_CLEAN, "Audio", "Kutless"),
        _item("eminem", _EMINEM_TAGGED, "Audio", "Eminem"),
    )

    outcome = index.search("Legacy", context=MediaSearchContext(media_type="Audio"))

    shortlist_ids = [entry.record.item_id for entry in outcome.shortlist]
    assert "kutless" in shortlist_ids
    assert "eminem" in shortlist_ids
    assert outcome.decision.status is MatchDecisionStatus.AMBIGUOUS
    assert outcome.decision.selection_required is True
    assert outcome.selected_record is None


def test_tagged_copy_survives_shortlist_nomination() -> None:
    # The tagged copy must be nominated with deterministic-variant evidence
    # (the fold-eligible branch), not merely dragged in by a weaker tier.
    index = _audio_index(
        _item("kutless", _KUTLESS_CLEAN, "Audio", "Kutless"),
        _item("eminem", _EMINEM_TAGGED, "Audio", "Eminem"),
    )

    outcome = index.search("Legacy", context=MediaSearchContext(media_type="Audio"))

    eminem_entries = [
        entry for entry in outcome.shortlist if entry.record.item_id == "eminem"
    ]
    assert eminem_entries, "tagged copy was dropped at the shortlist layer"
    assert CatalogShortlistMethod.DETERMINISTIC_VARIANT in eminem_entries[0].methods


def test_bare_title_with_only_a_tagged_copy_is_matched() -> None:
    index = _audio_index(_item("eminem", _EMINEM_TAGGED, "Audio", "Eminem"))

    outcome = index.search("Legacy", context=MediaSearchContext(media_type="Audio"))

    assert outcome.decision.status is MatchDecisionStatus.MATCHED
    assert outcome.selected_record is not None
    assert outcome.selected_record.item_id == "eminem"


def test_query_side_not_folded_keeps_tagged_copy_unique() -> None:
    # D-query-side-invariant: the query is never folded, so "Legacy explicit"
    # resolves uniquely to the tagged copy even with a clean twin present.
    index = _audio_index(
        _item("kutless", _KUTLESS_CLEAN, "Audio", "Kutless"),
        _item("eminem", _EMINEM_TAGGED, "Audio", "Eminem"),
    )

    outcome = index.search(
        "Legacy explicit", context=MediaSearchContext(media_type="Audio")
    )

    assert outcome.decision.status is MatchDecisionStatus.MATCHED
    assert outcome.selected_record is not None
    assert outcome.selected_record.item_id == "eminem"
