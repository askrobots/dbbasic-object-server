"""Assertions for what a package declares, written so an ADDITION cannot break them.

A package test that says `forms.default.fields == [...]`, `dependencies ==
[...]` or `schema["version"] == 3` fails the moment somebody adds a field,
a dependency or a version bump -- a green change turned red by a test that
was only ever meant to say "these are still here". That cost a usability
trial's authors a failing suite on a perfectly good addition (see "A
failing pin on a pure addition is a test bug" in docs/package-authoring.md).

Use these for lists and versions a package may grow. Keep exact equality
for what must NOT change: a permission rule, a transition target set, a
hidden field, a money computation. Those are behaviour and security, and a
change there SHOULD fail until a person decides it is intended.
"""


def assert_includes_in_order(actual, expected):
    """`expected` is a subsequence of `actual`: every member is present, and
    the members keep the relative order the test names. Extra members, before,
    between or after, are fine."""
    actual = list(actual)
    remaining = iter(actual)
    missing = [item for item in expected if item not in remaining]
    assert not missing, (
        f"expected {list(expected)!r} to appear in this order within {actual!r}; "
        f"missing or out of order from {missing[0]!r}")


def version_at_least(actual, minimum):
    """A dotted version (`"0.6.0"`) is at least `minimum`, compared as numbers
    so `0.10.0` is above `0.6.0`."""
    def parts(text):
        return tuple(int(piece) for piece in str(text).split(".") if piece.isdigit())
    return parts(actual) >= parts(minimum)
