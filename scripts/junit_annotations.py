#!/usr/bin/env python3
"""Print GitHub Actions error annotations for the failures in a JUnit XML file.

CI job logs can be read only by a signed-in account, even on a public
repository; annotations can be read by anyone through the API. So a failing
run names its failing tests where everyone can see them:

    python scripts/junit_annotations.py build/junit.xml

Prints one annotation listing every failed or errored test (name and the
first line of its message), then one per failure, up to nine. Exits 0 when
the file is missing or unreadable (the test step's own failure already
fails the job); never prints anything but test names and pytest's messages.
"""
from __future__ import annotations

import sys
import xml.etree.ElementTree as ET

PER_TEST = 9  # GitHub keeps ten error annotations a step; one is the list


def _escape(text: str) -> str:
    # Workflow-command escaping for a message.
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(text: str) -> str:
    # A property value (file=, title=) also may not carry ',' or ':'.
    return _escape(text).replace(":", "%3A").replace(",", "%2C")


def failures(path: str) -> list[tuple[str, str, str]]:
    """(test id, file, first message line) for each failure or error."""
    found = []
    for case in ET.parse(path).getroot().iter("testcase"):
        for kind in ("failure", "error"):
            problem = case.find(kind)
            if problem is None:
                continue
            classname = case.get("classname", "")
            name = case.get("name", "")
            module = classname.replace(".", "/")
            test_id = f"{module}.py::{name}" if classname else name
            message = (problem.get("message") or problem.text or kind).strip().splitlines()
            found.append((test_id, f"{module}.py" if classname else "", (message[0] if message else kind)[:300]))
    return found


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: junit_annotations.py JUNIT_XML", file=sys.stderr)
        return 2
    try:
        found = failures(argv[1])
    except (OSError, ET.ParseError) as exc:
        print(f"::warning::no readable JUnit file at {argv[1]}: {type(exc).__name__}")
        return 0
    if not found:
        return 0
    listing = "\n".join(f"{test_id}: {message}" for test_id, _, message in found)
    print(f"::error title={len(found)} failing tests::{_escape(listing)}")
    for test_id, file, message in found[:PER_TEST]:
        where = f" file={_escape_property(file)}," if file else " "
        print(f"::error{where}title={_escape_property(test_id)}::{_escape(message)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
