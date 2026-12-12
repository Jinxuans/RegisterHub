"""
Launch Camoufox with a freshly drawn, unpinned random fingerprint.

Why this exists
---------------
core/runner.py pins the identity it launches on purpose: ``os="windows"``, a
fixed locale/timezone, and a compact 1280x860 window, so that an adapter run is
reproducible and the spoofed platform stays the one the adapter was tested
against.

Sometimes the opposite is wanted: open a browser whose identity was *not*
pinned and let Camoufox's fpgen draw everything (OS, platform, screen, GPU,
fonts, voices, canvas). This tool does exactly that, then reads the identity
back **from the page** -- what a site actually sees, not what was requested --
and leaves the window open for manual work.

``os`` defaults to "random", which is Camoufox's own default of drawing from
Windows/macOS/Linux, so two launches in a row normally differ. The browser
window itself stays a compact 1280x860 (a screen-sized window would blanket the
operator's desktop); that does not constrain the spoofed screen.

Usage
-----
    python tools/launch_camoufox.py
    python tools/launch_camoufox.py --url https://abrahamjuliot.github.io/creepjs/
    python tools/launch_camoufox.py --os macos --proxy http://127.0.0.1:8080
    python tools/launch_camoufox.py --headless            # print the draw, then exit
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path
from typing import Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Identity probe: read from the page, so the report shows what a site sees
# rather than what the launcher asked for.
PROBE_JS = """
() => {
  const gl = document.createElement('canvas').getContext('webgl');
  const dbg = gl && gl.getExtension('WEBGL_debug_renderer_info');
  const gpu = (gl && dbg)
    ? gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL) + ' / ' + gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL)
    : 'n/a';
  return {
    userAgent: navigator.userAgent,
    platform: navigator.platform,
    oscpu: navigator.oscpu,
    languages: (navigator.languages || []).join(','),
    hardwareConcurrency: navigator.hardwareConcurrency,
    deviceMemory: navigator.deviceMemory,
    screen: `${screen.width}x${screen.height} (avail ${screen.availWidth}x${screen.availHeight}, depth ${screen.colorDepth})`,
    window: `${window.outerWidth}x${window.outerHeight} (inner ${window.innerWidth}x${window.innerHeight})`,
    devicePixelRatio: window.devicePixelRatio,
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    webdriver: navigator.webdriver,
    gpu: gpu,
  };
}
"""


def parse_window(spec: str):
    """Turn "1280x860" into (1280, 860); "random" means let Camoufox draw it."""
    if not spec or spec.lower() == "random":
        return None
    try:
        width, height = spec.lower().split("x", 1)
        return (int(width), int(height))
    except ValueError:
        raise SystemExit(f"invalid --window {spec!r}; expected WIDTHxHEIGHT or 'random'")


def _browser_exe(root: Path) -> Path:
    """The launcher binary inside an installed Camoufox build directory."""
    for name in ("camoufox.exe", "camoufox"):
        candidate = root / name
        if candidate.exists():
            return candidate
    raise SystemExit(f"no camoufox executable found under {root}")


def resolve_executable(override: Optional[str]) -> Tuple[Optional[str], str]:
    """Decide which browser binary to launch, and explain the choice.

    A release of this library is pinned to the one browser build it was tested
    against (camoufox/browser-pin.json) and refuses to start when that build has
    not been fetched -- even on a machine that has another build sitting in the
    cache. Re-downloading ~1.3 GB is not the point here, so fall back to the
    newest installed build through CAMOUFOX_EXECUTABLE_PATH, which names a
    binary directly and skips the pin. Say so, because an unpaired build is not
    what the library was verified against.
    """
    if override:
        return override, f"using --browser-exe {override}"

    env_path = os.environ.get("CAMOUFOX_EXECUTABLE_PATH", "").strip()
    if env_path:
        return env_path, "using CAMOUFOX_EXECUTABLE_PATH from the environment"

    try:
        from camoufox.browser_pin import effective_pin, matches
        from camoufox.multiversion import list_installed
    except Exception:
        return None, "camoufox build lookup unavailable; letting the library pick"

    installed = list_installed()
    if not installed:
        return None, "no Camoufox build installed; the library will fetch the paired build"

    pin = effective_pin()
    if pin is None:  # the operator picked a build explicitly in `camoufox set`
        return None, "an explicit build is selected in the camoufox config"

    paired = [
        iv
        for iv in installed
        if matches(pin, iv.repo_name, iv.version.version or "", iv.version.build)
    ]
    if paired:
        return None, f"paired build {pin.spec} installed"

    newest = installed[0]
    return str(_browser_exe(newest.path)), (
        f"paired build {pin.spec} is not installed; reusing installed "
        f"{newest.repo_name}/{newest.version.full_string} instead "
        "(`python -m camoufox fetch` installs the paired build)"
    )


def driver_patch_status() -> str:
    """Report whether the Firefox `pageError` driver guard is in place.

    An unpatched driver dies on the first uncaught page error (see
    tools/patch_firefox_pageerror.py), which looks like a random connection
    drop. Say so at launch instead of letting the window vanish for no reason.
    """
    try:
        from patch_firefox_pageerror import driver_bundle, status
    except Exception:
        return "unknown"
    try:
        return status(driver_bundle())
    except Exception:
        return "unknown"


def report(identity: dict) -> None:
    width = max(len(key) for key in identity)
    print("\n[identity] as seen by the page:")
    for key, value in identity.items():
        print(f"  {key.ljust(width)} : {value}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Launch Camoufox with a random fingerprint.")
    parser.add_argument("--url", default="about:blank", help="page to open (default: about:blank)")
    parser.add_argument(
        "--os",
        default="random",
        choices=["random", "windows", "macos", "linux"],
        help="OS the fingerprint claims (default: random -- Camoufox draws from all three)",
    )
    parser.add_argument("--proxy", default=None, help="proxy server, e.g. http://host:port")
    parser.add_argument("--geoip", action="store_true", help="align timezone/locale with the exit IP")
    parser.add_argument("--window", default="1280x860", help="browser window size WxH, or 'random'")
    parser.add_argument("--headless", action="store_true", help="run headless, print the draw, then exit")
    parser.add_argument("--browser-exe", default=None, help="launch this Camoufox binary instead of the cached build")
    args = parser.parse_args()

    if driver_patch_status() != "patched":
        print(
            "[warn] Firefox driver is unpatched: a page error can kill this session. "
            "Run `python tools/patch_firefox_pageerror.py`.",
            file=sys.stderr,
        )

    executable, why = resolve_executable(args.browser_exe)
    if executable:
        # Read by camoufox.utils.launch_options(); naming a binary bypasses the pin.
        os.environ["CAMOUFOX_EXECUTABLE_PATH"] = executable
    print(f"[*] Browser: {why}")

    from camoufox.sync_api import Camoufox

    launch = {
        "headless": args.headless,
        "os": None if args.os == "random" else args.os,
        "humanize": True,
    }
    if args.window:
        launch["window"] = parse_window(args.window)
    if args.proxy:
        launch["proxy"] = {"server": args.proxy}
    if args.geoip:
        launch["geoip"] = True

    mode = f"os={args.os}" + ("+geoip" if args.geoip else "")
    print(f"[*] Launching Camoufox with an unpinned random fingerprint ({mode})...")

    with Camoufox(**launch) as browser:
        # no_viewport keeps the page's reported window honest to the real one;
        # Camoufox otherwise has to spoof a viewport it cannot actually size.
        context = browser.new_context(no_viewport=True)
        try:
            page = context.new_page()
            page.goto(args.url, wait_until="domcontentloaded")
            report(page.evaluate(PROBE_JS))

            if args.headless:
                return 0

            # Stay alive until the window is closed by hand (Ctrl+C also works):
            # closing this process would close the browser with it.
            print("\n[*] Browser left open. Close the window (or press Ctrl+C) to exit.")
            while browser.is_connected():
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        finally:
            try:
                context.close()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
