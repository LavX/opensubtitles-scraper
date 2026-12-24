"""Pure Python solver for Anubis proof-of-work challenges.

Anubis (github.com/TecharoHQ/anubis) protects websites with several
challenge types:

- "fast"/"slow": SHA-256 proof-of-work. Find a nonce where
  SHA256(randomData + str(nonce)) has N leading hex zeros.
- "preact": Single SHA-256 hash of randomData with a mandatory
  time delay (difficulty * 80ms server-side).
- "metarefresh": Simple redirect, no computation needed.

At difficulty 4 the PoW takes ~65,536 hashes, well under a second.
"""

import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import time
from typing import Optional, Tuple
from urllib.parse import urlencode, urljoin, urlparse, parse_qs

import requests

from ..utils.url_validator import validate_response_url, validate_target_url

logger = logging.getLogger(__name__)

# Safety bounds against malicious or runaway challenges
MAX_POW_DIFFICULTY = 6
MAX_POW_ITERATIONS = 5_000_000
MAX_POW_SECONDS = 15.0
MAX_SLEEP_SECONDS = 10.0

# Pattern to extract the challenge JSON from the HTML page
_CHALLENGE_PATTERN = re.compile(
    r'<script\s+id="anubis_challenge"[^>]*>\s*(.*?)\s*</script>',
    re.DOTALL,
)

# Pattern to detect metarefresh redirect
_META_REFRESH_PATTERN = re.compile(
    r'<meta\s+http-equiv=["\']refresh["\']\s+content=["\'](\d+);\s*url=([^"\']+)["\']',
    re.IGNORECASE,
)

# Optional explicit cookie cache path override (otherwise uses a private 0700 dir)
_COOKIE_CACHE_PATH: Optional[str] = os.environ.get("ANUBIS_COOKIE_CACHE") or None
_DEFAULT_CACHE_DIR: Optional[str] = None


def _resolve_cookie_cache_path() -> str:
    """Return the cookie cache file path inside a private 0700 directory."""
    global _DEFAULT_CACHE_DIR
    if _COOKIE_CACHE_PATH:
        return _COOKIE_CACHE_PATH
    if _DEFAULT_CACHE_DIR is None:
        base = os.environ.get("XDG_CACHE_HOME") or os.path.join(
            os.path.expanduser("~"), ".cache"
        )
        candidate = os.path.join(base, "opensubtitles-scraper")
        try:
            os.makedirs(candidate, mode=0o700, exist_ok=True)
            st = os.lstat(candidate)
            if (
                stat.S_ISDIR(st.st_mode)
                and not stat.S_ISLNK(st.st_mode)
                and (not hasattr(os, "getuid") or st.st_uid == os.getuid())
            ):
                os.chmod(candidate, 0o700)
                _DEFAULT_CACHE_DIR = candidate
        except OSError:
            pass
        if _DEFAULT_CACHE_DIR is None:
            _DEFAULT_CACHE_DIR = tempfile.mkdtemp(prefix="opensubtitles-scraper-anubis-")
            os.chmod(_DEFAULT_CACHE_DIR, 0o700)
    return os.path.join(_DEFAULT_CACHE_DIR, "anubis_cookies.json")


def _ensure_private_cache_dir(cache_path: str) -> str:
    """Verify the cache parent directory is a private, user-owned, non-symlink 0700 dir."""
    parent = os.path.dirname(os.path.abspath(cache_path))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    st = os.lstat(parent)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise PermissionError(f"Refusing non-directory cookie cache parent: {parent}")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise PermissionError(f"Refusing cookie cache directory not owned by current user: {parent}")
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o002:
        raise PermissionError(f"Refusing world-writable cookie cache directory: {parent}")
    if mode & 0o077:
        os.chmod(parent, 0o700)
    return parent


