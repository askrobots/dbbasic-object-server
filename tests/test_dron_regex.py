"""The DRON regular-expression dialect (docs/dron.md, "Regular expressions").

A `validation.pattern` is written in a subset Python's `re` and ECMAScript
read alike, and means one thing: the whole value matches. This file holds

- the table of patterns with the verdict (in the dialect or not, and why);
- the agreement: for every pattern in the dialect, the engine's answer on each
  sample equals ECMAScript's, `new RegExp("^(?:" + pattern + ")$", "u")`.
  ECMAScript's answers are in tests/dron_regex_ecmascript.json, written by
  Node from this file's cases (tests/dron_regex_reference.js says how); when
  `node` is installed the test also runs it afresh;
- the places Python's own reading differs, each shown to differ;
- every pattern shipped in a package or in dron/*.schema.json.

Run as a script, it prints the cases for the reference script.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

import object_records  # noqa: E402
import object_schemas  # noqa: E402

REFERENCE = Path(__file__).with_name("dron_regex_ecmascript.json")
REFERENCE_SCRIPT = Path(__file__).with_name("dron_regex_reference.js")


def _walk_patterns(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "pattern" and isinstance(value, str):
                yield value
            elif key == "patternProperties" and isinstance(value, dict):
                yield from value
                yield from _walk_patterns(value)
            else:
                yield from _walk_patterns(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk_patterns(value)


def _patterns_in(paths) -> dict[str, list[str]]:
    """pattern -> the files that hold it."""
    found: dict[str, list[str]] = {}
    for path in paths:
        for pattern in _walk_patterns(json.loads(path.read_text(encoding="utf-8"))):
            found.setdefault(pattern, []).append(str(path.relative_to(ROOT)))
    return found


PACKAGE_PATTERNS = _patterns_in(sorted(ROOT.glob("packages*/*/schemas/*.json")))
SCHEMA_FILE_PATTERNS = _patterns_in(sorted((ROOT / "dron").glob("*.schema.json")))

# In the dialect, one of each construct. The shipped patterns are added below.
ALLOWED = [
    # literals and the empty pattern
    "", "a", "abc", "a b", "é", "😀", "a-b", "-", "#", "=!<>:,@%&~'\"`;_", "&&", "--",
    # any character
    ".", ".*", "a.b", ".{2}", ".+",
    # classes and ranges
    "[a-z]+", "[^a-z]+", "[A-Za-z0-9_]{1,64}", "[-a]+", "[a-]+", "[^-a]+", r"[a\-z]+", r"[\]\[]+",
    r"[\^a]+", "[a^]+", "[.]", "[$]", "[(){}|/*+?]+", "[+--]+", "[--a]+", "[à-ÿ]+", "[😀]", "[ ]+",
    r"[\x00-\x1f]", r"[\u2028]", r"[\u00e0-\u00ff]+", r"[\t\n\r\f\v]+", r"[\\]", r"[\/]", "[&|~]+",
    # the class escapes, outside and inside a class
    r"\d+", r"\D+", r"\w+", r"\W+", r"\s+", r"\S+", r"[\s]+", r"[^\s]+", r"[\d.]+", r"[^\d]+",
    r"[\w-]+", r"[^\w]+", r"[\D]+", r"[\W]+", r"[\s\d]+", r"[^\s@]+@[^\s@]+", r"[-\d]+",
    # character escapes
    r"\t", r"\n", r"\r", r"\f", r"\v", r"\x41", r"\u00e9", r"\u0041+", r"\.", r"\/", r"\\",
    r"\{value\}", r"\(\)", r"\[\]", r"\^\$", r"\*\+\?\|", r"\u2028", r"\xa0",
    # anchors
    "^a$", "^", "$", "^$", "a$|b", "a|^b", r"a$\n", r"(?=[a\n]$)[a\n]+", "(^a)|(b$)",
    # groups, alternation, lookahead
    "a|b", "a|b|", "|a", "(a|b)+", "(?:ab)*", "((a)(b))+", "()", "(?=a)\\w+", "(?!a)\\w+",
    "(?=.{1,3}$)[a-z]+", "(?!.*aa)[ab]+", "(a|ab)(c|bcd)", "(?:a|b)(?:c|d)?",
    # quantifiers, greedy and lazy
    "a?", "a*", "a+", "a{2}", "a{2,}", "a{1,2}", "a{0}", "a{0,0}", "a+?b", "a*?", "a??", "a{2}?",
    "a{1,}?b", "(ab){2}", "[ab]{2,3}", r"\d{4}-\d{2}-\d{2}", "(a*)*", "(a|)+", "(a?)+b",
]
PATTERNS = list(dict.fromkeys(ALLOWED + sorted(PACKAGE_PATTERNS) + sorted(SCHEMA_FILE_PATTERNS)))

# Outside the dialect, with the words the refusal must hold.
REFUSED = [
    # does not parse anywhere
    ("(", "the ( at position 0 is never closed"),
    ("a)", "the ) at position 1 closes nothing"),
    ("[a-", "the [ at position 0 is never closed"),
    ("[a", "the [ at position 0 is never closed"),
    ("*a", "the * at position 0 has nothing to repeat"),
    ("a|*", "has nothing to repeat"),
    ("a**", "it follows another quantifier"),
    ("a{2}{3}", "it follows another quantifier"),
    ("a{3,2}", "has its numbers out of order"),
    ("[z-a]", "the range z-a at position 1 is out of order"),
    ("a\\", "it ends in a backslash"),
    # the forms the two engines read differently, or only one reads
    ("(?<=a)b", "a lookbehind"),
    ("(?<!a)b", "a lookbehind"),
    ("(?<name>a)", "a named group"),
    ("(?P<name>a)", "a named group"),
    ("(?P=name)", "a named group"),
    ("(?i)abc", "an inline flag"),
    ("(?i:abc)", "an inline flag"),
    ("(?s).", "an inline flag"),
    ("(?m)^a$", "an inline flag"),
    ("(?x) a", "an inline flag"),
    ("(?-i:a)", "an inline flag"),
    ("(?#note)a", "a comment"),
    ("(?>a+)b", "an atomic group"),
    ("(?(1)a|b)", "a conditional"),
    (r"(a)\1", "a backreference"),
    (r"(?:a)\9", "a backreference"),
    (r"\k<name>", "a named backreference"),
    ("a++", "a possessive quantifier"),
    ("a*+", "a possessive quantifier"),
    ("a?+", "a possessive quantifier"),
    ("a{2}+", "a possessive quantifier"),
    (r"\bword\b", "\\b (a word boundary) is not in the dialect"),
    (r"a\B", "\\B (not a word boundary) is not in the dialect"),
    (r"\Aabc", "\\A is not in the dialect; write ^"),
    (r"abc\Z", "\\Z is not in the dialect; write $"),
    (r"abc\z", "\\z is not in the dialect; write $"),
    (r"\p{L}+", "a Unicode property"),
    (r"\P{L}+", "a Unicode property"),
    (r"\N{DASH}", "a named character"),
    (r"\cA", "a control escape"),
    (r"\0", "write \\x00"),
    (r"\a", "write \\x07"),
    (r"\e", "write \\x1b"),
    (r"\U0001F600", "write the character itself"),
    (r"\u{1F600}", "write \\uXXXX or the character itself"),
    (r"\ud83d\ude00", "half of a surrogate pair"),
    (r"\u12", "exactly 4 hexadecimal digits"),
    (r"\x4", "exactly 2 hexadecimal digits"),
    (r"\q", "the escape \\q at position 0 is not in the dialect"),
    (r"a\-b", "write '-' without the backslash"),
    (r"a\@b", "write '@' without the backslash"),
    (r"a\ b", "write ' ' without the backslash"),
    (r"\_", "write '_' without the backslash"),
    ("a{,3}", "is not a count such as {2}, {2,} or {2,5}"),
    ("a{x}", "write \\{ for a literal {"),
    ("{value}", "write \\{ for a literal {"),
    ("a}", "a literal } is written \\}"),
    ("a]", "a literal ] is written \\]"),
    ("^*", "an anchor cannot be repeated"),
    ("$+", "an anchor cannot be repeated"),
    ("(?=a)*a", "a lookahead cannot be repeated"),
    ("(?!a)?b", "a lookahead cannot be repeated"),
    # classes
    ("[]a]", "is empty, or starts with a ]"),
    ("[^]a]", "is empty, or starts with a ]"),
    ("[]", "is empty, or starts with a ]"),
    ("[a[b]", "a literal [ inside a class is written \\["),
    ("[[:alpha:]]", "a literal [ inside a class is written \\["),
    ("[a-z&&[^b]]", "&& inside a class"),
    ("[a||b]", "|| inside a class"),
    ("[a~~b]", "~~ inside a class"),
    ("[a-z-9]", "a literal - inside a class is written first, last or as \\-"),
    (r"[\w-z]", "\\w cannot start a range"),
    (r"[a-\d]", "\\d cannot end a range"),
    (r"[\S]", "\\S inside a class is not in the dialect"),
    (r"[\b]", "write \\x08 for a backspace"),
    (r"[\q]", "the escape \\q"),
    ("\ud800", "half of a surrogate pair"),
    ("[\udfff]", "half of a surrogate pair"),
]

SAMPLES = [
    "", "a", "b", "ab", "ba", "abc", "aa", "aaa", "abab", "ABC", "USD", "usd", "USD\n", "a\n", "\n", "\n\n",
    "a\nb", "a\rb", "\r", "\r\n", "a\u2028b", "\u2028", "\u2029", " ", "  ", "a b", "\t", "\v", "\f",
    "\u00a0", "a\u00a0b", "\u1680", "\u2003", "\u202f", "\u205f", "\u3000", "\ufeff", "\u180e", "\u200b",
    "\x1c", "\x1f", "\x85", "\x00", "\x08", "\x07", "1", "12", "2026-12-03", "2026-12-03T10:00:00Z", "١٢", "٣",
    "１２", "é", "É", "ß", "ſ", "K", "ÿ", "à", "😀", "a😀", "😀😀", "_", "-", "--", "a-b", "a-", "+", ",", ".",
    "a.b", "a/b", "/", "/a b", "/a", "^", "$", "^$", "\\", "[", "]", "[]", "(", ")", "()", "{", "}", "|", "*",
    "*+?|", "{value}", "x {value} y", "{other}", "&&", "&", "~", "#", "@", "x@y", "x y@z", "A", "Z", "z9_",
    "foo.bar_1", "foo", "Foo", "foo-bar", "https://example.test/x", "http://example.test/a b",
    "https://example.test/x\n", "ftp://example.test", "void,refund", "void,", "acd", "abcd", "abbcd", "bc", "bd",
    "1.5e3", " 12 ", "1_0", "+.5", "example.test", "a..b", "role:admin", "user:", "public", "$x", "x$",
    "0.2", "01.2", "0 0 * * *", "0 0 * * * *", "é" * 3, "e\u0301", "=!<>:,@%&~'\"`;_", "A" * 64, "A" * 65,
    "0123456789abcdef" * 4, "collection/id", "a/b/c",
]


def _cases() -> dict:
    return {"patterns": PATTERNS, "refused": [pattern for pattern, _ in REFUSED], "samples": SAMPLES}


def _engine(pattern: str) -> list[int]:
    return [index for index, sample in enumerate(SAMPLES) if object_schemas.pattern_matches(pattern, sample)]


def _disagreements(reference: dict) -> list[str]:
    assert reference["samples"] == SAMPLES, (
        "the samples changed: regenerate tests/dron_regex_ecmascript.json (see dron_regex_reference.js)")
    assert list(reference["matches"]) == PATTERNS, (
        "the patterns changed: regenerate tests/dron_regex_ecmascript.json (see dron_regex_reference.js)")
    problems = []
    for pattern in PATTERNS:
        ours, theirs = set(_engine(pattern)), set(reference["matches"][pattern])
        for index in sorted(ours ^ theirs):
            problems.append(
                f"{pattern!r} on {SAMPLES[index]!r}: engine {index in ours}, ECMAScript {index in theirs}")
    return problems


# -- the table -------------------------------------------------------------


def test_every_pattern_in_the_table_of_allowed_ones_is_in_the_dialect():
    refused = {pattern: object_schemas.pattern_problem(pattern) for pattern in PATTERNS}
    assert {pattern: why for pattern, why in refused.items() if why} == {}


def test_every_pattern_in_the_table_of_refused_ones_is_refused_and_says_why():
    wrong = []
    for pattern, expected in REFUSED:
        problem = object_schemas.pattern_problem(pattern)
        if problem is None or expected not in problem:
            wrong.append((pattern, expected, problem))
    assert wrong == []


def test_a_pattern_that_is_not_text_is_not_one():
    for value in (5, None, ["a"], True):
        assert "it must be text" in object_schemas.pattern_problem(value)


def test_a_count_too_large_to_compile_is_refused_not_raised():
    assert "does not compile" in object_schemas.pattern_problem("a{99999999999999999999}")


def test_the_refused_table_covers_what_the_page_says_is_left_out():
    words = " ".join(expected for _, expected in REFUSED)
    for kind in ("lookbehind", "named group", "inline flag", "backreference", "possessive", "atomic",
                 "conditional", "comment", "word boundary", "\\A", "\\Z", "Unicode property", "control escape"):
        assert kind in words, kind


# -- agreement with ECMAScript ---------------------------------------------


def test_the_engine_agrees_with_ecmascript_on_every_allowed_pattern_and_sample():
    assert _disagreements(json.loads(REFERENCE.read_text(encoding="utf-8"))) == []


def test_the_recorded_ecmascript_answers_are_what_node_gives_today():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed; the recorded answers are compared in the test above")
    done = subprocess.run(
        [node, str(REFERENCE_SCRIPT)], input=json.dumps(_cases()), capture_output=True, text=True,
        encoding="utf-8", timeout=120, check=True)
    today = json.loads(done.stdout)
    recorded = json.loads(REFERENCE.read_text(encoding="utf-8"))
    # Every match answer must be the same on every ECMAScript engine. Whether
    # a pattern the dialect refuses compiles there is only recorded, and for
    # the scoped inline flags it depends on the engine's age: ECMAScript 2025
    # (Node 24) accepts `(?i:...)`, earlier engines do not.
    for pattern in NEWER_ECMASCRIPT_ONLY:
        today["refused_compiles_in_ecmascript"].pop(pattern)
        recorded["refused_compiles_in_ecmascript"].pop(pattern)
    assert today == recorded


# Refused forms that compile only in newer ECMAScript engines (regexp modifiers,
# ES2025). The dialect refuses them either way: older engines reject them.
NEWER_ECMASCRIPT_ONLY = ("(?i:abc)", "(?-i:a)")


def test_the_newer_ecmascript_forms_are_still_refused():
    for pattern in NEWER_ECMASCRIPT_ONLY:
        assert pattern in dict(REFUSED)
        assert object_schemas.pattern_problem(pattern)


def test_the_agreement_is_not_empty():
    # Each allowed pattern but the ones nothing here can match is exercised
    # both ways, so an engine that answered False to everything would fail.
    reference = json.loads(REFERENCE.read_text(encoding="utf-8"))
    matched = [pattern for pattern in PATTERNS if reference["matches"][pattern]]
    assert len(matched) >= len(PATTERNS) - 3
    assert all(len(reference["matches"][pattern]) < len(SAMPLES) for pattern in PATTERNS)
    assert len(PATTERNS) > 150 and len(SAMPLES) > 120


# -- where Python's own reading differs, and the dialect's does not ---------

# (pattern, value, what Python's re.fullmatch says, what the dialect and ECMAScript say)
PYTHON_DIFFERS = [
    # `$` also matches before a final newline in Python.
    (r"a$\n", "a\n", True, False),
    (r"(?=[a\n]$)[a\n]+", "a\n", True, False),
    (r"(?=.*$)[^x]+", "ab\n", True, False),
    # `\d` and `\w` are every Unicode digit and letter in Python.
    (r"\d+", "١٢", True, False),
    (r"\d+", "１２", True, False),
    (r"\w+", "é", True, False),
    (r"[\w-]+", "naïve", True, False),
    (r"\W", "é", False, True),
    (r"\D", "٣", False, True),
    # `\s`: Python counts the separators U+001C to U+001F and U+0085, ECMAScript
    # counts U+FEFF; re.ASCII would count neither, nor a no-break space.
    (r"\s", "\x1c", True, False),
    (r"\s", "\x85", True, False),
    (r"\S", "\x1f", False, True),
    (r"\s", "\ufeff", False, True),
    (r"[^\s@]+@[^\s@]+", "x\ufeff@y", True, False),
    # `.` leaves out only \n in Python; ECMAScript leaves out \r, U+2028 and U+2029 too.
    (r"a.b", "a\rb", True, False),
    (r".", "\u2028", True, False),
    (r".*", "a\u2029b", True, False),
]


def test_each_documented_difference_is_real_and_the_dialect_takes_the_ecmascript_side():
    wrong = []
    for pattern, value, python_says, dialect_says in PYTHON_DIFFERS:
        if (re.fullmatch(pattern, value) is not None) != python_says:
            wrong.append(("python", pattern, value))
        if object_schemas.pattern_matches(pattern, value) != dialect_says:
            wrong.append(("dialect", pattern, value))
    assert wrong == []


def test_re_ascii_alone_would_not_give_ecmascript_white_space():
    # Why `\s` is spelt out instead of left to re.ASCII.
    for space in ("\u00a0", "\u2028", "\u3000", "\ufeff"):
        assert re.fullmatch(r"\s", space, re.ASCII) is None
        assert object_schemas.pattern_matches(r"\s", space)
    for pattern, value, _, dialect_says in PYTHON_DIFFERS:
        assert pattern in PATTERNS or object_schemas.pattern_problem(pattern) is None


def test_a_value_ending_in_a_newline_does_not_match_a_pattern_ending_in_dollar():
    for pattern in ("^[A-Z]{3}$", "[A-Z]{3}$", "^https?://\\S+$", "^[a-z][a-z0-9_]*$", "^.*$", "^[^x]*$"):
        value = {"^https?://\\S+$": "https://example.test/x"}.get(pattern, "USD" if "A-Z" in pattern else "usd")
        assert object_schemas.pattern_matches(pattern, value), pattern
        if pattern != "^[^x]*$":  # a class that admits a newline admits it
            assert not object_schemas.pattern_matches(pattern, value + "\n"), pattern
    assert object_schemas.pattern_matches("^[^x]*$", "usd\n")
    # Searching, as a JSON Schema validator does: Python's `$` would find a match.
    assert re.search("^[A-Z]{3}$", "USD\n") is not None
    source = object_schemas.portable_pattern_source("^[A-Z]{3}$")
    assert re.compile(source, re.ASCII).search("USD\n") is None
    assert re.compile(source, re.ASCII).search("USD") is not None


def test_the_whole_value_must_match_with_or_without_anchors():
    assert object_schemas.pattern_matches("[a-z]+", "abc")
    assert not object_schemas.pattern_matches("[a-z]+", "abc1")
    assert not object_schemas.pattern_matches("a|ab", "abc")
    assert object_schemas.pattern_matches("a|ab", "ab")


# -- the engine ------------------------------------------------------------


def _field(pattern):
    return {"name": "code", "validation": {"pattern": pattern}}


def test_a_write_is_judged_with_the_dialects_meaning():
    object_records._validate_field_rules(_field(r"\d+"), "12")
    for pattern, value in ((r"\d+", "١٢"), (r"a$\n", "a\n"), ("a.b", "a\rb"), (r"\S+", "a\ufeffb")):
        with pytest.raises(object_records.InvalidRecordPayloadError, match="does not match pattern"):
            object_records._validate_field_rules(_field(pattern), value)


def test_a_stored_pattern_outside_the_dialect_is_still_read_as_python_read_it():
    # A schema already on the box (or saved through the schema API) is not
    # refused: its pattern keeps the meaning it had.
    for pattern, good, bad in ((r"(?i)usd", "UsD", "eur"), (r"(?<=a)b|\bab\b", "ab", "abc"),
                               (r"(?P<y>\d{4})-(?P=y)", "٢٠٢٦-٢٠٢٦", "2026-2025")):
        assert object_schemas.pattern_problem(pattern)
        object_records._validate_field_rules(_field(pattern), good)
        with pytest.raises(object_records.InvalidRecordPayloadError, match="does not match pattern"):
            object_records._validate_field_rules(_field(pattern), bad)
    with pytest.raises(object_records.InvalidRecordPayloadError, match="validation pattern is invalid"):
        object_records._validate_field_rules(_field("("), "a")
    # The stored synonym is read the same way.
    object_records._validate_field_rules({"name": "code", "validation": {"regex": "[a-z]+$"}}, "abc")


def test_normalizing_a_stored_schema_does_not_refuse_a_pattern_outside_the_dialect():
    schema = object_schemas.normalize_schema(
        "widgets", {"name": "widgets", "fields": [{"name": "id"}, _field(r"(?i)\bab\b")]})
    assert schema["fields"][1]["validation"]["pattern"] == r"(?i)\bab\b"


def test_a_declaration_with_a_pattern_outside_the_dialect_is_refused_by_name():
    with pytest.raises(ValueError) as refused:
        object_schemas.normalize_declaration(
            "widgets", {"name": "widgets", "fields": [{"name": "id"}, _field(r"(?i)\bab\b")]})
    assert str(refused.value).endswith(
        "field 'code' validation: pattern '(?i)\\\\bab\\\\b' is not a DRON regular expression: an inline flag "
        "((?i at position 0) is not in the dialect; write both cases, as in [Aa]. "
        'The dialect is in docs/dron.md, "Regular expressions"')


# -- what is shipped --------------------------------------------------------


def test_every_pattern_a_shipped_package_declares_is_in_the_dialect():
    assert len(PACKAGE_PATTERNS) >= 10
    outside = {pattern: (object_schemas.pattern_problem(pattern), files)
               for pattern, files in PACKAGE_PATTERNS.items() if object_schemas.pattern_problem(pattern)}
    assert outside == {}


def test_every_pattern_in_the_dron_schema_files_is_in_the_dialect():
    # A JSON Schema validator searches, and these say so with their own
    # anchors; the dialect is what makes the anchors mean one thing.
    assert len(SCHEMA_FILE_PATTERNS) >= 25
    outside = {pattern: (object_schemas.pattern_problem(pattern), files)
               for pattern, files in SCHEMA_FILE_PATTERNS.items() if object_schemas.pattern_problem(pattern)}
    assert outside == {}


if __name__ == "__main__":
    json.dump(_cases(), sys.stdout)
