"""Launch the BUFF login profile with bundled Chromium or the HTTPS default."""

import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

from app.state import log


BUFF_PROFILE_DIR = Path(__file__).resolve().parents[2] / "config" / "playwright_buff"


def _windows_https_handler() -> str:
    import ctypes

    # Ask Windows for the executable, never run a registered command line.
    assocf_is_protocol = 0x1000
    assocstr_executable = 2
    buffer = ctypes.create_unicode_buffer(32768)
    size = ctypes.c_ulong(len(buffer))
    result = ctypes.windll.shlwapi.AssocQueryStringW(
        assocf_is_protocol, assocstr_executable, "https", None, buffer, ctypes.byref(size)
    )
    return buffer.value if result == 0 else ""


def _default_chromium_executable() -> Optional[str]:
    """Only pass known Chromium browsers to Playwright's Chromium driver."""
    try:
        if sys.platform == "win32":
            path = Path(_windows_https_handler())
            if path.name.lower() not in {"chrome.exe", "msedge.exe", "brave.exe", "vivaldi.exe"}:
                return None
        elif sys.platform == "darwin":
            lookup = (
                'ObjC.import("AppKit"); '
                'const url = $.NSURL.URLWithString("https://buff.163.com/"); '
                '$.NSWorkspace.sharedWorkspace.URLForApplicationToOpenURL(url).path.js'
            )
            bundle = subprocess.check_output(
                ["/usr/bin/osascript", "-l", "JavaScript", "-e", lookup],
                text=True, timeout=3, stderr=subprocess.DEVNULL,
            ).strip()
            name = Path(bundle).stem
            if name not in {"Google Chrome", "Microsoft Edge", "Chromium", "Brave Browser", "Vivaldi"}:
                return None
            path = Path(bundle) / "Contents" / "MacOS" / name
        elif sys.platform.startswith("linux"):
            desktop = subprocess.check_output(
                ["xdg-settings", "get", "default-web-browser"],
                text=True, timeout=3, stderr=subprocess.DEVNULL,
            ).strip()
            name = desktop.removesuffix(".desktop")
            if name not in {
                "google-chrome", "microsoft-edge", "chromium", "chromium-browser",
                "brave-browser", "vivaldi-stable",
            }:
                return None
            return shutil.which(name)
        else:
            return None
        return str(path) if path.is_absolute() and path.is_file() else None
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None


def missing_browser_executable(exc: Exception) -> bool:
    message = str(exc).lower()
    return (
        isinstance(exc, FileNotFoundError)
        or "executable doesn't exist" in message
        or "playwright install" in message
    )


def launch_buff_context(playwright, profile_dir: Path, *, headless: bool, user_agent: str = ""):
    options = {
        "headless": headless,
        "chromium_sandbox": True,
        # Match the direct connection used by the authenticated BUFF client.
        "args": ["--no-proxy-server"],
    }
    if user_agent:
        options["user_agent"] = user_agent
    launch = playwright.chromium.launch_persistent_context
    try:
        return launch(str(profile_dir), **options)
    except Exception as exc:
        if not missing_browser_executable(exc):
            raise
        executable = _default_chromium_executable()
        if not executable:
            raise

    log(f"BUFF 登录使用系统默认浏览器 {Path(executable).name} 和应用专用目录", "info", category="auth")
    return launch(str(profile_dir), executable_path=executable, **options)
