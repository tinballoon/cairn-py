# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""``natms.names``: contract v2's canonical form (CONTRACT.md §3), its inverse
and its limits.

``name`` must be injective on canonical text and idempotent: decoding a
name gives back its canonical text, and naming that again changes nothing.
Checked on hand-picked cases, on every text in the conformance fixtures,
and on generated text: white space, quotes, ``/ ; + %``, dot-segments,
non-ASCII, combining characters that NFC composes or reorders, and names at
and one past each length limit.

``NATMS_NAME_EXAMPLES`` sets the examples hypothesis tries per property
(default 300); set it to a few thousand for a deep run.
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from natms.names import (
    FALSE_NAME,
    MAX_NAME_BYTES,
    MAX_SEGMENT_BYTES,
    MAX_URL_BYTES,
    NAME_RULES,
    WHITE_SPACE,
    NameTooLong,
    canonical,
    declaration_name,
    justification_name,
    name,
    node_name,
    nogood_name,
    record_name,
    unname,
    url,
)

HERE = Path(__file__).parent
NAME_SETTINGS = settings(
    max_examples=int(os.environ.get("NATMS_NAME_EXAMPLES", "300")),
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

# what a name may hold: the safe set, and %XX in uppercase hex
NAME_SHAPE = re.compile(r"(?:[A-Za-z0-9\-._~!$&'()*,=:@]|%[0-9A-F]{2})*")


def test_the_rules_are_version_1():
    assert NAME_RULES == 1
    assert (MAX_NAME_BYTES, MAX_SEGMENT_BYTES, MAX_URL_BYTES) == (512, 4096, 8192)


# ------------------------------------------------------------ the canonical form


@pytest.mark.parametrize(
    "text",
    [
        "x(topic:n15)",
        "m(blue_kite@east:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef)",
        "state(window,open)",
        "says(b07,state(door,shut))",
        "kite:fast@north07",
        "a-b.c_d~e!f$g&h'i(j)k*l,m=n:o@p",
        "N15",
    ],
)
def test_text_inside_the_safe_set_is_its_own_name(text):
    assert name(text) == text
    assert unname(text) == text


@pytest.mark.parametrize(
    "text,expected",
    [
        ("a b", "a%20b"),
        ('say "hi"', "say%20%22hi%22"),  # a double quote is encoded ...
        ("it's", "it's"),  # ... a single quote is safe; neither is interpreted
        ("'quoted atom'", "'quoted%20atom'"),
        ("a/b", "a%2Fb"),
        ("a;b", "a%3Bb"),
        ("a+b", "a%2Bb"),
        ("100%", "100%25"),
        ("%2F", "%252F"),  # an escape in the text is text, encoded again
        ("a#b?c", "a%23b%3Fc"),
        ("only_in(blue_box,[lisbon])", "only_in(blue_box,%5Blisbon%5D)"),
        ("tab\there", "tab%09here"),
        ("nul\x00", "nul%00"),
        ("é", "%C3%A9"),
        ("¬raining", "%C2%ACraining"),
        ("⊥", "%E2%8A%A5"),
        ("😀", "%F0%9F%98%80"),
        ("note [colour:blue]", "note%20%5Bcolour:blue%5D"),
        ("", ""),
    ],
)
def test_bytes_outside_the_safe_set_are_percent_encoded_in_uppercase(text, expected):
    assert name(text) == expected
    assert unname(expected) == text


DOT_SEGMENTS = [".", "..", " . ", "\u3000..\t", "\n.\u2000", ".\u0085"]


@pytest.mark.parametrize("text", DOT_SEGMENTS)
def test_a_dot_segment_is_refused_in_every_spelling(text):
    # URL normalisation removes a segment "." or "..", and %2E is a dot too
    # (RFC 3986 \u00a76.2.2.2; WHATWG's parser), so no spelling of one is safe:
    # text whose canonical form is "." or ".." has no name
    assert canonical(text) in (".", "..")
    for fn in (name, node_name, declaration_name, record_name):
        with pytest.raises(ValueError) as caught:
            fn(text)
        assert not isinstance(caught.value, NameTooLong)
    with pytest.raises(ValueError):
        justification_name(text, ["a"])  # as an informant
    with pytest.raises(ValueError):
        justification_name("r", ["a", text])  # as an antecedent
    with pytest.raises(ValueError):
        nogood_name([text])
    with pytest.raises(ValueError):
        nogood_name(["a", text])


@pytest.mark.parametrize(
    "text,expected",
    [
        ("...", "..."),  # not a dot-segment
        (".a", ".a"),
        ("a.", "a."),
        ("a..b", "a..b"),
        ("./", ".%2F"),
        (". .", ".%20."),
    ],
)
def test_a_dot_inside_a_longer_name_is_kept(text, expected):
    assert name(text) == expected
    assert unname(expected) == canonical(text)


@pytest.mark.parametrize("segment", [".", "..", "%2E", "%2e", "%2E%2E", ".%2e", "%2E."])
def test_url_refuses_a_dot_segment_however_it_is_spelled(segment):
    base = "https://records.example/shelf/t/s/r"
    with pytest.raises(ValueError):
        url(base, "nodes", segment)
    with pytest.raises(ValueError):
        url(base, segment, "x")
    assert url(base, "nodes", "...") == base + "/nodes/..."


def test_dot_segments_decode_but_are_never_written():
    # unname reads any spelling, so a route can recognise one and refuse it
    assert unname("%2E") == unname("%2e") == "."
    assert unname("%2E%2E") == ".."


@pytest.mark.parametrize(
    "text,expected",
    [
        ("  a  b \n", "a%20%20b"),  # inside: kept exactly
        ("\t\r\n\x0b\x0cx\x85", "x"),
        ("\u00a0\u1680\u2000\u200a\u2028\u2029\u202f\u205f\u3000x\u3000", "x"),
        ("a\u00a0b", "a%C2%A0b"),
        # not White_Space, so not trimmed (Python's str.strip() would take \x1f)
        ("\u200bx", "%E2%80%8Bx"),
        ("\x1fx\x1c", "%1Fx%1C"),
        ("\ufeffx", "%EF%BB%BFx"),
    ],
)
def test_white_space_is_trimmed_at_the_ends_only(text, expected):
    assert name(text) == expected


def test_white_space_is_unicodes_white_space_property():
    # 25 code points (PropList.txt). Python's str.isspace() also counts the
    # four information separators U+001C..U+001F, which are not White_Space.
    assert len(WHITE_SPACE) == len(set(WHITE_SPACE)) == 25
    spaces = {chr(c) for c in range(0x110000) if chr(c).isspace()}
    assert set(WHITE_SPACE) <= spaces
    assert spaces - set(WHITE_SPACE) == {"\x1c", "\x1d", "\x1e", "\x1f"}


def test_white_space_is_listed_code_point_by_code_point():
    # so that another build matches it without reading PropList.txt; it is
    # not JavaScript's trim(), which also takes U+FEFF and leaves U+0085
    listed = [
        0x0009, 0x000A, 0x000B, 0x000C, 0x000D, 0x0020, 0x0085, 0x00A0, 0x1680,
        0x2000, 0x2001, 0x2002, 0x2003, 0x2004, 0x2005, 0x2006, 0x2007, 0x2008,
        0x2009, 0x200A, 0x2028, 0x2029, 0x202F, 0x205F, 0x3000,
    ]
    assert [ord(c) for c in WHITE_SPACE] == listed
    import natms.core.text as text

    assert text.WHITE_SPACE_CODE_POINTS == tuple(listed)


# ------------------------------------------------------------ the Unicode version
#
# NFC is stable across Unicode versions only for code points assigned in both:
# U+0897 (new in 16.0, a combining mark) sorts before U+0323 under 16.0 and is
# left in place under 15.0, so on Python 3.12 and 3.14 one text had two names.
# A name is computed under Unicode 15.0.0: a code point unassigned there is
# refused, whatever the running Python knows.


def _text_module():
    import natms.core.text as text

    return text


def test_the_unicode_version_is_pinned():
    import natms.names as names

    assert names.UNICODE_VERSION == _text_module().UNICODE_VERSION == "15.0.0"


@pytest.mark.parametrize(
    "text",
    [
        "x̣ࢗ",  # U+0897 is Cn in 15.0
        "x̣ࢗ",
        "͸",  # never assigned
        "a﷐",  # a noncharacter (Cn)
        "\U0010ffff",
        "\U0001fae9",  # an emoji of 16.0
        "\U0002ebf0",  # CJK extension I, 15.1
        "\ud800",  # a lone surrogate is not text at all
    ],
)
def test_a_code_point_unassigned_in_unicode_15_is_refused(text):
    import natms.names as names

    for fn in (canonical, name, node_name, record_name):
        with pytest.raises(names.UnassignedCodePoint) as caught:
            fn(text)
        assert isinstance(caught.value, ValueError)  # 422, like any refused text
        assert caught.value.code == "unassigned_code_point"
    with pytest.raises(names.UnassignedCodePoint):
        justification_name(text, ["a"])


@pytest.mark.parametrize(
    "text",
    [
        "",  # private use is assigned (Co)
        "\U0001f9cc",  # 14.0
        "\U0001fae8",  # 15.0
        "\U00031350",  # CJK extension H, 15.0
        "\U00011f00",  # Kawi, 15.0
        "\x00\x1f\x7f\x85",  # controls are assigned (Cc)
    ],
)
def test_a_code_point_assigned_in_unicode_15_is_named(text):
    assert unname(name(text)) == canonical(text)


def test_the_assigned_table_is_unicode_15s():
    """The table is what UnicodeData.txt 15.0.0 lists, surrogates aside:
    every code point whose General_Category is not Cn or Cs. Under a
    Python whose UCD is 15.0.0 (3.12) it equals the runtime's; under a
    later one it is a subset, since an assigned code point stays assigned."""
    text = _text_module()
    table = {c for c in range(0x110000) if text.is_assigned(c)}
    assert len(table) == 286_719
    runtime = {c for c in range(0x110000)
               if unicodedata.category(chr(c)) not in ("Cn", "Cs")}
    if unicodedata.unidata_version == text.UNICODE_VERSION:
        assert table == runtime
    else:
        assert table < runtime


def test_an_older_unicode_refuses_to_name(monkeypatch):
    # below the pin the runtime's NFC does not know every code point the
    # pin assigns, so a name could differ: nothing is named at all
    text = _text_module()
    monkeypatch.setattr(text, "_RUNTIME_OK", False)
    with pytest.raises(RuntimeError, match="15.0.0"):
        canonical("x")
    with pytest.raises(RuntimeError):
        name("x")


def test_case_is_kept():
    assert name("N15") != name("n15")
    assert name("Window") == "Window"


@pytest.mark.parametrize(
    "a,b",
    [
        ("e\u0301", "é"),  # composed
        ("\u212b", "\u00c5"),  # ANGSTROM SIGN is A WITH RING ABOVE
        ("\u2126", "\u03a9"),  # OHM SIGN is CAPITAL OMEGA
        ("\u1100\u1161", "가"),  # Hangul jamo compose
        ("a\u0323\u0301", "a\u0301\u0323"),  # marks put in canonical order
        ("\u2000x", "\u2002x"),  # both white space, both trimmed
    ],
)
def test_canonically_equivalent_text_has_one_name(a, b):
    assert canonical(a) == canonical(b)
    assert name(a) == name(b)
    assert unname(name(a)) == unicodedata.normalize("NFC", a).strip()


def test_compatibility_forms_are_not_merged():
    # NFC, not NFKC: the ligature and the full-width letter stay themselves
    assert name("\ufb01") != name("fi")
    assert name("\uff21") != name("A")


# ----------------------------------------------------------------- the inverse


def test_unname_reads_either_hex_case():
    assert unname("%c3%a9") == unname("%C3%A9") == "é"


@pytest.mark.parametrize("bad", ["%", "%4", "a%G0", "%zz", "%C3", "%FF", "%E2%8A"])
def test_unname_refuses_what_no_text_encodes_to(bad):
    with pytest.raises(ValueError):
        unname(bad)


@pytest.mark.parametrize("spelled", ["%41", "x%20", "a%2e", "a%2Db", "a b"])
def test_a_name_is_canonical_only_as_name_writes_it(spelled):
    # decodable, but not the spelling name() gives: name(unname(n)) != n
    assert name(unname(spelled)) != spelled


def test_name_refuses_lone_surrogates():
    with pytest.raises(ValueError):
        name("\ud800")


# ------------------------------------------------------------------- the limits


def _too_long(fn, *args):
    with pytest.raises(NameTooLong) as caught:
        fn(*args)
    err = caught.value
    assert isinstance(err, ValueError)  # rejected like any invalid event: 422
    assert err.code == "name_too_long"
    assert err.size == err.limit + 1
    return err


@pytest.mark.parametrize("fn", [node_name, record_name])
def test_a_node_or_record_name_is_at_most_512_bytes(fn):
    assert fn("a" * 512) == "a" * 512
    err = _too_long(fn, "a" * 513)
    assert err.limit == 512


def test_the_limit_counts_encoded_bytes_of_the_canonical_text():
    # "é" is six bytes once encoded (%C3%A9)
    assert len(node_name("a" * 506 + "é")) == 512
    _too_long(node_name, "a" * 507 + "é")
    # NFC first: 85 decomposed é (seven bytes each as e%CC%81) name as composed
    assert len(node_name("e\u0301" * 85 + "aa")) == 512
    _too_long(node_name, "e\u0301" * 85 + "aaa")
    # trimmed white space is not part of the name
    assert node_name(" " + "a" * 512 + "\n") == "a" * 512
    # an encoded space is three bytes
    assert len(node_name("a" * 508 + " a")) == 512
    _too_long(node_name, "a" * 509 + " a")


@pytest.mark.parametrize("fn", [node_name, record_name])
@pytest.mark.parametrize("empty", ["", " ", "\t\n", "\u3000"])
def test_an_empty_name_is_refused(fn, empty):
    with pytest.raises(ValueError) as caught:
        fn(empty)
    assert not isinstance(caught.value, NameTooLong)


def test_bottom_is_named_but_never_declared():
    # ⊥ has a name: a nogood as recorded is a justification of ⊥
    assert name("⊥") == node_name("⊥") == FALSE_NAME == "%E2%8A%A5"
    # a declaration of it is refused, in its canonical form too (the core,
    # which compares datums exactly, refuses only "⊥" itself)
    for spelled in ("⊥", " ⊥", "⊥\n"):
        with pytest.raises(ValueError):
            declaration_name(spelled)
    for empty in ("", " \t"):
        with pytest.raises(ValueError):
            declaration_name(empty)
    assert declaration_name(" x ") == "x"
    _too_long(declaration_name, "a" * 513)


def test_a_justification_segment_is_at_most_4096_bytes():
    eight = ["abcdefgh"[i] * 511 for i in range(8)]
    seg = justification_name("", eight)
    assert len(seg) == 1 + 8 * 511 + 7 == MAX_SEGMENT_BYTES
    err = _too_long(justification_name, "x", eight)
    assert err.limit == MAX_SEGMENT_BYTES
    # each antecedent is a node: its own limit holds inside a segment too
    _too_long(justification_name, "", ["a" * 513])


def test_a_nogood_segment_is_at_most_4096_bytes():
    names = ["a" * 512] + ["bcdefgh"[i] * 511 for i in range(7)]
    assert len(nogood_name(names)) == 512 + 7 * 511 + 7 == MAX_SEGMENT_BYTES
    _too_long(nogood_name, ["a" * 512, "i" * 512] + ["bcdefg"[i] * 511 for i in range(6)])


def test_a_url_is_at_most_8192_bytes():
    base = "https://records.example/shelf/blue/boxes/b07"
    room = MAX_URL_BYTES - len(base) - len("/nodes/")
    assert len(url(base, "nodes", "a" * room)) == MAX_URL_BYTES
    _too_long(url, base, "nodes", "a" * (room + 1))
    assert url(base + "/", "nodes", "x") == base + "/nodes/x"


# ------------------------------------------------- justifications and nogoods


def test_a_justification_is_named_by_its_informant_and_sorted_antecedents():
    assert (
        justification_name("expansion", ["x(topic:n15)", "m(x)"])
        == "expansion;m(x)+x(topic:n15)"
    )
    assert justification_name("complement", ["a", "¬a"]) == "complement;%C2%ACa+a"


def test_antecedents_sort_by_the_bytes_of_their_names_not_of_their_text():
    # by text "a b" < "a!" (space < !), by name "a!" < "a%20b" (! < %)
    assert justification_name("r", ["a b", "a!"]) == "r;a!+a%20b"
    # by text "a" < "é", by name "%C3%A9" < "a"
    assert justification_name("", ["a", "é"]) == ";%C3%A9+a"
    assert nogood_name(["a b", "a!"]) == "a!+a%20b"


def test_antecedents_are_deduplicated_by_name():
    assert justification_name("r", ["x", " x", "x\n"]) == "r;x"
    assert justification_name("r", ["é", "e\u0301"]) == "r;%C3%A9"
    assert nogood_name(["b", "a", "b "]) == "a+b"


def test_the_separators_are_unambiguous():
    assert justification_name("", ["a"]) == ";a"
    assert justification_name("r", []) == "r;"
    assert justification_name("a;b+c", ["x;y", "p+q"]) == "a%3Bb%2Bc;p%2Bq+x%3By"


def test_the_empty_environment_nogood_is_named_by_bottom():
    # "+".join of nothing is "", which as a path segment would be the
    # nogoods collection itself; ⊥ can never be an assumption, so its name
    # is free here and says what the nogood means: ⊥ holds outright
    assert nogood_name([]) == FALSE_NAME


# ------------------------------------------------------------- the fixtures


def _corpus() -> dict[str, list[str]]:
    texts: dict[str, list[str]] = {"datum": [], "informant": [], "record": []}

    def take(events):
        for e in events:
            p = e["payload"]
            if "datum" in p:
                texts["datum"].append(p["datum"])
            if e["kind"] == "assumption_pair":
                neg = p.get("negated_datum")
                texts["datum"].append(neg if neg is not None else f"¬{p['datum']}")
            if "informant" in p:
                texts["informant"].append(p["informant"])

    for path in sorted((HERE / "fixtures").glob("*.json")):
        spec = json.loads(path.read_text())
        texts["record"].append(spec["name"])
        take(spec["events"])
    return texts


CORPUS = _corpus()


@pytest.mark.parametrize("kind", sorted(CORPUS))
def test_name_is_injective_and_idempotent_on_fixture_text(kind):
    texts = CORPUS[kind]
    assert texts
    for t in texts:
        n = name(t)
        assert NAME_SHAPE.fullmatch(n), t
        assert unname(n) == canonical(t)
        assert name(unname(n)) == n
    distinct = set(texts)
    assert len({name(t) for t in distinct}) == len({canonical(t) for t in distinct}) == len(distinct)


# ------------------------------------------------------------ generated text

# characters chosen to hit every rule; mixed with anything hypothesis draws
_INTERESTING = [
    " ", "\t", "\n", "\x0b", "\x1f", "\u00a0", "\u1680", "\u2000", "\u2002", "\u2028", "\u3000",
    "\u200b", "\ufeff", "'", '"', "`", "/", ";", "+", "%", "%2F", ".", "..", "#", "?", "[", "]",
    "@", ":", ",", "=", "&", "$", "!", "*", "(", ")", "~", "_", "-", "\\", "|", "{", "}",
    "⊥", "¬", "é", "e\u0301", "\u0301", "\u0323", "\u212b", "\u00c5", "\u2126", "\u1100", "\u1161",
    "가", "\ufb01", "\uff21", "😀", "\x00", "Q", "q", "1", "a",
]
_pieces = st.one_of(st.sampled_from(_INTERESTING), st.characters(exclude_categories=["Cs"]))
texts = st.one_of(st.lists(_pieces, max_size=16).map("".join), st.text())


def _variant(t: str, how: int) -> str:
    return [
        lambda: t,
        lambda: unicodedata.normalize("NFD", t),
        lambda: " \u3000" + t + "\n",
        lambda: t + "x",
        lambda: t.swapcase(),
        lambda: t.replace(" ", "  "),
        lambda: t + "\u0301",
        lambda: "." + t,
    ][how]()


def _named(t: str) -> str | None:
    """``name(t)``, or None where the text has no name (a code point
    unassigned in Unicode 15.0.0, or a dot-segment)."""
    if not all(_text_module().is_assigned(ord(c)) for c in t):
        with pytest.raises(ValueError):
            name(t)
        return None
    if canonical(t) in (".", ".."):
        with pytest.raises(ValueError):
            name(t)
        return None
    return name(t)


@NAME_SETTINGS
@given(texts)
def test_generated_text_round_trips(t):
    n = _named(t)
    if n is None:
        return
    c = canonical(t)
    assert NAME_SHAPE.fullmatch(n)
    assert unname(n) not in (".", "..")
    assert canonical(c) == c
    assert unname(n) == c
    assert name(unname(n)) == n
    assert name(c) == n
    assert c == "" or (c[0] not in WHITE_SPACE and c[-1] not in WHITE_SPACE)


@NAME_SETTINGS
@given(texts, texts, st.integers(0, 7))
def test_generated_text_is_named_injectively(t, u, how):
    v = _variant(t, how)
    n = _named(t)
    for other in (u, v):
        m = _named(other)
        if n is not None and m is not None:
            assert (n == m) == (canonical(t) == canonical(other))


@NAME_SETTINGS
@given(st.integers(480, 520), st.sampled_from(["", "é", " a", "%", "+", "e\u0301", "😀", "."]))
def test_generated_names_near_the_limit(k, tail):
    t = "a" * k + tail
    size = len(name(t))
    if size <= MAX_NAME_BYTES:
        assert node_name(t) == name(t)
    else:
        with pytest.raises(NameTooLong):
            node_name(t)


@NAME_SETTINGS
@given(texts, st.lists(texts, max_size=6))
def test_a_justification_name_splits_back_into_its_parts(informant, antecedents):
    if _named(informant) is None:
        return
    antecedents = [a for a in antecedents if _named(a) and len(name(a)) <= MAX_NAME_BYTES]
    size = len(name(informant)) + 1 + len("+".join(sorted({name(a) for a in antecedents})))
    if size > MAX_SEGMENT_BYTES:
        with pytest.raises(NameTooLong):
            justification_name(informant, antecedents)
        return
    seg = justification_name(informant, antecedents)
    assert len(seg) == size
    head, _, tail = seg.partition(";")
    assert unname(head) == canonical(informant)
    parts = tail.split("+") if tail else []
    assert parts == sorted(set(parts))
    assert {unname(p) for p in parts} == {canonical(a) for a in antecedents}
    # and the same set of antecedents in another order names the same
    assert justification_name(informant, list(reversed(antecedents))) == seg


# ------------------------------------------------ the key of a content event
#
# Contract v2's store keeps one row per event key. A content event
# names its nodes by their canonical datums: a declaration {datum, source?},
# a pair {datum, negated_datum?, source?}, a justification {consequent,
# antecedents, informant?} and a nogood {antecedents, informant?}, which is
# a justification of ⊥. ``event_key(kind, payload)`` is the key the store
# writes, so it is strict where the record is: text that is not canonical is
# refused, not keyed as its canonical form, or the store would hold a row
# that the record refuses to fold.


def _event_key(kind, payload):
    from natms.names import event_key

    return event_key(kind, payload)


def test_a_content_event_is_keyed_as_its_kind_says():
    assert _event_key("premise", {"datum": "p"}) == "premise:p"
    assert _event_key("assumption", {"datum": "a b", "source": "src:x"}) == "assumption:a%20b#src:x"
    assert _event_key("node", {"datum": "n", "source": None}) == "node:n"
    assert _event_key("assumption_pair", {"datum": "x"}) == "assumption_pair:%C2%ACx+x"
    assert (_event_key("assumption_pair", {"datum": "x", "negated_datum": "y", "source": "s"})
            == "assumption_pair:x+y#s")
    assert (_event_key("justification", {"consequent": "y", "antecedents": ["b", "a", "b"],
                                         "informant": "r"})
            == "nodes/y/justifications/r;a+b")
    # the informant defaults to "", as in contract v1
    assert _event_key("justification", {"consequent": "y", "antecedents": ["a"]}) == (
        "nodes/y/justifications/;a")


def test_a_nogood_is_a_justification_of_bottom():
    nogood = _event_key("nogood", {"antecedents": ["b", "a"], "informant": "r"})
    assert nogood == "nodes/%E2%8A%A5/justifications/r;a+b"
    assert nogood == _event_key("justification", {"consequent": "⊥", "antecedents": ["a", "b"],
                                                  "informant": "r"})
    # the empty environment as a nogood (nothing is consistent): refused as
    # a new event; a lifted version 1 row keeps its key
    from natms.names import event_key

    assert event_key("nogood", {"antecedents": []}, lifted=True) == "nodes/%E2%8A%A5/justifications/;"


def test_event_key_agrees_with_the_key_function_of_each_kind():
    from natms import names

    assert _event_key("assumption", {"datum": "x", "source": "s"}) == names.declaration_key(
        "assumption", "x", "s")
    assert names.event_key("assumption", {"datum": "x", "source": ""}, lifted=True) == (
        names.declaration_key("assumption", "x", ""))
    assert _event_key("assumption_pair", {"datum": "¬x", "negated_datum": "x"}) == names.pair_key("x")
    assert _event_key("justification", {"consequent": "c", "antecedents": ["a"], "informant": "i"}) == (
        names.justification_key("c", ["a"], "i"))


@pytest.mark.parametrize(
    "kind,payload",
    [
        ("premise", {"datum": " p"}),
        ("node", {"datum": "é"}),
        ("node", {"datum": "n", "source": "s "}),
        ("assumption_pair", {"datum": "x", "negated_datum": "y\n"}),
        ("justification", {"consequent": "c ", "antecedents": ["a"]}),
        ("justification", {"consequent": "c", "antecedents": ["\ta"]}),
        ("justification", {"consequent": "c", "antecedents": ["a"], "informant": " r"}),
        ("nogood", {"antecedents": ["a"], "informant": "r　"}),
    ],
)
def test_text_that_is_not_canonical_is_refused_not_keyed(kind, payload):
    from natms.names import NotCanonical

    with pytest.raises(NotCanonical):
        _event_key(kind, payload)


@pytest.mark.parametrize(
    "kind,payload",
    [
        ("premise", {"datum": "⊥"}),                                    # ⊥ is every record's
        ("node", {"datum": "."}),                                       # a dot-segment
        ("assumption", {"datum": ""}),                                  # empty
        ("assumption_pair", {"datum": "x", "negated_datum": "x"}),      # its own negation
        ("justification", {"consequent": "x", "antecedents": ["x"]}),   # justifies itself
        ("justification", {"consequent": "x", "antecedents": ["⊥"]}),   # ⊥ as an antecedent
        ("justification", {"consequent": 3, "antecedents": [1]}),       # contract v1's ids
        ("nogood", {"antecedents": [1, 2]}),
        ("justification", {"consequent": "x", "antecedents": "a"}),     # not a list
        ("node", {"datum": 7}),
        ("node", {"source": "s"}),                                      # no datum
        ("justification", {"antecedents": ["a"]}),                      # no consequent
        ("node", {"datum": "n", "source": 1}),
        ("justification", {"consequent": "x", "antecedents": ["a"], "informant": None}),
        ("retraction", {"datum": "x"}),                                 # no such kind
        ("node", {"datum": "a" * (MAX_NAME_BYTES + 1)}),                # past the limit
    ],
)
def test_an_event_the_record_refuses_has_no_key(kind, payload):
    with pytest.raises(ValueError):
        _event_key(kind, payload)


def test_a_key_does_not_depend_on_optional_fields_left_out():
    assert _event_key("node", {"datum": "n"}) == _event_key("node", {"datum": "n", "source": None})
    assert _event_key("assumption_pair", {"datum": "x"}) == _event_key(
        "assumption_pair", {"datum": "x", "negated_datum": None, "source": None})
    assert _event_key("nogood", {"antecedents": ["a"]}) == _event_key(
        "nogood", {"antecedents": ["a"], "informant": ""})


# --------------------------------------------------- refused as new events


@pytest.mark.parametrize("kind,payload", [
    ("nogood", {"antecedents": []}),
    ("nogood", {"antecedents": [], "informant": "r"}),
    ("justification", {"consequent": "⊥", "antecedents": []}),
    ("justification", {"consequent": "⊥", "antecedents": [], "informant": "r"}),
])
def test_the_empty_nogood_is_refused_with_its_code(kind, payload):
    from natms.names import content_event

    with pytest.raises(ValueError) as refused:
        content_event(kind, payload)
    assert refused.value.code == "empty_nogood"
    event, key = content_event(kind, payload, lifted=True)
    assert key == f"nodes/%E2%8A%A5/justifications/{payload.get('informant', '')};"


@pytest.mark.parametrize("kind,payload", [
    ("premise", {"datum": "p", "source": ""}),
    ("assumption", {"datum": "p", "source": ""}),
    ("node", {"datum": "p", "source": ""}),
    ("assumption_pair", {"datum": "p", "source": ""}),
])
def test_an_empty_source_is_refused_unless_lifted(kind, payload):
    from natms.names import content_event

    with pytest.raises(ValueError):
        content_event(kind, payload)
    event, key = content_event(kind, payload, lifted=True)
    assert event["source"] == "" and key.endswith("#")


def test_a_justification_of_bottom_with_antecedents_is_an_event():
    from natms.names import content_event

    assert content_event("justification", {"consequent": "⊥", "antecedents": ["a"]})[1] == (
        "nodes/%E2%8A%A5/justifications/;a")
