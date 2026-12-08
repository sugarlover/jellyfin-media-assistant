"""Read-only in-memory Jellyfin catalog index and local search.

Jellyfin's ``SearchTerm`` behavior is intentionally treated as an optional fast
path, not the authority for robust title matching.  This module builds a small
metadata-only index from raw or JellyHA-transformed item dictionaries and feeds
bounded local candidates into the existing tiered ranking and confidence
engine.

The index never downloads media or images and never mutates Jellyfin.  It stores
only the item payload supplied by a future read-only catalog loader plus
precomputed title variants, tokens, character n-grams, and per-token phonetic
signatures used for candidate shortlisting.  Shortlisting cannot create a
match; deterministic, fuzzy, and phonetic ranking still make the final
decision.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
import re
import unicodedata
from typing import Any

from ..matching.context import MediaCandidate, MediaSearchContext
from ..matching.normalization import (
    TextProfile,
    build_text_profile,
    fold_decorative_qualifier,
)
from ..matching.phonetic import (
    build_phonetic_profiles,
    classify_phonetic_match,
    _signature_for_token_value,
)
from ..matching.pipeline import (
    SearchDecision,
    SearchRanking,
    decide_search_ranking,
    rank_search_candidates,
)
from .genre_normalizer import normalize_genre_name
from .items import (
    catalog_item_id,
    catalog_item_to_media_candidate,
    trusted_logical_group_key,
)


_NON_ALPHANUMERIC_RE = re.compile(r"[^a-z0-9]+")
_LEADING_ARTICLES = frozenset({"a", "an", "the"})


class CatalogIndexIssueReason(StrEnum):
    """Why an input item was not added to the immutable index."""

    INVALID_ITEM = "invalid_item"
    MISSING_ID = "missing_id"
    MISSING_TITLE = "missing_title"
    DUPLICATE_ID = "duplicate_id"


class CatalogShortlistMethod(StrEnum):
    """How a record entered one local ranking shortlist."""

    DETERMINISTIC_VARIANT = "deterministic_variant"
    TOKEN_ANCHOR = "token_anchor"
    CHARACTER_NGRAM = "character_ngram"
    SMALL_TYPE_SCAN = "small_type_scan"
    PHONETIC_SCORE = "phonetic_score"


@dataclass(frozen=True, slots=True)
class CatalogIndexIssue:
    """One skipped catalog input and its stable diagnostic reason."""

    input_position: int
    reason: CatalogIndexIssueReason
    item_id: str | None = None


@dataclass(frozen=True, slots=True)
class CatalogIndexRecord:
    """One logical catalog entity and its physical Jellyfin records."""

    position: int
    item_id: str
    item: Mapping[str, Any]
    physical_item_ids: tuple[str, ...]
    physical_items: tuple[Mapping[str, Any], ...]
    provider_ids: tuple[tuple[str, str], ...]
    logical_group_key: str | None
    candidate: MediaCandidate
    profile: TextProfile
    alias_profiles: tuple[TextProfile, ...]
    tokens: frozenset[str]
    ngrams: frozenset[str]
    phonetic_signatures: frozenset[str]

    @property
    def is_logical_group(self) -> bool:
        """Return whether multiple physical Jellyfin records form this entity."""

        return len(self.physical_item_ids) > 1


@dataclass(frozen=True, slots=True)
class CatalogShortlistEntry:
    """One record selected for full ranking plus retrieval-free evidence."""

    record: CatalogIndexRecord
    methods: tuple[CatalogShortlistMethod, ...]
    token_overlap: int
    ngram_overlap: int
    ngram_similarity: float
    phonetic_score: int


@dataclass(frozen=True, slots=True)
class LocalCatalogSearchOutcome:
    """Local shortlist, tiered ranking, and conservative search decision."""

    query: str
    context: MediaSearchContext
    eligible_record_count: int
    shortlist: tuple[CatalogShortlistEntry, ...]
    ranking: SearchRanking
    decision: SearchDecision

    @property
    def selected_record(self) -> CatalogIndexRecord | None:
        """Return the indexed raw item corresponding to an allowed selection."""

        if self.decision.selected is None:
            return None
        selected_key = self.decision.selected.candidate.key
        for entry in self.shortlist:
            if entry.record.item_id == selected_key:
                return entry.record
        return None


@dataclass(slots=True)
class _ShortlistEvidence:
    methods: set[CatalogShortlistMethod]
    token_overlap: int = 0
    ngram_overlap: int = 0
    ngram_similarity: float = 0.0
    phonetic_score: int = 0


def _canonical_text(value: str) -> str:
    """Return lowercase, diacritic-folded, punctuation-spaced text."""

    normalized = unicodedata.normalize("NFKD", value.casefold())
    without_marks = "".join(
        character for character in normalized if not unicodedata.combining(character)
    )
    return " ".join(_NON_ALPHANUMERIC_RE.sub(" ", without_marks).split())


def _tokens(value: str) -> frozenset[str]:
    return frozenset(_canonical_text(value).split())


def _compact(value: str) -> str:
    return "".join(_canonical_text(value).split())


def _character_ngrams(value: str) -> frozenset[str]:
    """Return conservative bigram/trigram keys for typo shortlisting.

    N-grams only nominate candidates; they never affect the final lexical score
    or confidence threshold.  Including bigrams protects adjacent
    transpositions in short titles, while trigrams reduce broad collisions in
    longer titles.
    """

    compact = _compact(value)
    if len(compact) < 2:
        return frozenset()

    output = {
        f"2:{compact[index:index + 2]}"
        for index in range(len(compact) - 1)
    }
    if len(compact) >= 5:
        output.update(
            f"3:{compact[index:index + 3]}"
            for index in range(len(compact) - 2)
        )
    return frozenset(output)


def _normalize_media_type(value: str | None) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return _NON_ALPHANUMERIC_RE.sub("", value.casefold()) or None


def _query_anchor_tokens(query: str) -> frozenset[str]:
    return frozenset(
        token
        for token in _tokens(query)
        if len(token) >= 3 and token not in _LEADING_ARTICLES
    )


def _query_phonetic_signature_sets(query: str) -> tuple[frozenset[str], ...]:
    """Return the query's conservative phonetic signature variants.

    For each profile the raw token-signature set plus every one-token
    contractive-merge variant (D3's bounded re-verify prefilter).  The
    contractive merge recomputes the merged token's signature with the
    verbatim ``_signature_for_token_value`` so "you re" maps to the identical
    signature of "your".
    """

    sets: list[frozenset[str]] = []
    for profile in build_phonetic_profiles(query):
        sets.append(frozenset(profile.signature))
        for index in range(len(profile.tokens) - 1):
            merged = (
                profile.tokens[index].value + profile.tokens[index + 1].value
            )
            variant = list(profile.signature)
            variant[index] = _signature_for_token_value(merged)
            del variant[index + 1]
            sets.append(frozenset(variant))
    return tuple(sets)


class CatalogIndex:
    """Immutable metadata index built from one Jellyfin catalog snapshot."""

    __slots__ = (
        "records",
        "issues",
        "raw_item_count",
        "_records_by_id",
        "_variant_index",
        "_token_index",
        "_ngram_index",
        "_media_type_index",
        "genre_index",
    )

    def __init__(
        self,
        *,
        records: tuple[CatalogIndexRecord, ...],
        issues: tuple[CatalogIndexIssue, ...],
        raw_item_count: int,
    ) -> None:
        self.records = records
        self.issues = issues
        self.raw_item_count = raw_item_count
        self._records_by_id = {
            physical_id: record
            for record in records
            for physical_id in record.physical_item_ids
        }

        variant_index: dict[str, list[str]] = defaultdict(list)
        token_index: dict[str, list[str]] = defaultdict(list)
        ngram_index: dict[str, list[str]] = defaultdict(list)
        media_type_index: dict[str, list[str]] = defaultdict(list)
        genre_index: dict[str, set[str]] = defaultdict(set)

        for record in records:
            for profile in (record.profile, *record.alias_profiles):
                for value in profile.values:
                    variant_index[value].append(record.item_id)
            for token in record.tokens:
                token_index[token].append(record.item_id)
            for ngram in record.ngrams:
                ngram_index[ngram].append(record.item_id)
            media_type = _normalize_media_type(record.candidate.media_type)
            if media_type is not None:
                media_type_index[media_type].append(record.item_id)
            # Amendment A3: genre_index is restricted to Audio media_type
            # items only. Each raw genre name is canonicalized as a whole
            # name by the isolated normalizer (no token splitting); empty
            # or non-string genre entries are skipped.
            if media_type == "audio":
                raw_genres = record.item.get("Genres")
                if isinstance(raw_genres, (list, tuple)):
                    for genre in raw_genres:
                        if not isinstance(genre, str):
                            continue
                        normalized = normalize_genre_name(genre)
                        if normalized:
                            genre_index[normalized].add(record.item_id)

        self._variant_index = {
            key: tuple(values) for key, values in variant_index.items()
        }
        self._token_index = {key: tuple(values) for key, values in token_index.items()}
        self._ngram_index = {key: tuple(values) for key, values in ngram_index.items()}
        self._media_type_index = {
            key: tuple(values) for key, values in media_type_index.items()
        }
        self.genre_index = {
            key: set(values) for key, values in genre_index.items()
        }

    @property
    def logical_group_count(self) -> int:
        """Return the number of indexed entities containing multiple IDs."""

        return sum(record.is_logical_group for record in self.records)

    @property
    def grouped_physical_item_count(self) -> int:
        """Return physical records absorbed into trusted logical groups."""

        return sum(
            len(record.physical_item_ids) - 1
            for record in self.records
            if record.is_logical_group
        )

    @classmethod
    def build(cls, items: Iterable[Mapping[str, Any]]) -> "CatalogIndex":
        """Build a physical-ID-deduplicated, conservatively grouped index.

        The first logical grouping rule is intentionally narrow: multiple
        ``MusicArtist`` records sharing the same trusted MusicBrainz artist ID
        become one logical record.  All physical IDs and payloads remain
        available for future artist expansion and diagnostics.
        """

        records: list[CatalogIndexRecord] = []
        issues: list[CatalogIndexIssue] = []
        seen_ids: set[str] = set()
        logical_group_positions: dict[str, int] = {}
        raw_item_count = 0

        for input_position, item in enumerate(items):
            raw_item_count += 1
            if not isinstance(item, Mapping):
                issues.append(
                    CatalogIndexIssue(
                        input_position=input_position,
                        reason=CatalogIndexIssueReason.INVALID_ITEM,
                    )
                )
                continue

            copied = dict(item)
            item_id = catalog_item_id(copied)
            if item_id is None:
                issues.append(
                    CatalogIndexIssue(
                        input_position=input_position,
                        reason=CatalogIndexIssueReason.MISSING_ID,
                    )
                )
                continue
            if item_id in seen_ids:
                issues.append(
                    CatalogIndexIssue(
                        input_position=input_position,
                        reason=CatalogIndexIssueReason.DUPLICATE_ID,
                        item_id=item_id,
                    )
                )
                continue

            candidate = catalog_item_to_media_candidate(copied, item_id=item_id)
            if candidate is None:
                issues.append(
                    CatalogIndexIssue(
                        input_position=input_position,
                        reason=CatalogIndexIssueReason.MISSING_TITLE,
                        item_id=item_id,
                    )
                )
                continue

            seen_ids.add(item_id)
            logical_group_key = trusted_logical_group_key(
                copied, candidate.media_type
            )
            existing_position = (
                logical_group_positions.get(logical_group_key)
                if logical_group_key is not None
                else None
            )
            if existing_position is not None:
                existing = records[existing_position]
                merged_provider_ids = tuple(
                    sorted(set(existing.provider_ids) | set(candidate.provider_ids))
                )
                merged_physical_ids = existing.physical_item_ids + (item_id,)
                merged_candidate = replace(
                    existing.candidate,
                    provider_ids=merged_provider_ids,
                    physical_keys=merged_physical_ids,
                )
                records[existing_position] = replace(
                    existing,
                    physical_item_ids=merged_physical_ids,
                    physical_items=existing.physical_items + (copied,),
                    provider_ids=merged_provider_ids,
                    candidate=merged_candidate,
                )
                continue

            alias_profiles = tuple(
                build_text_profile(alias) for alias in candidate.title_aliases
            )
            record = CatalogIndexRecord(
                position=len(records),
                item_id=item_id,
                item=copied,
                physical_item_ids=(item_id,),
                physical_items=(copied,),
                provider_ids=candidate.provider_ids,
                logical_group_key=logical_group_key,
                candidate=candidate,
                profile=build_text_profile(candidate.title),
                alias_profiles=alias_profiles,
                tokens=frozenset().union(
                    _tokens(candidate.title),
                    *(_tokens(alias) for alias in candidate.title_aliases),
                ),
                ngrams=frozenset().union(
                    _character_ngrams(candidate.title),
                    *(
                        _character_ngrams(alias)
                        for alias in candidate.title_aliases
                    ),
                ),
                phonetic_signatures=frozenset().union(
                    *(
                        profile.signature
                        for source in (candidate.title, *candidate.title_aliases)
                        for profile in build_phonetic_profiles(source)
                    ),
                ),
            )
            records.append(record)
            if logical_group_key is not None:
                logical_group_positions[logical_group_key] = record.position

        return cls(
            records=tuple(records),
            issues=tuple(issues),
            raw_item_count=raw_item_count,
        )

    def get(self, item_id: str) -> CatalogIndexRecord | None:
        """Return one indexed record by Jellyfin ID."""

        return self._records_by_id.get(item_id)

    def ids_for_genre(self, genre_norm: str) -> frozenset[str]:
        """Return the Audio-only item IDs registered under ``genre_norm``.

        The value is the normalized whole-name genre key produced by the
        isolated normalizer (amendment A2).  The map is populated only from
        Audio media_type records (amendment A3), so non-Audio items never
        appear here.  An unknown key yields an empty frozenset.  Only IDs
        are returned; the full item dicts for those IDs are reachable via
        :meth:`get` and flow unchanged into downstream playback plans.
        """

        return frozenset(self.genre_index.get(genre_norm, ()))

    def _eligible_ids(self, context: MediaSearchContext) -> tuple[str, ...]:
        media_type = _normalize_media_type(context.media_type)
        if media_type is None:
            return tuple(record.item_id for record in self.records)
        return self._media_type_index.get(media_type, ())

    def search(
        self,
        query: str,
        *,
        context: MediaSearchContext | None = None,
        max_shortlist: int = 200,
        small_type_scan_limit: int = 250,
    ) -> LocalCatalogSearchOutcome:
        """Shortlist local records, then run the existing safe ranking pipeline.

        Exact deterministic variant hits are exhaustive for that tier and are
        preferred.  Otherwise exact anchor tokens, character n-grams, and a
        conservative phonetic prefilter (precomputed per-record signatures
        plus bounded re-verification) nominate a bounded fuzzy/phonetic pool.
        Phonetic nomination is additive only: the production shortlist cap is
        never displaced by a weaker-evidence record.  Very small eligible
        catalogs may be scanned in full when no index signal exists.
        """

        if not isinstance(query, str):
            raise TypeError("query must be a string")
        query = " ".join(query.split())
        if not query:
            raise ValueError("query must not be empty")
        if max_shortlist <= 0:
            raise ValueError("max_shortlist must be positive")
        if small_type_scan_limit < 0:
            raise ValueError("small_type_scan_limit must not be negative")

        active_context = context or MediaSearchContext()
        eligible_ids = self._eligible_ids(active_context)
        eligible = set(eligible_ids)
        evidence: dict[str, _ShortlistEvidence] = {}

        query_profile = build_text_profile(query)
        deterministic_ids: set[str] = set()
        for value in query_profile.values:
            deterministic_ids.update(self._variant_index.get(value, ()))
        # Fold-aware nomination: a decorative ``[Explicit]`` candidate whose
        # title (or alias) folds to a core that matches a query profile value
        # is deterministic-eligible even when a clean twin already occupies
        # the exact variant slot.  Only the candidate side is folded, never
        # the query (D-query-side-invariant), so ``Legacy explicit`` still
        # uniquely selects the tagged copy.  ``fold_decorative_qualifier`` is
        # a cheap regex and ``build_text_profile`` runs only when a title
        # actually folds (D-perf).
        for record in self.records:
            for source in (record.candidate.title, *record.candidate.title_aliases):
                folded = fold_decorative_qualifier(source)
                if folded is None:
                    continue
                if build_text_profile(folded).values & query_profile.values:
                    deterministic_ids.add(record.item_id)
        deterministic_ids.intersection_update(eligible)

        if deterministic_ids:
            for item_id in deterministic_ids:
                evidence[item_id] = _ShortlistEvidence(
                    methods={CatalogShortlistMethod.DETERMINISTIC_VARIANT}
                )
        else:
            anchor_tokens = _query_anchor_tokens(query)
            anchor_counts: dict[str, int] = defaultdict(int)
            for token in anchor_tokens:
                for item_id in self._token_index.get(token, ()):
                    if item_id in eligible:
                        anchor_counts[item_id] += 1

            for item_id, overlap in anchor_counts.items():
                evidence[item_id] = _ShortlistEvidence(
                    methods={CatalogShortlistMethod.TOKEN_ANCHOR},
                    token_overlap=overlap,
                )

            query_ngrams = _character_ngrams(query)
            ngram_counts: dict[str, int] = defaultdict(int)
            for ngram in query_ngrams:
                for item_id in self._ngram_index.get(ngram, ()):
                    if item_id in eligible:
                        ngram_counts[item_id] += 1

            minimum_overlap = 1 if len(_compact(query)) <= 7 else 2
            for item_id, overlap in ngram_counts.items():
                if overlap < minimum_overlap:
                    continue
                record = self._records_by_id[item_id]
                union_size = len(query_ngrams | record.ngrams)
                similarity = overlap / union_size if union_size else 0.0
                if similarity < 0.12:
                    continue
                item_evidence = evidence.setdefault(
                    item_id,
                    _ShortlistEvidence(methods=set()),
                )
                item_evidence.methods.add(CatalogShortlistMethod.CHARACTER_NGRAM)
                item_evidence.ngram_overlap = overlap
                item_evidence.ngram_similarity = similarity

            if not evidence and len(eligible_ids) <= small_type_scan_limit:
                for item_id in eligible_ids:
                    evidence[item_id] = _ShortlistEvidence(
                        methods={CatalogShortlistMethod.SMALL_TYPE_SCAN}
                    )

        # D3/D4 (amended 2026-11-25) / D6 (amended): tier-aware phonetic
        # nomination and overflow precedence.  Precomputed per-record
        # signature frozensets make the search-time prefilter a cheap subset
        # test; only records that intersect a query signature variant are
        # re-verified with the verbatim ``classify_phonetic_match``.
        # Nomination only — the tiered ranking and decision steps that follow
        # remain the sole authority (D2).
        #
        # A record's tier is its STRONGEST present method (D5 union
        # semantics), with one amendment (amended D4 tier-2): a phonetic
        # COMMON_HOMOPHONE (74) whole-title match whose query shares NO
        # anchor token with the title (``token_overlap == 0``) ranks ABOVE
        # token-anchor and character-ngram.  Rationale: a complete
        # whole-title homophone with no shared token is the strongest
        # available evidence for that query; without this tier the correct
        # item is truncated out of the cap.  A 70 TOKEN_SIGNATURE
        # sound-alike NEVER rises (additive only, tier-5).
        #
        # Interpretation note (flagged for review): amended D4's "no lexical
        # overlap" is applied to the TOKEN-anchor signal specifically —
        # character-ngram overlap does NOT disqualify tier-2.  On the pinned
        # real catalog "Your Idol" for "You're idle"/"you re idle" carries
        # token_overlap=0 AND ngram_overlap=6; the tier-2 pool is therefore
        # "1 per D7 query" only under the token-anchor reading, which is the
        # reading under which D7 is satisfiable (a literal "no ngram" reading
        # would leave "Your Idol" at the ngram tier, out of the cap, and D7
        # would fail).
        query_signature_sets = _query_phonetic_signature_sets(query)
        for item_id in eligible:
            record = self._records_by_id[item_id]
            if not any(
                variant <= record.phonetic_signatures
                for variant in query_signature_sets
            ):
                continue
            match = classify_phonetic_match(query, record.candidate.title)
            if match is None:
                continue
            item_evidence = evidence.setdefault(
                item_id, _ShortlistEvidence(methods=set())
            )
            item_evidence.methods.add(CatalogShortlistMethod.PHONETIC_SCORE)
            if match.phonetic_score > item_evidence.phonetic_score:
                item_evidence.phonetic_score = match.phonetic_score

        # Amended D6: the tier-2 pool (zero-token-overlap 74 whole-title
        # homophone) contributes at most ``TIER2_MAX`` candidates.  Small,
        # general, not title-specific; the real catalog has 1 per D7 query,
        # so this is bounded headroom, not a workaround.
        tier2_max = 8

        def method_tier(item_id: str) -> int:
            item_evidence = evidence[item_id]
            methods = item_evidence.methods
            if CatalogShortlistMethod.DETERMINISTIC_VARIANT in methods:
                return 1
            if (
                CatalogShortlistMethod.PHONETIC_SCORE in methods
                and item_evidence.phonetic_score == 74
                and item_evidence.token_overlap == 0
            ):
                return 2
            if CatalogShortlistMethod.TOKEN_ANCHOR in methods:
                return 3
            if CatalogShortlistMethod.CHARACTER_NGRAM in methods:
                return 4
            return 5

        def sort_key(item_id: str) -> tuple[object, ...]:
            # Amended D4/D6 overflow precedence, tier-aware:
            #   tier-2 (zero-token-overlap 74 homophone):  (74 before 70, then
            #       token overlap, ngram similarity, ngram overlap, position) —
            #       this pool has no token overlap, so its first key is the
            #       phonetic score (74 before 70), per amended D6.
            #   tiers 3-5 (token-anchor / ngram / 70 additive):  (token overlap,
            #       ngram similarity, ngram overlap, then phonetic score, then
            #       position) — lexical evidence dominates the phonetic-only
            #       signal within a tier (D5), a 70 sound-alike never rises.
            # Fully deterministic; no randomness.
            item_evidence = evidence[item_id]
            record = self._records_by_id[item_id]
            if method_tier(item_id) == 2:
                return (
                    2,
                    -item_evidence.phonetic_score,
                    -item_evidence.token_overlap,
                    -item_evidence.ngram_similarity,
                    -item_evidence.ngram_overlap,
                    record.position,
                )
            return (
                method_tier(item_id),
                -item_evidence.token_overlap,
                -item_evidence.ngram_similarity,
                -item_evidence.ngram_overlap,
                -item_evidence.phonetic_score,
                record.position,
            )

        # Amended D4/D6: tier-1 (deterministic) leads and is never displaced;
        # the tier-2 pool (zero-token-overlap 74 homophone) is bounded to
        # ``tier2_max``; tiers 3-5 (token-anchor / ngram / 70 additive) follow
        # in D6 order.  The production cap then truncates the tail, so the cap
        # is never widened and deterministic/token-anchor/ngram pools are only
        # ever displaced by at most ``tier2_max`` zero-token-overlap 74
        # homophones.
        tier_buckets: dict[int, list[str]] = {1: [], 2: [], 3: [], 4: [], 5: []}
        for item_id in evidence:
            tier_buckets[method_tier(item_id)].append(item_id)

        ordered_ids: list[str] = sorted(
            tier_buckets[1], key=sort_key
        )  # tier-1 (deterministic) always leads
        ordered_ids += sorted(tier_buckets[2], key=sort_key)[:tier2_max]
        for tier in (3, 4, 5):
            ordered_ids += sorted(tier_buckets[tier], key=sort_key)
        ordered_ids = ordered_ids[:max_shortlist]
        shortlist = tuple(
            CatalogShortlistEntry(
                record=self._records_by_id[item_id],
                methods=tuple(sorted(evidence[item_id].methods, key=str)),
                token_overlap=evidence[item_id].token_overlap,
                ngram_overlap=evidence[item_id].ngram_overlap,
                ngram_similarity=evidence[item_id].ngram_similarity,
                phonetic_score=evidence[item_id].phonetic_score,
            )
            for item_id in ordered_ids
        )

        ranking = rank_search_candidates(
            query,
            (entry.record.candidate for entry in shortlist),
            active_context,
        )
        decision = decide_search_ranking(ranking)
        return LocalCatalogSearchOutcome(
            query=query,
            context=active_context,
            eligible_record_count=len(eligible_ids),
            shortlist=shortlist,
            ranking=ranking,
            decision=decision,
        )
