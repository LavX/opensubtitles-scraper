"""URL allowlist validation to prevent SSRF attacks."""

from urllib.parse import urlparse

ALLOWED_HOSTS = frozenset({
    "www.opensubtitles.org", "opensubtitles.org",
    "dl.opensubtitles.org",
    "www.imdb.com", "imdb.com",
})


def validate_target_url(url: str, extra_allowed_hosts: frozenset = frozenset()) -> None:
    """Raise ValueError if url is not in the allowlist."""
    if not isinstance(url, str) or not url:
        raise ValueError("URL must be a non-empty string")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme}")
    hostname = parsed.hostname.lower() if parsed.hostname else None
    all_allowed = ALLOWED_HOSTS | frozenset(h.lower() for h in extra_allowed_hosts if h)
    if not hostname or hostname not in all_allowed:
        raise ValueError(f"URL host not allowed: {parsed.hostname}")


def validate_response_url(response, extra_allowed_hosts=frozenset()) -> None:
    """Validate that a response URL and any redirect hops are still in the allowlist."""
    history = getattr(response, "history", None)
    if isinstance(history, (list, tuple)):
        for hop in history:
            hop_url = getattr(hop, "url", None)
            if isinstance(hop_url, str) and hop_url:
                validate_target_url(hop_url, extra_allowed_hosts)
    url = getattr(response, "url", None)
    if isinstance(url, str) and url:
        validate_target_url(url, extra_allowed_hosts)
