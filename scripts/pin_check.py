"""Fail when the action's default llm-council-core version has fallen behind.

llm-council ADR-057 D6: the pin is moved by a sync job in the core repo. When
that job breaks, nothing else notices. This check fails when the default's
major differs from the latest stable release on PyPI, or when the major is
equal and the minor is more than one behind. Pre-releases are ignored.
"""

from __future__ import annotations

import json
import re
import sys
import urllib.request
from typing import Dict, Iterable, Optional, Tuple

PYPI_URL = "https://pypi.org/pypi/llm-council-core/json"
_STABLE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_DEFAULT = re.compile(r"^  version:\n(?:    .*\n)*?    default: '([^']*)'", re.MULTILINE)

Version = Tuple[int, int, int]


def parse_stable(text: str) -> Optional[Version]:
    match = _STABLE.match(text.strip())
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def default_pin(action_yml: str) -> Optional[Version]:
    match = _DEFAULT.search(action_yml)
    return parse_stable(match[1]) if match else None


def latest_stable(releases: Dict[str, Iterable[dict]]) -> Optional[Version]:
    """Highest X.Y.Z release with at least one file that is not yanked."""
    best: Optional[Version] = None
    for name, files in releases.items():
        version = parse_stable(name)
        files = list(files or [])
        if version is None or not files or all(f.get("yanked") for f in files):
            continue
        if best is None or version > best:
            best = version
    return best


def check(pin: Optional[Version], latest: Optional[Version]) -> Tuple[bool, str]:
    if pin is None:
        return False, "action.yml has no X.Y.Z default for `version`."
    if latest is None:
        return False, "PyPI lists no stable llm-council-core release."
    shown = f"default {'.'.join(map(str, pin))}, latest stable {'.'.join(map(str, latest))}"
    if pin[0] != latest[0]:
        return False, f"Major differs ({shown}). A new core major needs an action release that supports it."
    if latest[1] - pin[1] > 1:
        return False, f"More than one minor behind ({shown}). Check the sync job in the core repo."
    return True, f"Pin is current ({shown})."


def main() -> int:
    try:
        with open("action.yml", encoding="utf-8") as handle:
            pin = default_pin(handle.read())
        with urllib.request.urlopen(PYPI_URL, timeout=30) as response:  # noqa: S310 - fixed https URL
            releases = json.load(response).get("releases", {})
    except (OSError, ValueError) as exc:
        print(f"::error::The pin could not be checked ({type(exc).__name__}).")
        return 1
    ok, message = check(pin, latest_stable(releases))
    print(("::notice::" if ok else "::error::") + message)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
