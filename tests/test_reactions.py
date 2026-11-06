import pytest

import reactions as rx


@pytest.mark.parametrize("text,expected", [
    ("👍", "👍"), ("👎", "👎"), ("❤️", "❤️"), ("😂", "😂"), ("🔥", "🔥"), ("💪", "💪"),
    ("❤", "❤️"),                      # heart without the emoji variation selector
    ("👍🏽", "👍"), ("👎🏿", "👎"), ("💪🏻", "💪"),   # skin tones
    ("  🔥 ", "🔥"), ("👍\n", "👍"),
    ("👍👍", None),                    # one reaction only
    ("🍕", None), ("🥤", None),        # other emoji (e.g. a food shorthand) stay normal messages
    ("ok", None), ("👍 nice", None), ("", None), (None, None),
])
def test_normalize_reaction(text, expected):
    assert rx.normalize_reaction(text) == expected


def test_six_reactions_include_the_required_three():
    assert len(rx.REACTIONS) == 6 and len(set(rx.REACTIONS)) == 6
    assert {"👍", "👎", "❤️"} <= set(rx.REACTIONS)


def test_every_listed_reaction_round_trips():
    for r in rx.REACTIONS:
        assert rx.normalize_reaction(r) == r and rx.valid_reaction(r)


def test_valid_reaction():
    assert rx.valid_reaction("") and rx.valid_reaction("👍")
    assert not rx.valid_reaction("🍕") and not rx.valid_reaction("👍🏽") and not rx.valid_reaction("ok")


def test_timestamp_pattern():
    assert rx.TS_RE.match("2026-11-06 12:34:56")
    assert not rx.TS_RE.match("2026-11-06") and not rx.TS_RE.match("x; drop table")