def _read_cookie_cache_file(cache_path: str) -> Optional[dict]:
    """Read the JSON cookie cache safely without following symlinks."""
    _ensure_private_cache_dir(cache_path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(cache_path, flags)
    except FileNotFoundError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError(f"Refusing non-regular cookie cache file: {cache_path}")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise PermissionError(f"Refusing cookie cache file not owned by current user: {cache_path}")
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            fd = -1
            data = json.load(f)
            return data if isinstance(data, dict) else None
    finally:
        if fd >= 0:
            os.close(fd)


def _write_cookie_cache_file(cache_path: str, cache: dict) -> None:
    """Atomically write the JSON cookie cache with 0600 permissions inside a 0700 dir."""
    parent = _ensure_private_cache_dir(cache_path)
    if os.path.islink(cache_path):
        raise PermissionError(f"Refusing symlink cookie cache target: {cache_path}")
    fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".anubis_cookies.")
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1
            json.dump(cache, f)
        os.replace(tmp_path, cache_path)
    except Exception:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def is_anubis_challenge(url: str, status_code: int = 0) -> bool:
    """Check if a URL or status code indicates an Anubis challenge."""
    return "/.within.website/" in url or (
        status_code in (307, 401, 403)
        and ".within.website" in url
    )


def extract_challenge(html: str) -> Optional[dict]:
    """Extract the Anubis challenge parameters from the HTML page.

    Handles all three challenge types: fast/slow (PoW), preact, metarefresh.
    Returns a dict with keys: id, randomData, difficulty, method
    or None if no challenge is found.
    """
    # Check for metarefresh first (simplest challenge)
    meta_match = _META_REFRESH_PATTERN.search(html)
    if meta_match and "/.within.website/" in meta_match.group(2):
        return {
            "method": "metarefresh",
            "redirect_url": meta_match.group(2),
            "delay": int(meta_match.group(1)),
            "id": None,
            "randomData": None,
            "difficulty": 0,
        }

    # Look for the challenge JSON (PoW and preact)
    match = _CHALLENGE_PATTERN.search(html)
    if not match:
        return None

    try:
        data = json.loads(match.group(1))
        if not isinstance(data, dict):
            return None
        challenge = data.get("challenge", {})
        if not isinstance(challenge, dict):
            return None
        method = challenge.get("method", "fast")
        raw_difficulty = challenge.get("difficulty", 4)
        if isinstance(raw_difficulty, bool) or not isinstance(raw_difficulty, int) or raw_difficulty < 0:
            logger.warning("Invalid Anubis challenge difficulty: %r", raw_difficulty)
            return None
        challenge_id = challenge["id"]
        random_data = challenge["randomData"]
        if not isinstance(challenge_id, str) or not isinstance(random_data, str):
            return None
        return {
            "id": challenge_id,
            "randomData": random_data,
            "difficulty": raw_difficulty,
            "method": method,
        }
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        logger.warning("Failed to parse Anubis challenge JSON: %s", e)
        return None


def solve_pow(
    random_data: str,
    difficulty: int,
    max_iterations: int = MAX_POW_ITERATIONS,
    max_seconds: float = MAX_POW_SECONDS,
) -> Tuple[int, str]:
    """Find a nonce where SHA256(randomData + str(nonce)) has N leading hex zeros.

    Enforces caps on difficulty, iteration count, and wall-clock time to prevent
    CPU DoS from malicious or runaway challenges.

    Returns (nonce, hash_hex).
    """
    if isinstance(difficulty, bool) or not isinstance(difficulty, int):
        raise ValueError(f"Invalid Anubis PoW difficulty: {difficulty!r}")
    if difficulty < 0 or difficulty > MAX_POW_DIFFICULTY:
        raise ValueError(
            f"Anubis PoW difficulty {difficulty} exceeds allowed range [0, {MAX_POW_DIFFICULTY}]"
        )
    if max_iterations <= 0:
        raise ValueError("max_iterations must be positive")
    if max_seconds <= 0:
        raise TimeoutError("Anubis PoW wall-clock deadline expired")

    prefix = "0" * difficulty
    deadline = time.monotonic() + max_seconds

    for nonce in range(max_iterations):
        if (nonce & 0x3FF) == 0 and time.monotonic() > deadline:
            raise TimeoutError(
                f"Anubis PoW exceeded wall-clock deadline ({max_seconds:.1f}s)"
            )
        payload = (random_data + str(nonce)).encode("utf-8")
        hash_hex = hashlib.sha256(payload).hexdigest()
        if hash_hex.startswith(prefix):
            return nonce, hash_hex

    raise TimeoutError(
        f"Anubis PoW exceeded iteration cap ({max_iterations})"
    )


