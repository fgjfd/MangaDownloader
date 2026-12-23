"""Safe identifiers and URL helpers shared by API boundaries."""
import base64
import binascii
import re
from urllib.parse import urljoin, urlparse

REF_RE = re.compile(r"^[A-Za-z0-9_-]{1,160}$")


def encode_ref(url_or_id: str) -> str:
    """Encode a UTF-8 URL or identifier as unpadded URL-safe base64."""
    if not isinstance(url_or_id, str) or not url_or_id:
        raise ValueError("reference must be a non-empty string")
    encoded = base64.urlsafe_b64encode(url_or_id.encode("utf-8")).decode("ascii").rstrip("=")
    if not REF_RE.fullmatch(encoded):
        raise ValueError("reference is too long")
    return encoded


def decode_ref(ref: str) -> str:
    """Decode an encoded reference, rejecting malformed or unsafe tokens."""
    if not isinstance(ref, str) or REF_RE.fullmatch(ref) is None:
        raise ValueError("invalid reference")
    try:
        return base64.urlsafe_b64decode((ref + "=" * (-len(ref) % 4)).encode("ascii")).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise ValueError("invalid reference") from exc


def normalize_url(base: str, href: str) -> str:
    """Resolve a link and allow only HTTP(S) URLs."""
    if not isinstance(href, str) or not href.strip():
        raise ValueError("URL must be non-empty")
    candidate = urljoin(base, href.strip())
    scheme = urlparse(candidate).scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError("only HTTP(S) URLs are allowed")
    return candidate
