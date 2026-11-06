"""RatioTen – chat reactions.

A reaction is a one-emoji response to a coach message that needs no text reply.
Six are supported (thumbs up/down and heart are required; laugh, fire and
strong fit a fitness coach).  A lone emoji typed from the phone's own emoji
keyboard counts as a reaction too, so the system keyboard "just works".
"""
from __future__ import annotations

import re
from typing import Optional

REACTIONS = ["👍", "👎", "❤️", "😂", "🔥", "💪"]

# Matching ignores presentation: emoji variation selector (FE0F), zero-width
# joiner, skin-tone modifiers (1F3FB-1F3FF) and whitespace.
_IGNORED = re.compile("[️‍\U0001F3FB-\U0001F3FF\\s]")
_BASE = {_IGNORED.sub("", r): r for r in REACTIONS}     # "❤" -> "❤️", "👍" -> "👍"

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


def normalize_reaction(text: str) -> Optional[str]:
    """The canonical reaction emoji if `text` is exactly one reaction, else None.

    "👍🏽" -> "👍", " ❤ " -> "❤️", "👍👍" -> None, "🍕" -> None, "ok" -> None.
    """
    return _BASE.get(_IGNORED.sub("", str(text or "")))


def valid_reaction(emoji: str) -> bool:
    """True for a supported reaction, or "" (which removes the reaction)."""
    return emoji == "" or normalize_reaction(emoji) == emoji
