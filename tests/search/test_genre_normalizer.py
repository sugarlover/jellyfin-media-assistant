"""Tests for the isolated whole-name genre key normalizer (amendment A2).

The normalizer canonicalizes a WHOLE genre name into a single key. It does
not split multiword names into per-token keys: "Hip-Hop", "hip hop", and
"Hip / Hop" all normalize to the SAME single key "hip-hop". There is no
alias map and no genre equivalence: "rap" and "hip-hop" stay distinct.
"""

from __future__ import annotations

import pytest

from custom_components.jellyfin_assist.search.genre_normalizer import (
    normalize_genre_name,
)

# --- multiword names are preserved as ONE key (the core contract) ---


def test_hyphenated_genre_normalizes():
    assert normalize_genre_name("Hip-Hop") == "hip-hop"


def test_spaced_genre_normalizes_to_same_key():
    assert normalize_genre_name("hip hop") == "hip-hop"


def test_slashed_genre_normalizes_to_same_key():
    assert normalize_genre_name("Hip / Hop") == "hip-hop"


# --- case-insensitivity and whitespace stripping ---


def test_uppercase_genre_normalizes():
    assert normalize_genre_name("JAZZ") == "jazz"


def test_leading_and_trailing_whitespace_stripped():
    assert normalize_genre_name("  jazz  ") == "jazz"


def test_mixed_case_normalizes():
    assert normalize_genre_name("Hip-Hop") == "hip-hop"
    assert normalize_genre_name("HIp hoP") == "hip-hop"


# --- internal separator runs collapse to a single "-" ---


def test_internal_whitespace_runs_collapse():
    assert normalize_genre_name("hip   hop") == "hip-hop"


def test_mixed_separator_runs_collapse():
    assert normalize_genre_name("hip - / hop") == "hip-hop"


# --- distinct genres stay distinct: no aliasing, no equivalence ---


def test_rap_stays_distinct_from_hip_hop():
    assert normalize_genre_name("rap") == "rap"
    assert normalize_genre_name("hip-hop") == "hip-hop"
    assert normalize_genre_name("rap") != normalize_genre_name("hip-hop")


# --- defensive behavior ---


def test_empty_string_normalizes_to_empty():
    assert normalize_genre_name("") == ""


def test_whitespace_only_normalizes_to_empty():
    assert normalize_genre_name("   ") == ""


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Hip-Hop", "hip-hop"),
        ("hip hop", "hip-hop"),
        ("Hip / Hop", "hip-hop"),
        ("hip-hop", "hip-hop"),
        ("HIP HOP", "hip-hop"),
    ],
)
def test_all_spoken_variants_share_one_key(raw, expected):
    assert normalize_genre_name(raw) == expected
