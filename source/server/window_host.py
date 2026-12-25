"""Desktop hosts for the local web application."""
import ctypes
import os
import shutil
import subprocess
import sys
from pathlib import Path

from config import BROWSER_PATHS
from server import paths


_SIZES = {
    "large": (1280, 860, (1024, 700)),
    "medium": (960, 720, (1024, 700)),
    "small": (780, 600, (780, 600)),
}


def _webview_import():
    try:
        import webview
    except ImportError:
        return None
    return webview


def _windows_major():
    if sys.platform != "win32":
        return 0
    return int(sys.getwindowsversion().major)


def choose_host(mode, config=None, platform_version=None, webview_available=None):
    """Select a desktop host, falling back from unavailable WebView2."""
    selected = mode or "auto"
    if selected == "server":
        return "server"
    if selected == "app":
        return "app"
    available = _webview_import() is not None if webview_available is None else bool(webview_available)
    version = platform_version if platform_version is not None else (_windows_major(),)
    major = version[0] if isinstance(version, tuple) else int(getattr(version, "major", 0))
    if selected == "webview":
        return "webview" if available else "app"
    if selected == "auto" and major >= 10 and available:
        return "webview"
    return "app"


class PywebviewHost:
    """Run the application inside pywebview when it is installed."""

    def __init__(self, runtime, config, data_dir, webview_module=None):
        self.runtime = runtime
        self.config = config or {}
        self.data_dir = Path(data_dir)
        self.webview = webview_module

    def run(self):
        webview = self.webview or _webview_import()
        if webview is None:
            raise RuntimeError("pywebview is not installed; use --host app or --host server")
        width, height, minimum = _SIZES.get(self.config.get("window_size", "large"), _SIZES["large"])

        stopped = [False]

        def stop_runtime():
            if not stopped[0]:
                stopped[0] = True
                self.runtime.stop()

        def on_closed():
            stop_runtime()

        window = webview.create_window(
            "通用漫画下载器", self.runtime.url_with_token, width=width, height=height,
            min_size=minimum, maximized=True, background_color="#F6F1E8",
        )
        window.events.closed += on_closed
        icon_path = paths.resource_dir() / "assets" / "icon.ico"
        if not icon_path.is_file():
            icon_path = paths.app_dir() / "assets" / "icon.ico"
        try:
            webview.start(gui="edgechromium", private_mode=False,
                          storage_path=str(self.data_dir / "webview"),
                          icon=str(icon_path) if icon_path.is_file() else None)
        finally:
            stop_runtime()
        return 0


def _default_message_box(*args):
    if sys.platform == "win32":
        ctypes.windll.user32.MessageBoxW(*args)


class BrowserAppHost:
    """Open the local URL with Edge or Chrome application mode."""

    def __init__(self, runtime, config, data_dir, popen=None, browser_finder=None, message_box=None):
        self.runtime = runtime
        self.config = config or {}
        self.data_dir = Path(data_dir)
        self.popen = popen or subprocess.Popen
        self.browser_finder = browser_finder or self._find_browser
        self.message_box = message_box or _default_message_box

    @staticmethod
    def _find_browser(config):
        from server.browser_status import resolve_browser_path
        resolved = resolve_browser_path(config)
        if resolved and Path(resolved).is_file():
            return str(resolved)
        configured = config.get("browser_path")
        if configured and Path(configured).is_file():
            return str(configured)
        browser_type = config.get("browser_type", "edge")
        candidates = [BROWSER_PATHS.get(browser_type), BROWSER_PATHS.get("edge"), BROWSER_PATHS.get("chrome")]
        for candidate in candidates:
            if candidate and Path(candidate).is_file():
                return candidate
        for name in ("msedge.exe", "chrome.exe", "msedge", "google-chrome", "chrome"):
            found = shutil.which(name)
            if found:
                return found
        return None

    def run(self):
        executable = self.browser_finder(self.config)
        if not executable:
            self.message_box(None, "未找到 Edge/Chrome，请安装浏览器后重试。", "通用漫画下载器", 0x10)
            return 2
        width, height, _minimum = _SIZES.get(self.config.get("window_size", "large"), _SIZES["large"])
        profile = self.data_dir / "browser_app_profile"
        args = [
            executable, "--app=" + self.runtime.url_with_token,
            "--user-data-dir=" + str(profile), "--no-first-run", "--no-default-browser-check",
            "--start-maximized", "--window-size={},{}".format(width, height),
        ]
        process = self.popen(args)
        try:
            process.wait()
        finally:
            self.runtime.stop()
        return 0


def run_with_host(runtime, host_mode, config, data_dir):
    """Start a runtime, run the selected host, and always stop it."""
    runtime.start()
    try:
        selected = choose_host(host_mode, config=config)
        if selected == "server":
            runtime.serve_forever()
            return 0
        if selected == "webview":
            return PywebviewHost(runtime, config, data_dir).run()
        return BrowserAppHost(runtime, config, data_dir).run()
    finally:
        runtime.stop()
