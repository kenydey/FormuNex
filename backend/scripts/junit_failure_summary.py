"""Print failing test names from a pytest junitxml report.

CI observability for the Windows shards: job logs are not reachable from
outside GitHub, so failure names must land in the step summary and as
::error:: annotations (visible via the public annotations API).

Usage: python scripts/junit_failure_summary.py <junit.xml> [title]
Exit code is always 0; this is reporting, never a gate.
"""
from __future__ import annotations

import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def failing_tests(path: Path) -> list[str]:
    try:
        root = ET.parse(path).getroot()
    except Exception:
        return []
    names: list[str] = []
    for case in root.iter("testcase"):
        if case.find("failure") is not None or case.find("error") is not None:
            classname = case.get("classname", "")
            name = case.get("name", "")
            names.append(f"{classname}::{name}" if classname else name)
    return names


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("usage: junit_failure_summary.py <junit.xml> [title]")
        return 0
    title = argv[2] if len(argv) > 2 else "pytest failures"
    names = failing_tests(Path(argv[1]))
    if not names:
        print(f"{title}: no failing tests in {argv[1]}")
        return 0
    print(f"{title}: {len(names)} failing test(s)")
    for name in names:
        print(f"::error::{title}: {name}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(f"### {title}: {len(names)} failing test(s)\n\n")
            for name in names:
                fh.write(f"- `{name}`\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