def solve_preact(random_data: str, difficulty: int) -> Tuple[str, float]:
    """Solve a preact challenge: single SHA-256 hash with capped mandatory delay.

    Returns (hash_hex, delay_seconds).
    """
    if isinstance(difficulty, bool) or not isinstance(difficulty, int) or difficulty < 0:
        raise ValueError(f"Invalid Anubis preact difficulty: {difficulty!r}")
    hash_hex = hashlib.sha256(random_data.encode("utf-8")).hexdigest()
    # Server enforces difficulty * 80ms minimum, client uses 125ms, capped for safety
    delay = min(difficulty * 0.125, MAX_SLEEP_SECONDS)
    return hash_hex, delay


def _load_cached_cookies(domain: str) -> Optional[dict]:
    """Load cached Anubis cookies from disk if they exist and haven't expired."""
    try:
        cache_path = _resolve_cookie_cache_path()
        cache = _read_cookie_cache_file(cache_path)
        if not cache:
            return None
        entry = cache.get(domain)
        if not isinstance(entry, dict):
            return None
        # Cookies are valid for 7 days, check expiry
        if time.time() > entry.get("expires", 0):
            logger.info("Cached Anubis cookies for %s have expired", domain)
            return None
        logger.info("Loaded cached Anubis cookies for %s", domain)
        return entry.get("cookies")
    except Exception as e:
        logger.debug("Could not load Anubis cookie cache: %s", e)
        return None


def _save_cookies_to_cache(domain: str, cookies: dict) -> None:
    """Save Anubis cookies to disk for reuse across restarts."""
    try:
        cache_path = _resolve_cookie_cache_path()
        cache = _read_cookie_cache_file(cache_path) or {}
        cache[domain] = {
            "cookies": cookies,
            # Default cookie TTL is 7 days, we use 6 to be safe
            "expires": time.time() + 6 * 24 * 3600,
        }
        _write_cookie_cache_file(cache_path, cache)
        logger.debug("Saved Anubis cookies for %s to cache", domain)
    except Exception as e:
        logger.debug("Could not save Anubis cookie cache: %s", e)


def invalidate_cached_cookies(domain: str) -> None:
    """Remove cached Anubis cookies for a domain (called when cached cookies are stale)."""
    try:
        cache_path = _resolve_cookie_cache_path()
        cache = _read_cookie_cache_file(cache_path)
        if not cache:
            return
        if domain in cache:
            del cache[domain]
            _write_cookie_cache_file(cache_path, cache)
            logger.debug("Invalidated Anubis cookie cache for %s", domain)
    except Exception as e:
        logger.debug("Could not invalidate Anubis cookie cache: %s", e)


