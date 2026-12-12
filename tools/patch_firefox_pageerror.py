"""
Guard Playwright's Firefox `pageError` serializer against a missing `location`.

Why this exists
---------------
Playwright's driver serializes every uncaught page error as:

    location: {
      url: pageError.location.url,
      ...
    }

Chromium always populates `location`. Firefox (and therefore Camoufox) does not
always do so, and the driver then throws *inside its own event listener*:

    TypeError: Cannot read properties of undefined (reading 'url')

That unhandled exception tears down the whole connection, so the Python side
sees ``Connection closed while reading from the driver``. Any uncaught JS error
on the page -- including an error thrown by a third-party SPA over which we have
no control -- kills an otherwise healthy run. Values observed in practice: the
crash lands right after AWS accepts the Builder ID password and the Quick SPA
raises, losing the freshly created account.

The bug lives in the bundled node driver, so it cannot be fixed from page
scripts or from Python: an init script cannot stop the browser from reporting an
uncaught error. Patching the serializer to fall back to an empty location keeps
the event well-formed for the Python client while preserving the signal.

Usage
-----
    python tools/patch_firefox_pageerror.py            # apply (idempotent)
    python tools/patch_firefox_pageerror.py --check    # report status
    python tools/patch_firefox_pageerror.py --revert   # restore the backup

The patch is reversible and re-applies cleanly after a Playwright upgrade, but a
new Playwright install drops it, so re-run after upgrading.
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

MARKER = "pageError.location &&"
# Playwright ships two copies of this serializer (browser-level and
# context-level) with different indentation, so match the payload, not the
# surrounding block, and replace every occurrence.
FIELD_URL = "url: pageError.location.url,"
FIELD_URL_FIXED = 'url: (pageError.location && pageError.location.url) || "",'
FIELD_LINE = "line: pageError.location.lineNumber,"
FIELD_LINE_FIXED = "line: (pageError.location && pageError.location.lineNumber) || 0,"
FIELD_COLUMN = "column: pageError.location.columnNumber"
FIELD_COLUMN_FIXED = "column: (pageError.location && pageError.location.columnNumber) || 0"


def driver_bundle() -> Path:
    """Locate Playwright's bundled node driver inside the installed package."""
    try:
        import playwright
    except ImportError:  # pragma: no cover - playwright is a hard dependency
        raise SystemExit("playwright is not installed; nothing to patch")

    package_dir = Path(playwright.__file__).resolve().parent
    bundle = package_dir / "driver" / "package" / "lib" / "coreBundle.js"
    if not bundle.exists():
        raise SystemExit(f"driver bundle not found at {bundle}")
    return bundle


def _replacements(text: str) -> int:
    """Count how many unpatched serializer fields remain."""
    return text.count(FIELD_URL) + text.count(FIELD_LINE) + text.count(FIELD_COLUMN)


def status(bundle: Path) -> str:
    text = bundle.read_text(encoding="utf-8", errors="ignore")
    remaining = _replacements(text)
    if MARKER in text and remaining == 0:
        return "patched"
    if MARKER in text:
        return "partially-patched"
    if remaining:
        return "unpatched"
    return "unknown"


def apply_patch(bundle: Path) -> int:
    state = status(bundle)
    if state == "patched":
        print(f"[=] already patched: {bundle}")
        return 0
    if state == "unknown":
        print(
            "[!] could not find the expected serializer block.\n"
            "    Playwright may have changed the driver; inspect and patch manually.",
            file=sys.stderr,
        )
        return 2

    backup = bundle.with_suffix(bundle.suffix + ".orig")
    if not backup.exists():
        shutil.copy2(bundle, backup)
        print(f"[+] backup written: {backup}")

    text = bundle.read_text(encoding="utf-8", errors="ignore")
    fixed = (
        text.replace(FIELD_URL, FIELD_URL_FIXED)
        .replace(FIELD_LINE, FIELD_LINE_FIXED)
        .replace(FIELD_COLUMN, FIELD_COLUMN_FIXED)
    )
    bundle.write_text(fixed, encoding="utf-8")
    print(f"[+] patched {state} bundle: {bundle} | remaining unpatched fields: {_replacements(fixed)}")
    return 0


def revert_patch(bundle: Path) -> int:
    backup = bundle.with_suffix(bundle.suffix + ".orig")
    if not backup.exists():
        print("[!] no backup to restore", file=sys.stderr)
        return 2
    shutil.copy2(backup, bundle)
    print(f"[+] restored from backup: {bundle}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="report patch status only")
    parser.add_argument("--revert", action="store_true", help="restore the original driver")
    args = parser.parse_args()

    bundle = driver_bundle()
    if args.check:
        print(f"[i] {bundle}\n[i] status: {status(bundle)}")
        return 0
    if args.revert:
        return revert_patch(bundle)
    return apply_patch(bundle)


if __name__ == "__main__":
    raise SystemExit(main())
