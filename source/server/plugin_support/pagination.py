"""URL pagination helpers for plugins whose sites ignore unsupported page params."""
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def with_page_param(url, page, param="page"):
    """Append or replace a page query parameter while preserving other query args."""
    parts = urlsplit(str(url or ""))
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
             if key != param]
    query.append((param, str(max(1, int(page or 1)))))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def same_chapter_page(candidate, page_root):
    """Return True when candidate is a numeric page of the same chapter root."""
    import re
    if not candidate or not page_root:
        return False
    return bool(re.match(r'^' + re.escape(str(page_root)) + r'(?:_\d+)?\.html$', str(candidate)))
