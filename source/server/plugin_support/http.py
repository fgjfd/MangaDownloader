"""Small HTTP fetch adapters shared by plugins (keeps requests/retry policy injectable)."""
import json


def fetch_html_text(ctx, url, mode="http", timeout=20, wait_xpath=None, scroll_times=0):
    """Fetch a URL through the plugin context and always return text."""
    fetch = getattr(ctx, "fetch_html", None)
    if not callable(fetch):
        raise RuntimeError("plugin context does not support fetch_html")
    content = fetch(url, mode=mode, wait_xpath=wait_xpath, scroll_times=scroll_times, timeout=timeout)
    if isinstance(content, bytes):
        return content.decode("utf-8", errors="replace")
    return str(content or "")


def fetch_json(ctx, url, mode="http", timeout=20):
    """Fetch a JSON endpoint through the plugin context."""
    text = fetch_html_text(ctx, url, mode=mode, timeout=timeout)
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None
