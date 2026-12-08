"""Isolated whole-name genre key normalizer.

Canonicalizes a WHOLE genre name into a single key (amendment A2). It does
NOT split multiword names into per-token keys: "Hip-Hop", "hip hop" and
"Hip / Hop" all normalize to the SAME single key ``"hip-hop"``. There is no
alias map and no genre equivalence ("rap" and "hip-hop" stay distinct);
those are deferred to a future enhancement.

This module is intentionally isolated so the normalization contract can be
improved (e.g. adding aliases) without touching playback architecture.
"""

from __future__ import annotations

import re

# One or more internal separator characters: whitespace, "-" or "/".
_SEPARATOR_RUN = re.compile(r"[\s\-/]+")


def normalize_genre_name(name: str) -> str:
    """Canonicalize a whole genre name into a single key.

    Rule: lowercase + strip, then collapse every internal run of
    whitespace, "-" and "/" down to a single "-" separator. The result is
    the whole normalized name as ONE key. Multiword names are preserved —
    the name is never split into per-token keys.

    Examples:
        >>> normalize_genre_name("Hip-Hop")
        'hip-hop'
        >>> normalize_genre_name("hip hop")
        'hip-hop'
        >>> normalize_genre_name("Hip / Hop")
        'hip-hop'
        >>> normalize_genre_name("JAZZ")
        'jazz'

    Args:
        name: The raw genre name, as spoken or tagged.

    Returns:
        The whole normalized genre name as a single key. An empty or
        whitespace-only input normalizes to "".
    """
    lowered = name.strip().lower()
    if not lowered:
        return ""
    # Collapse internal separator runs to a single "-". strip() has already
    # removed leading/trailing whitespace, so only internal runs remain.
    return _SEPARATOR_RUN.sub("-", lowered)
