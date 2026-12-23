"""Shared image URL filtering for chapter readers (ads, logos, lazy placeholders)."""

DEFAULT_BLOCKED_PARTS = (
    "placeholder", "blank.gif", "spacer", "logo", "avatar", "/ad/", "monotag",
    "data:image", "g-mh-lite", "g-mh-900", "18mh-900",
)


def is_placeholder_image(url, extra_blocked=()):
    lowered = str(url or "").lower()
    if not lowered.startswith(("http://", "https://")):
        return True
    blocked = tuple(extra_blocked) + DEFAULT_BLOCKED_PARTS
    return any(part in lowered for part in blocked)


def filter_chapter_images(urls, extra_blocked=()):
    result = []
    seen = set()
    for url in urls or []:
        value = str(url or "").strip()
        if not value or value in seen or is_placeholder_image(value, extra_blocked):
            continue
        seen.add(value)
        result.append(value)
    return result
