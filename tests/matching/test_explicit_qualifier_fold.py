"""Regression tests for the decorative ``[Explicit]`` candidate-side fold.

A decorative ``[Explicit]`` suffix on a catalog title is non-discriminative:
a bare title such as ``Legacy`` must be able to reach a tagged copy
(``Legacy [Explicit]``) at full exact-match strength, and when a bare title
matches BOTH a clean twin and a tagged copy the pipeline must surface ``ambiguous``
(prompt to pick) rather than silently auto-selecting the clean twin.  The fold
is applied to the candidate side only, so a query that explicitly includes the
word (``Legacy explicit``) still resolves uniquely to the tagged copy.
"""

from __future__ import annotations

from custom_components.jellyfin_assist.matching.context import MediaCandidate
from custom_components.jellyfin_assist.matching.decision import threshold_for_method
from custom_components.jellyfin_assist.matching.deterministic import (
    DeterministicMatchMethod,
    score_for_method,
)
from custom_components.jellyfin_assist.matching.normalization import (
    build_text_profile,
    fold_decorative_qualifier,
)
from custom_components.jellyfin_assist.matching.deterministic import (
    classify_deterministic_match,
)
from custom_components.jellyfin_assist.matching.pipeline import (
    SearchDecisionReason,
    decide_search_ranking,
    rank_search_candidates,
)

_CUTLESS_KUTLESS = "Legacy"
_EMINEM_TAGGED = "Legacy [Explicit]"


def _decide(query, candidates):
    return decide_search_ranking(rank_search_candidates(query, candidates))


def test_fold_strips_a_trailing_bracketed_explicit() -> None:
    assert fold_decorative_qualifier("Legacy [Explicit]") == "Legacy"


def test_fold_is_case_insensitive() -> None:
    assert fold_decorative_qualifier("Legacy [EXPLICIT]") == "Legacy"
    assert fold_decorative_qualifier("legacy [explicit]") == "legacy"


def test_fold_returns_none_when_only_the_qualifier_remains() -> None:
    assert fold_decorative_qualifier("[Explicit]") is None


def test_fold_returns_none_on_plain_titles() -> None:
    assert fold_decorative_qualifier("Legacy") is None
    assert fold_decorative_qualifier("   ") is None


def test_fold_is_candidate_side_only_not_wired_into_shared_profile() -> None:
    # D1: the fold is applied to the candidate side only, in
    # classify_deterministic_match.  It is NOT a general variant in the shared
    # build_text_profile (which serves both query and candidate), so the
    # candidate profile alone does not gain a folded variant.  This is what
    # keeps ``Legacy explicit`` (query) from being folded and losing the
    # ability to uniquely select the tagged copy.
    profile = build_text_profile(_EMINEM_TAGGED)
    folded = profile.get("legacy")
    assert folded is None


def test_fold_does_not_touch_other_qualifiers() -> None:
    assert fold_decorative_qualifier("Legacy (Live)") is None
    assert fold_decorative_qualifier("Legacy [Remix]") is None
    assert fold_decorative_qualifier("[Explicit] Legacy") is None


def test_candidate_fold_reaches_full_exact_strength() -> None:
    match = classify_deterministic_match("Legacy", _EMINEM_TAGGED)
    assert match is not None
    assert match.method is DeterministicMatchMethod.DECORATIVE_QUALIFIER_FOLD
    assert match.score == 100
    assert match.candidate_title == _EMINEM_TAGGED


def test_fold_scores_equal_to_exact_original() -> None:
    # D2: a decorative tag is non-discriminative, so a folded candidate must
    # reach full exact strength. Equal score is what makes a bare title tie
    # with its clean twin and resolve to ``ambiguous``.
    exact = score_for_method(DeterministicMatchMethod.EXACT_ORIGINAL)
    fold = score_for_method(DeterministicMatchMethod.DECORATIVE_QUALIFIER_FOLD)
    assert fold == exact == 100


def test_bare_title_with_clean_and_tagged_twin_is_ambiguous() -> None:
    decision = _decide(
        _CUTLESS_KUTLESS,
        [
            MediaCandidate(key="kutless", title=_CUTLESS_KUTLESS),
            MediaCandidate(key="eminem", title=_EMINEM_TAGGED),
        ],
    )

    assert decision.status.value == "ambiguous"
    assert decision.reason is SearchDecisionReason.TOP_SCORE_TIED
    assert decision.selected is None
    assert decision.selection_required is True
    assert {item.candidate.key for item in decision.alternatives} == {
        "kutless",
        "eminem",
    }


def test_bare_title_with_only_a_tagged_copy_is_matched() -> None:
    decision = _decide(_CUTLESS_KUTLESS, [MediaCandidate(key="eminem", title=_EMINEM_TAGGED)])
    assert decision.status.value == "matched"
    assert decision.selected is not None
    assert decision.selected.candidate.key == "eminem"
    assert decision.selected.title_match.method is DeterministicMatchMethod.DECORATIVE_QUALIFIER_FOLD


def test_query_side_is_not_folded_keeps_tagged_copy_unique() -> None:
    decision = _decide(
        "Legacy explicit",
        [
            MediaCandidate(key="kutless", title=_CUTLESS_KUTLESS),
            MediaCandidate(key="eminem", title=_EMINEM_TAGGED),
        ],
    )

    assert decision.status.value == "matched"
    assert decision.selected is not None
    assert decision.selected.candidate.key == "eminem"
    # The explicit word still selects the tagged copy; the bare twin is not
    # silently chosen.
    assert decision.selected.title_match.method is DeterministicMatchMethod.PUNCTUATION_SPACING


def test_fold_threshold_matches_exact_original() -> None:
    threshold = threshold_for_method(DeterministicMatchMethod.DECORATIVE_QUALIFIER_FOLD)
    assert threshold.minimum_total_score == 100
    assert threshold.minimum_margin == 3
    assert threshold.allow_single_candidate is True
