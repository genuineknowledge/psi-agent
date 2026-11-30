"""The third-party license rule, shared by the CLI and its tests.

Lives in ``scripts/`` because ``scripts/check_license_exceptions.py`` is a CLI and a
script cannot import a test module. ``tests/deploy/test_license_denylist.py`` imports
it from here.

A license is denied when it is AGPL / GPL / SSPL in any spelling (the Lesser and
Library GPL variants are not) or unknown. A denied entry needs a matching exception in
``packaging/license-exceptions.toml``; the exception's ``license`` must equal the
current value, so a re-licensed dependency falls out of its old decision. An exception
that matches no denied entry is stale.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import gen_third_party_notices as gen

REPO_ROOT = Path(__file__).resolve().parent.parent
NOTICES = REPO_ROOT / "THIRD_PARTY_NOTICES.md"
EXCEPTIONS = REPO_ROOT / "packaging" / "license-exceptions.toml"
PENDING = "pending-publisher-decision"

# GPL in any spelling except the Lesser/Library variant; AGPL and SSPL outright.
# ``v3`` / ``v2+`` suffixes and lower case are common in free-text metadata.
_DENY = re.compile(
    r"(?<![A-Za-z])A?GPL(?:v?\d[\d.]*\+?)?(?![A-Za-z])"
    r"|(?<!Lesser )(?<!Library )General Public License"
    r"|Affero"
    r"|(?<![A-Za-z])SSPL(?:v?\d[\d.]*)?(?![A-Za-z])"
    r"|Server Side Public License",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Entry:
    section: str
    name: str
    license: str


def entries(notices: Any) -> list[Entry]:
    return [
        *(Entry("python", r.name, r.license) for r in notices.python),
        *(Entry("npm", r.name, r.license) for r in notices.npm),
        *(Entry("asset", r.path, r.license) for r in notices.assets),
    ]


def is_denied(license_text: str) -> bool:
    return license_text == gen.UNKNOWN or bool(_DENY.search(license_text))


def violations(found: list[Entry], exceptions: list[dict[str, str]]) -> tuple[list[Entry], list[dict[str, str]]]:
    """Return (denied entries without a matching exception, exceptions matching nothing).

    ``exceptions`` must come from :func:`load_exceptions`, which has already checked the
    fields; an exception without a reason is refused there (``ExceptionsError``), not here.
    """
    keys = {(e["section"], e["name"], e["license"]) for e in exceptions}
    denied = [e for e in found if is_denied(e.license)]
    unregistered = [e for e in denied if (e.section, e.name, e.license) not in keys]
    live = {(e.section, e.name, e.license) for e in denied}
    stale = [x for x in exceptions if (x["section"], x["name"], x["license"]) not in live]
    return unregistered, stale


class ExceptionsError(ValueError):
    """The exceptions file is not usable. The message names a field and an entry number."""


def validate_exceptions(found: object) -> list[dict[str, str]]:
    """Check the shape of the ``exception`` collection before anything is compared.

    Every record must be a table whose four fields are non-empty strings. Without this a
    ``reason`` that is an array holding the pending marker stringifies to text that does
    not start with the marker, and the record would read as decided.
    """
    if not isinstance(found, list):
        raise ExceptionsError("'exception' must be an array of tables")
    checked: list[dict[str, str]] = []
    for number, exc in enumerate(found, 1):
        if not isinstance(exc, dict):
            raise ExceptionsError(f"exception #{number} is not a table")
        record: dict[str, str] = {}
        for key in ("section", "name", "license", "reason"):
            value = exc.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ExceptionsError(f"exception #{number}: '{key}' is missing or not a non-empty string")
            record[key] = value
        checked.append(record)
    return checked


def load_exceptions(path: Path) -> list[dict[str, str]]:
    """Read the exceptions file and validate it; raises ``ExceptionsError`` or a TOML / OS error."""
    return validate_exceptions(tomllib.loads(path.read_text(encoding="utf-8")).get("exception", []))
