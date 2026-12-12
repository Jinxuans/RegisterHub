"""
Fingerprint & Stealth Enhancement Engine.
Provides client-side fingerprint masking and external Anti-Detect/Fingerprint browser CDP connection.
"""
from typing import Optional, Dict, Any
from playwright.sync_api import BrowserContext, Browser, Playwright

# Camoufox (Firefox) + Playwright 1.60 driver bug
# ------------------------------------------------
# Playwright's dispatcher serializes every uncaught page error as:
#     location: { url: pageError.location.url, ... }
# Chromium always populates `location`; Firefox does not, so the driver throws
# *inside its own event listener* and the whole connection dies with
# "Connection closed while reading from the driver". Observed exactly once per
# Camoufox run, right after AWS accepted the password and the Quick SPA threw.
#
# This is a driver defect we cannot patch from user code (the throwing code runs
# in the bundled node driver), so the engineering answer is to stop causing page
# errors: Camoufox already ships genuine, self-consistent fingerprints, and an
# extra init script that rewrites JavaScript built-ins is exactly the kind of
# injected script that throws on modern SPAs. Under Camoufox we therefore skip
# the generic masking payload entirely rather than risk the crash.
STEALTH_PAYLOAD_FOR_FIREFOX = """
(() => {
    // Minimal, non-destructive: only fill in a property Firefox genuinely lacks.
    // Never redefine plugins / WebGL / permissions here -- those are native
    // objects, and touching them is both detectable and a source of page errors.
    if (!('chrome' in window)) {
        Object.defineProperty(window, 'chrome', { value: {}, configurable: true });
    }
})();
"""


def apply_stealth_to_context(context: BrowserContext, engine: str = "chrome"):
    """
    Inject anti-fingerprint masking scripts into all pages before load.

    `engine="camoufox"` selects the minimal Firefox payload: Camoufox already
    generates consistent native fingerprints, and the aggressive Chromium
    payload is both unnecessary there and a known trigger for the driver crash
    documented above.
    """
    if (engine or "").lower() == "camoufox":
        context.add_init_script(STEALTH_PAYLOAD_FOR_FIREFOX)
    else:
        context.add_init_script(STEALTH_JS_PAYLOAD)


def connect_fingerprint_browser(playwright: Playwright, cdp_endpoint: str) -> Browser:
    """
    Connect to an external anti-detect / fingerprint browser instance via CDP.
    Examples:
      - AdsPower: http://127.0.0.1:50325
      - BitBrowser: http://127.0.0.1:9222
      - Hubstudio: ws://127.0.0.1:9222/devtools/browser/...
    """
    ep = (cdp_endpoint or "").strip()
    if not ep:
        raise ValueError("CDP endpoint cannot be empty")
    low = ep.lower()
    if low.startswith(("http://", "https://", "ws://", "wss://")):
        normalized = ep
    elif ep.isdigit():
        normalized = f"http://127.0.0.1:{ep}"
    else:
        normalized = f"http://{ep}"
    return playwright.chromium.connect_over_cdp(normalized)
