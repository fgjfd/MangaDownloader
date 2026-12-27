# -*- coding: utf-8 -*-
"""Resolve and validate the configured Chrome/Edge browser executable."""
import os
import shutil
from pathlib import Path

from config import BROWSER_PATHS

_KNOWN_NAMES = {
    "edge": ("msedge.exe", "msedge"),
    "chrome": ("chrome.exe", "chrome", "google-chrome"),
}

# Chrome/Edge 常见安装位置（默认路径之外，兼容 32 位目录与仅当前用户安装）
_EXTRA_PATHS = {
    "chrome": (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
    ),
    "edge": (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe",
    ),
}


def _normalized(path):
    text = str(path or "").strip().strip('"')
    if not text:
        return ""
    try:
        return os.path.normcase(os.path.abspath(text))
    except (OSError, ValueError):
        return os.path.normcase(text)


def _kind_from_path(path):
    name = Path(str(path or "").strip().strip('"')).name.lower()
    if not name:
        return ""
    if "msedge" in name or name == "edge.exe":
        return "edge"
    if "chrome" in name or "chromium" in name:
        return "chrome"
    return ""


def _existing_file(path):
    if not path:
        return None
    try:
        return str(path) if Path(str(path)).is_file() else None
    except (OSError, ValueError):
        return None


def _which_browser(kind):
    for name in _KNOWN_NAMES.get(kind, ()):
        found = shutil.which(name)
        if found:
            return found
    return None


def _registry_browser(kind):
    """从注册表 App Paths 读取浏览器真实安装路径（Chrome 常不在 PATH 里）。"""
    try:
        import winreg
    except ImportError:
        return None
    name = "chrome.exe" if kind == "chrome" else "msedge.exe"
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(root, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\\" + name) as key:
                value, _kind = winreg.QueryValueEx(key, "")
        except OSError:
            continue
        path = _existing_file(str(value or "").strip().strip('"'))
        if path:
            return path
    return None


def _available_browser(kind):
    path = _existing_file(BROWSER_PATHS.get(kind))
    if path:
        return path
    for candidate in _EXTRA_PATHS.get(kind, ()):
        path = _existing_file(os.path.expandvars(candidate))
        if path:
            return path
    path = _registry_browser(kind)
    if path:
        return path
    return _existing_file(_which_browser(kind))


def resolve_browser(settings=None):
    """Resolve the browser path and return status/warnings for UI reminders.

    The configured path is used only when it exists and looks like Chrome/Edge.
    Otherwise the configured browser type, the other browser, and PATH are tried.
    """
    settings = settings if isinstance(settings, dict) else {}
    browser_type = str(settings.get("browser_type") or "edge").strip().lower()
    if browser_type not in ("edge", "chrome"):
        browser_type = "edge"
    configured_path = str(settings.get("browser_path") or "").strip().strip('"')
    default_path = str(BROWSER_PATHS.get(browser_type) or "")
    warnings = []
    if not configured_path:
        configured_path = default_path

    configured_exists = bool(_existing_file(configured_path))
    configured_kind = _kind_from_path(configured_path)
    using_default = bool(configured_path) and _normalized(configured_path) == _normalized(default_path)

    if configured_path and not configured_exists:
        warnings.append("配置的浏览器路径不存在：%s" % configured_path)
    elif configured_path and not configured_kind:
        warnings.append("配置的浏览器路径不是 Chrome 或 Edge：%s" % configured_path)
    elif configured_exists and configured_kind and configured_kind != browser_type:
        warnings.append("浏览器类型选择了 %s，但路径实际指向 %s，请确认。" % (
            "Edge" if browser_type == "edge" else "Chrome",
            "Edge" if configured_kind == "edge" else "Chrome"))
    elif configured_exists and configured_kind and not using_default:
        warnings.append("当前使用自定义浏览器路径：%s；请确认它指向 Chrome 或 Edge（推荐使用默认安装路径）。" % configured_path)

    resolved_path = None
    resolved_kind = ""
    resolved_from = None
    if configured_exists and configured_kind in ("edge", "chrome"):
        resolved_path = configured_path
        resolved_kind = configured_kind
        resolved_from = "configured"
    else:
        candidates = []
        for candidate_type in (browser_type, "edge" if browser_type == "chrome" else "chrome"):
            candidate = _available_browser(candidate_type)
            if candidate and _kind_from_path(candidate) in ("edge", "chrome") and _normalized(candidate) not in candidates:
                candidates.append(_normalized(candidate))
                resolved_path = candidate
                resolved_kind = _kind_from_path(candidate)
                break
        if resolved_path:
            resolved_from = "fallback"
            warnings.append("将自动改用已安装的 %s：%s" % (
                "Edge" if resolved_kind == "edge" else "Chrome", resolved_path))

    if not resolved_path:
        warnings.append("未检测到可用的 Chrome 或 Edge 浏览器，请安装 Chrome 或 Edge，或在设置中填写正确的浏览器路径。")

    available = {
        "edge": _available_browser("edge"),
        "chrome": _available_browser("chrome"),
    }
    is_custom = bool(configured_exists and configured_kind in ("edge", "chrome") and not using_default)
    status = {
        "ok": bool(resolved_path),
        "browser_type": browser_type,
        "configured_path": configured_path,
        "default_path": default_path,
        "using_default_path": using_default,
        "customized": is_custom,
        "configured_exists": configured_exists,
        "configured_kind": configured_kind,
        "resolved_path": resolved_path,
        "resolved_kind": resolved_kind,
        "resolved_from": resolved_from,
        "available": available,
        "warnings": warnings,
        "warning": "；".join(warnings),
    }
    return status


def resolve_browser_path(settings=None):
    """Return the best executable path, or the configured/default path as last resort."""
    status = resolve_browser(settings)
    if status.get("resolved_path"):
        return status["resolved_path"]
    return status.get("configured_path") or status.get("default_path") or ""
