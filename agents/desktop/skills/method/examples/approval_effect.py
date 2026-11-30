"""Apply a protected effect only when the decision Artifact allows it.

Stdin is the Method Program payload. ``inputs.decision`` must be the string
``approve`` before this script creates ``approval-effect.txt`` in the working
directory. Every other decision exits without that file.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main() -> None:
    """Write the effect file once, or withhold it."""

    payload = json.load(sys.stdin)
    if not isinstance(payload, dict):
        raise TypeError("method Program input must be a JSON object")
    inputs = payload.get("inputs")
    if not isinstance(inputs, dict):
        raise TypeError("method Program input must contain an inputs object")
    decision = inputs.get("decision")
    if not isinstance(decision, str):
        raise TypeError("decision must be a string")
    if decision != "approve":
        sys.stdout.write("withheld\n")
        return
    path = Path("approval-effect.txt")
    if path.exists():
        raise RuntimeError("protected effect already exists")
    path.write_text("applied\n", encoding="utf-8")
    sys.stdout.write("applied\n")


if __name__ == "__main__":
    main()