def solve_anubis_challenge(
    session: requests.Session,
    challenge_url: str,
    original_url: str,
    timeout: int = 30,
) -> Optional[dict]:
    """Solve an Anubis challenge and return the resulting cookies.

    Handles all challenge types: fast/slow PoW, preact, metarefresh.

    Args:
        session: requests.Session to use for HTTP calls
        challenge_url: the /.within.website/?redir=... URL
        original_url: the URL the user originally requested
        timeout: HTTP timeout in seconds

    Returns:
        dict of cookies if solved, None on failure
    """
    start = time.monotonic()

    # Extract the redirect target from the challenge URL
    parsed = urlparse(challenge_url)
    qs = parse_qs(parsed.query)
    redir = qs.get("redir", [parsed.path])[0]
    base = f"{parsed.scheme}://{parsed.netloc}"
    domain = parsed.netloc

    # Check cookie cache first
    cached = _load_cached_cookies(domain)
    if cached:
        return cached

    challenge_page_url = (
        challenge_url
        if challenge_url.startswith(("http://", "https://"))
        else urljoin(base + "/", challenge_url)
    )

    try:
        validate_target_url(challenge_page_url)

        # Fetch the challenge page HTML
        logger.info("Fetching Anubis challenge page: %s", challenge_page_url)
        resp = session.get(challenge_page_url, timeout=(10, timeout), allow_redirects=True)
        validate_response_url(resp)
        html = resp.text

        # Extract challenge parameters
        challenge = extract_challenge(html)
        if not challenge:
            logger.warning("Could not extract Anubis challenge from HTML (len=%d)", len(html))
            return None

        method = challenge["method"]
        logger.info(
            "Anubis challenge: method=%s, id=%s, difficulty=%d",
            method,
            challenge.get("id", "N/A"),
            challenge["difficulty"],
        )

        if method == "metarefresh":
            # Simple redirect: validate against allowlist before sleeping or fetching
            redirect_url = urljoin(challenge_page_url, challenge["redirect_url"])
            validate_target_url(redirect_url)
            delay = min(max(0.0, float(challenge.get("delay", 1))), MAX_SLEEP_SECONDS)
            logger.info("Metarefresh challenge, following redirect to: %s", redirect_url[:100])
            time.sleep(delay)
            meta_resp = session.get(redirect_url, timeout=(10, timeout), allow_redirects=True)
            validate_response_url(meta_resp)

        elif method == "preact":
            # Single hash with capped mandatory delay
            hash_hex, delay = solve_preact(challenge["randomData"], challenge["difficulty"])
            delay = min(max(0.0, delay), MAX_SLEEP_SECONDS)
            logger.info("Preact challenge: hash=%s..., waiting %.1fs", hash_hex[:16], delay)
            time.sleep(delay)

            # Submit via pass-challenge with 'result' param (preact format)
            elapsed_ms = int((time.monotonic() - start) * 1000)
            pass_url = (
                f"{base}/.within.website/x/cmd/anubis/api/pass-challenge?"
                + urlencode({
                    "id": challenge["id"],
                    "result": hash_hex,
                    "redir": redir,
                    "elapsedTime": str(elapsed_ms),
                })
            )
            validate_target_url(pass_url)
            logger.info("Submitting preact solution")
            solve_resp = session.get(pass_url, timeout=(10, timeout), allow_redirects=False)
            if solve_resp.cookies:
                session.cookies.update(solve_resp.cookies)

        else:
            # PoW challenge (fast/slow) with bounded difficulty, iterations, and deadline
            solve_start = time.monotonic()
            pow_budget = min(MAX_POW_SECONDS, max(1.0, float(timeout)))
            nonce, hash_hex = solve_pow(
                challenge["randomData"],
                challenge["difficulty"],
                max_seconds=pow_budget,
            )
            solve_time = time.monotonic() - solve_start

            logger.info(
                "Anubis PoW solved: nonce=%d, hash=%s..., took %.3fs",
                nonce, hash_hex[:16], solve_time,
            )

            # Submit the solution
            elapsed_ms = int((time.monotonic() - start) * 1000)
            pass_url = (
                f"{base}/.within.website/x/cmd/anubis/api/pass-challenge?"
                + urlencode({
                    "id": challenge["id"],
                    "response": hash_hex,
                    "nonce": str(nonce),
                    "redir": redir,
                    "elapsedTime": str(elapsed_ms),
                })
            )
            validate_target_url(pass_url)

            logger.info("Submitting Anubis solution to: %s", pass_url[:120])
            # Don't follow redirects: the auth cookie is set on the 302
            # response itself. Following to the origin may hit Cloudflare
            # which could interfere with cookie collection.
            solve_resp = session.get(pass_url, timeout=(10, timeout), allow_redirects=False)
            # Manually update session cookies from the Set-Cookie headers
            if solve_resp.cookies:
                session.cookies.update(solve_resp.cookies)

        # Collect cookies
        cookies = {}
        for cookie in session.cookies:
            if "anubis" in cookie.name.lower() or cookie.name == "PHPSESSID":
                cookies[cookie.name] = cookie.value

        if cookies:
            logger.info(
                "Anubis solved successfully in %.1fs, got %d cookies: %s",
                time.monotonic() - start,
                len(cookies),
                list(cookies.keys()),
            )
            _save_cookies_to_cache(domain, cookies)
            return cookies
        else:
            logger.warning(
                "Anubis solution submitted but no auth cookies received"
            )
            return None

    except Exception as e:
        logger.error("Anubis solver failed: %s", e)
        return None

