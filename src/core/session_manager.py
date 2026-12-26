"""Session manager for cloudscraper integration"""

import logging
import os
import time
import threading
from collections import deque
from typing import Optional, Dict, Any
import cloudscraper
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from requests.exceptions import RequestException, Timeout, ConnectionError

from urllib.parse import urlparse as _urlparse

from .anubis_solver import is_anubis_challenge, invalidate_cached_cookies, solve_anubis_challenge

from ..utils.exceptions import CloudflareError, ScrapingError, ServiceUnavailableError
from ..utils.url_validator import validate_response_url, validate_target_url

logger = logging.getLogger(__name__)


# --- Configurable via environment variables (.env) ---
MAX_POOL_CONNECTIONS = int(os.environ.get("SCRAPER_MAX_POOL_CONNECTIONS", "5"))
MAX_POOL_SIZE = int(os.environ.get("SCRAPER_MAX_POOL_SIZE", "3"))
MAX_RETRIES = int(os.environ.get("SCRAPER_MAX_RETRIES", "2"))
RETRY_BACKOFF_FACTOR = float(os.environ.get("SCRAPER_RETRY_BACKOFF_FACTOR", "2"))
MAX_CONCURRENT_REQUESTS = int(os.environ.get("SCRAPER_MAX_CONCURRENT_REQUESTS", "2"))
REQUEST_TIMEOUT = int(os.environ.get("SCRAPER_REQUEST_TIMEOUT", "30"))
MIN_REQUEST_INTERVAL = float(os.environ.get("SCRAPER_MIN_REQUEST_INTERVAL", "1.0"))
RATE_LIMIT_PER_MINUTE = int(os.environ.get("SCRAPER_RATE_LIMIT_PER_MINUTE", "60"))
MAX_REQUESTS_BEFORE_CLEANUP = int(os.environ.get("SCRAPER_MAX_REQUESTS_BEFORE_CLEANUP", "20"))


class SessionManager:
    """Manages cloudscraper sessions for OpenSubtitles.org"""

    def __init__(self, timeout: int = REQUEST_TIMEOUT):
        self.timeout = timeout
        self.session: Optional[cloudscraper.CloudScraper] = None
        self.base_url = "https://www.opensubtitles.org"
        self.last_request_time = 0
        self.min_request_interval = MIN_REQUEST_INTERVAL
        self.request_count = 0
        self.max_requests_before_cleanup = MAX_REQUESTS_BEFORE_CLEANUP
        self._lock = threading.Lock()
        self._request_semaphore = threading.Semaphore(MAX_CONCURRENT_REQUESTS)
        # FlareSolverr configuration
        self.flaresolverr_url = os.environ.get("FLARESOLVERR_URL", "http://localhost:8191/v1")
        self.flaresolverr_timeout = int(os.environ.get("FLARESOLVERR_TIMEOUT", "60"))
        self._flaresolverr_cookies = []
        self._flaresolverr_user_agent = None
        # Sliding window for per-minute rate limiting
        self._request_timestamps: deque = deque()
        self._rate_limit_per_minute = RATE_LIMIT_PER_MINUTE
        # Dedicated locks for thread-safety (NOT reusing self._lock to avoid deadlocks)
        self._rate_limit_lock = threading.Lock()
        self._flaresolverr_solve_lock = threading.Lock()
        self._flaresolverr_solving = False
        self._flaresolverr_solve_done = threading.Event()
        self._flaresolverr_active_solve: Optional[Dict[str, Any]] = None
        self._flaresolverr_wait_timeout = 90
        # Pre-compute FlareSolverr host for URL allowlist validation
        _parsed_fs = _urlparse(self.flaresolverr_url) if self.flaresolverr_url else None
        self._flaresolverr_extra_hosts = (
            frozenset({_parsed_fs.hostname}) if _parsed_fs and _parsed_fs.hostname else frozenset()
        )

        logger.info(
            "SessionManager config: min_interval=%.1fs, rate_limit=%d/min, "
            "max_retries=%d, backoff=%.1f, max_concurrent=%d, timeout=%ds",
            self.min_request_interval, self._rate_limit_per_minute,
            MAX_RETRIES, RETRY_BACKOFF_FACTOR, MAX_CONCURRENT_REQUESTS, self.timeout,
        )

    def _create_session(self) -> cloudscraper.CloudScraper:
        """Create a new cloudscraper session with connection pool limits"""
        try:
            session = cloudscraper.create_scraper(
                browser={
                    'browser': 'chrome',
                    'platform': 'windows',
                    'mobile': False
                },
                delay=10,
                debug=False
            )

            retry_strategy = Retry(
                total=MAX_RETRIES,
                backoff_factor=RETRY_BACKOFF_FACTOR,
                status_forcelist=[429, 500, 502, 503, 504],
                allowed_methods=["HEAD", "GET", "OPTIONS"],
                raise_on_status=False
            )

            http_adapter = HTTPAdapter(
                pool_connections=MAX_POOL_CONNECTIONS,
                pool_maxsize=MAX_POOL_SIZE,
                max_retries=retry_strategy,
                pool_block=True
            )
            https_adapter = cloudscraper.CipherSuiteAdapter(
                cipherSuite=session.cipherSuite,
                ecdhCurve=session.ecdhCurve,
                server_hostname=session.server_hostname,
                source_address=session.source_address,
                ssl_context=session.ssl_context,
                pool_connections=MAX_POOL_CONNECTIONS,
                pool_maxsize=MAX_POOL_SIZE,
                max_retries=retry_strategy,
                pool_block=True
            )

            old_http_adapter = session.adapters.get("http://")
            old_https_adapter = session.adapters.get("https://")
            session.mount("http://", http_adapter)
            session.mount("https://", https_adapter)
            if old_http_adapter is not None:
                old_http_adapter.close()
            if old_https_adapter is not None:
                old_https_adapter.close()

            session.verify = True
            session.timeout = self.timeout

            session.headers.update({
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
                'Accept-Language': 'en-US,en;q=0.5',
                'Accept-Encoding': 'gzip, deflate',
                'DNT': '1',
                'Connection': 'keep-alive',
                'Upgrade-Insecure-Requests': '1',
                'Sec-Fetch-Dest': 'document',
                'Sec-Fetch-Mode': 'navigate',
                'Sec-Fetch-Site': 'none',
                'Cache-Control': 'max-age=0',
            })

            logger.info(
                "Created cloudscraper session with pool_connections=%d, "
                "pool_maxsize=%d, pool_block=True",
                MAX_POOL_CONNECTIONS, MAX_POOL_SIZE,
            )
            return session

        except Exception as e:
            logger.error(f"Failed to create cloudscraper session: {e}")
            raise CloudflareError(f"Could not create session: {e}")

    def get_session(self) -> cloudscraper.CloudScraper:
        """Get or create a cloudscraper session (thread-safe)"""
        with self._lock:
            if self.session is None:
                self.session = self._create_session()
                self.request_count = 0
                logger.info("Created new cloudscraper session")

                # Re-inject stored FlareSolverr cookies if we have them
                if self._flaresolverr_cookies:
                    self._inject_flaresolverr_cookies(
                        self._flaresolverr_cookies,
                        self._flaresolverr_user_agent or "",
                    )

            return self.session

    def _wait_for_rate_limit(self):
        """Wait if necessary to respect both per-second and per-minute rate limits"""
        # --- Per-second throttle ---
        with self._rate_limit_lock:
            current_time = time.time()
            time_since_last = current_time - self.last_request_time
            per_second_sleep = max(0, self.min_request_interval - time_since_last)

        if per_second_sleep > 0:
            logger.debug(f"Per-second rate limit: sleeping for {per_second_sleep:.2f}s")
            time.sleep(per_second_sleep)

        # --- Per-minute sliding window ---
        with self._rate_limit_lock:
            now = time.time()
            window_start = now - 60.0
            while self._request_timestamps and self._request_timestamps[0] < window_start:
                self._request_timestamps.popleft()

            per_minute_sleep = 0
            if len(self._request_timestamps) >= self._rate_limit_per_minute:
                oldest = self._request_timestamps[0]
                per_minute_sleep = max(0, oldest + 60.0 - now)

        if per_minute_sleep > 0:
            logger.info(
                "Per-minute rate limit (%d/%d): sleeping for %.2fs",
                len(self._request_timestamps), self._rate_limit_per_minute, per_minute_sleep,
            )
            time.sleep(per_minute_sleep)

        # --- Record this request ---
        with self._rate_limit_lock:
            # Re-evict after potential sleep
            now = time.time()
            window_start = now - 60.0
            while self._request_timestamps and self._request_timestamps[0] < window_start:
                self._request_timestamps.popleft()
            self._request_timestamps.append(now)
            self.last_request_time = now

    def _maybe_cleanup_connections(self):
        """Periodically cleanup idle connections to prevent resource leaks"""
        self.request_count += 1

        if self.request_count >= self.max_requests_before_cleanup:
            logger.info(f"Cleaning up connections after {self.request_count} requests")
            self._cleanup_idle_connections()
            self.request_count = 0

    def _cleanup_idle_connections(self):
        """Close idle connections in the pool"""
        with self._lock:
            if self.session:
                try:
                    for adapter in self.session.adapters.values():
                        if hasattr(adapter, 'poolmanager') and adapter.poolmanager:
                            adapter.poolmanager.clear()
                    logger.debug("Cleared idle connection pools")
                except Exception as e:
                    logger.warning(f"Error cleaning up connections: {e}")

    def _is_cloudflare_challenge(self, response) -> bool:
        """Detect if a response is a Cloudflare challenge page."""
        if response is None:
            return False

        # cf-ray header must be present to confirm Cloudflare is involved
        if "cf-ray" not in response.headers:
            return False

        # Status 403 or 503 with cf-ray is a challenge
        if response.status_code in (403, 503):
            return True

        # Status 200 but body contains challenge markers
        try:
            body = response.text[:2000]  # Only check beginning
        except Exception:
            return False

        challenge_markers = [
            "Just a moment",
            "challenge-platform",
            "cf-spinner",
            "cf_chl_opt",
        ]
        return any(marker in body for marker in challenge_markers)

    def _solve_anubis(self, original_url: str, challenge_url: str):
        """Solve an Anubis PoW challenge and retry the original request."""
        import requests as plain_requests
        from urllib.parse import urlparse

        validate_target_url(original_url)
        validate_target_url(challenge_url)

        # Use a plain requests session (not cloudscraper) for the Anubis flow
        anubis_session = plain_requests.Session()
        anubis_session.headers.update({
            "User-Agent": (
                self._flaresolverr_user_agent
                or "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
        })

        # Copy any existing cookies (e.g. cf_clearance from Cloudflare)
        for cookie in self.session.cookies:
            anubis_session.cookies.set(cookie.name, cookie.value, domain=cookie.domain)

        session = self.get_session()
        domain = urlparse(challenge_url).netloc

        for attempt in range(2):
            if attempt == 1:
                logger.warning(
                    "Cached Anubis cookies rejected by server for %s, re-solving fresh", domain
                )
                invalidate_cached_cookies(domain)

            cookies = solve_anubis_challenge(
                anubis_session, challenge_url, original_url, timeout=self.timeout,
            )
            if not cookies:
                raise CloudflareError(
                    f"Anubis challenge at {challenge_url} could not be solved"
                )

            for name, value in cookies.items():
                session.cookies.set(name, value)
                self.session.cookies.set(name, value)
            logger.info("Injected %d Anubis cookies into session", len(cookies))

            resp = session.request("GET", original_url, timeout=(10, min(self.timeout, 15)))
            try:
                validate_response_url(resp)
            except ValueError:
                try:
                    resp.close()
                except Exception:
                    pass
                raise
            if not is_anubis_challenge(resp.url, resp.status_code):
                resp.raise_for_status()
                return resp

        raise CloudflareError(
            f"Anubis challenge persists after fresh solve (redirected to {resp.url})"
        )

    def _is_cloudflare_active(self, url: str) -> bool:
        """Quick pre-flight check: is Cloudflare blocking this URL?

        Uses plain requests (not cloudscraper) with a short timeout
        to avoid hanging. Only checks once — if we already have
        FlareSolverr cookies injected, skip the check.
        """
        # If we already have FlareSolverr cookies, check if they're still valid
        if self._flaresolverr_cookies:
            now = time.time()
            if all(c.get("expiry", now + 1) > now for c in self._flaresolverr_cookies):
                return False
            # Cookies expired — clear them and re-check
            logger.info("FlareSolverr cookies expired, re-running pre-flight check")
            self._flaresolverr_cookies = []
            self._flaresolverr_user_agent = None

        # If we already have Anubis cookies in the session, skip pre-flight
        if hasattr(self, 'session') and self.session:
            anubis_cookies = [c for c in self.session.cookies if "anubis" in c.name.lower()]
            if anubis_cookies:
                return False

        import requests as plain_requests
        try:
            resp = plain_requests.head(url, timeout=(5, 5), allow_redirects=True)
            validate_response_url(resp)
            # Anubis redirects to /.within.website/ with a 307 or 401.
            # Don't treat as Cloudflare: we handle Anubis separately in make_request.
            if is_anubis_challenge(resp.url, resp.status_code):
                logger.info("Anubis detected via pre-flight for %s, will solve inline", url)
                return False  # Let make_request handle it
            return self._is_cloudflare_challenge(resp)
        except ValueError:
            raise
        except Exception:
            # If we can't even reach the site, let the normal flow handle it
            return False

    def _solve_with_flaresolverr(self, url: str) -> dict:
        """Use FlareSolverr to solve a Cloudflare challenge.

        Returns dict with keys: html, url, status, cookies, user_agent.
        """
        import requests as plain_requests

        validate_target_url(
            self.flaresolverr_url,
            extra_allowed_hosts=self._flaresolverr_extra_hosts,
        )

        try:
            logger.info(f"Calling FlareSolverr for: {url}")
            resp = plain_requests.post(
                self.flaresolverr_url,
                json={
                    "cmd": "request.get",
                    "url": url,
                    "maxTimeout": self.flaresolverr_timeout * 1000,
                },
                timeout=(10, self.flaresolverr_timeout + 10),
            )
            validate_response_url(resp, extra_allowed_hosts=self._flaresolverr_extra_hosts)
            resp.raise_for_status()
            data = resp.json()
        except ValueError:
            raise
        except Exception as e:
            raise CloudflareError(
                f"FlareSolverr unreachable at {self.flaresolverr_url}: {e}. "
                "Ensure FlareSolverr is running (docker run -p 8191:8191 ghcr.io/flaresolverr/flaresolverr:latest)"
            )

        if data.get("status") != "ok":
            msg = data.get("message", "Unknown error")
            raise CloudflareError(f"FlareSolverr failed: {msg}")

        solution = data.get("solution")
        if not solution:
            raise CloudflareError("FlareSolverr returned ok status but no solution data")

        logger.info("FlareSolverr solved challenge successfully")
        return {
            "html": solution.get("response", ""),
            "url": solution.get("url", url),
            "status": solution.get("status", 200),
            "cookies": solution.get("cookies", []),
            "user_agent": solution.get("userAgent", ""),
        }

    def _inject_flaresolverr_cookies(self, cookies: list, user_agent: str):
        """Inject FlareSolverr cookies into the current session and store for reuse."""
        self._flaresolverr_cookies = cookies
        self._flaresolverr_user_agent = user_agent

        session = self.session
        if session is None:
            return

        for cookie in cookies:
            session.cookies.set(
                cookie["name"],
                cookie["value"],
                domain=cookie.get("domain", ""),
            )

        if user_agent:
            session.headers["User-Agent"] = user_agent

        logger.info(f"Injected {len(cookies)} FlareSolverr cookies into session")

    def _create_response_from_html(self, html: str, url: str, status_code: int):
        """Create a requests.Response from FlareSolverr HTML."""
        import requests as plain_requests

        resp = plain_requests.Response()
        resp.status_code = status_code
        resp.url = url
        resp.headers["Content-Type"] = "text/html; charset=utf-8"
        resp.encoding = "utf-8"
        resp._content = html.encode("utf-8")
        return resp

    def _start_flaresolverr_solve_locked(self, url: str) -> Dict[str, Any]:
        """Register a new in-flight FlareSolverr solve. Caller must hold _flaresolverr_solve_lock."""
        active_solve: Dict[str, Any] = {
            "event": threading.Event(),
            "requested_url": url,
            "result": None,
        }
        self._flaresolverr_active_solve = active_solve
        self._flaresolverr_solving = True
        self._flaresolverr_solve_done.clear()
        return active_solve

    def _try_request_with_injected_cookies(self, url: str):
        """Fetch url using the session's current cookies.

        Returns the Response if the request succeeds without hitting a
        Cloudflare challenge, or None if cookies did not clear the challenge.
        """
        session = self.get_session()
        try:
            resp = session.request("GET", url, timeout=(10, min(self.timeout, 15)))
            try:
                validate_response_url(resp)
            except ValueError:
                try:
                    resp.close()
                except Exception:
                    pass
                raise
            if not self._is_cloudflare_challenge(resp):
                resp.raise_for_status()
                return resp
            try:
                resp.close()
            except Exception:
                pass
        except ValueError:
            raise
        except Exception as e:
            logger.debug("Direct request with FlareSolverr cookies failed for %s: %s", url, e)
        return None

    def _execute_flaresolverr_solve(self, url: str, active_solve: Dict[str, Any]):
        """Run FlareSolverr while owning active_solve, publish result, and wake waiters."""
        try:
            result = self._solve_with_flaresolverr(url)
            self._inject_flaresolverr_cookies(result["cookies"], result["user_agent"])
            with self._flaresolverr_solve_lock:
                active_solve["result"] = result
            resp = self._create_response_from_html(
                result["html"], result["url"], result["status"]
            )
            validate_response_url(resp)
            resp.raise_for_status()
            return resp
        finally:
            with self._flaresolverr_solve_lock:
                if self._flaresolverr_active_solve is active_solve:
                    self._flaresolverr_active_solve = None
                    self._flaresolverr_solving = False
                active_solve["event"].set()
                self._flaresolverr_solve_done.set()

    def _fallback_to_flaresolverr(self, url: str):
        """Solve a Cloudflare challenge via FlareSolverr and return the response."""
        active_solve = None
        in_flight = None
        cookies_exist = False
        with self._flaresolverr_solve_lock:
            if self._flaresolverr_active_solve is not None:
                # Another thread is already solving; wait outside the lock
                in_flight = self._flaresolverr_active_solve
            elif self._flaresolverr_cookies:
                # Cookies already available from a previous solve
                cookies_exist = True
            else:
                active_solve = self._start_flaresolverr_solve_locked(url)

        # Try reusing existing cookies outside the lock to avoid blocking
        if cookies_exist:
            logger.info("Another thread already solved the challenge, reusing cookies")
            resp = self._try_request_with_injected_cookies(url)
            if resp is not None:
                return resp
            with self._flaresolverr_solve_lock:
                if self._flaresolverr_active_solve is not None:
                    in_flight = self._flaresolverr_active_solve
                else:
                    active_solve = self._start_flaresolverr_solve_locked(url)

        if in_flight is not None:
            completed = in_flight["event"].wait(timeout=self._flaresolverr_wait_timeout)
            if not completed:
                raise CloudflareError(
                    f"Timed out waiting for in-flight FlareSolverr solve for {url}"
                )

            with self._flaresolverr_solve_lock:
                cached = in_flight["result"]
                solved_requested_url = in_flight["requested_url"]

            if cached is not None and solved_requested_url == url:
                logger.info("Reusing FlareSolverr result from another thread's solve")
                resp = self._create_response_from_html(
                    cached["html"], cached.get("url", url), cached.get("status", 200)
                )
                resp.raise_for_status()
                return resp

            # Another thread solved a different URL (or its solve failed).
            # If cookies were injected, fetch our own URL with the session.
            if cached is not None:
                logger.info(
                    "Another thread solved %s; fetching %s with injected cookies",
                    solved_requested_url,
                    url,
                )
                resp = self._try_request_with_injected_cookies(url)
                if resp is not None:
                    return resp

            # Cookies did not clear the challenge for our URL (or the earlier
            # solve failed). Wait if another solve started in the meantime, then
            # solve for our own URL.
            deadline = time.monotonic() + self._flaresolverr_wait_timeout
            while True:
                with self._flaresolverr_solve_lock:
                    if self._flaresolverr_active_solve is None:
                        active_solve = self._start_flaresolverr_solve_locked(url)
                        break
                    next_in_flight = self._flaresolverr_active_solve

                remaining = deadline - time.monotonic()
                if remaining <= 0 or not next_in_flight["event"].wait(timeout=remaining):
                    raise CloudflareError(
                        f"Timed out waiting for in-flight FlareSolverr solve for {url}"
                    )

                with self._flaresolverr_solve_lock:
                    next_cached = next_in_flight["result"]
                    next_requested_url = next_in_flight["requested_url"]

                if next_cached is not None and next_requested_url == url:
                    logger.info("Reusing FlareSolverr result from another thread's solve")
                    resp = self._create_response_from_html(
                        next_cached["html"],
                        next_cached.get("url", url),
                        next_cached.get("status", 200),
                    )
                    resp.raise_for_status()
                    return resp

        return self._execute_flaresolverr_solve(url, active_solve)

    def make_request(self, method: str, url: str, **kwargs) -> cloudscraper.requests.Response:
        """Make a request with Cloudflare challenge fallback via FlareSolverr."""
        acquired = self._request_semaphore.acquire(timeout=60)
        if not acquired:
            raise ScrapingError("Request timeout: too many concurrent requests")

        response = None
        try:
            validate_target_url(url)

            self._wait_for_rate_limit()

            # Pre-flight: quick check with plain requests to detect Cloudflare
            # before calling cloudscraper (which hangs on challenges)
            if self._is_cloudflare_active(url):
                logger.warning(f"Cloudflare active for {url}, going straight to FlareSolverr")
                return self._fallback_to_flaresolverr(url)

            session = self.get_session()

            # Use (connect, read) tuple to prevent TCP-level hangs
            if "timeout" not in kwargs:
                kwargs["timeout"] = (10, min(self.timeout, 15))

            logger.debug(f"Making {method.upper()} request to: {url}")

            try:
                response = session.request(method, url, **kwargs)
            except Timeout:
                # Timeout likely means cloudscraper is stuck on a challenge
                logger.warning(f"Request timed out for {url}, trying FlareSolverr")
                return self._fallback_to_flaresolverr(url)

            try:
                validate_response_url(response)
            except ValueError:
                try:
                    response.close()
                except Exception:
                    pass
                raise

            self._maybe_cleanup_connections()

            # Check for Cloudflare challenge
            if self._is_cloudflare_challenge(response):
                logger.warning("Cloudflare challenge detected, trying FlareSolverr")
                try:
                    response.close()
                except Exception:
                    pass
                return self._fallback_to_flaresolverr(url)

            # Detect Anubis PoW challenge (redirect to /.within.website/)
            if response.url and is_anubis_challenge(response.url, response.status_code):
                logger.info("Anubis challenge detected at %s, solving PoW...", response.url)
                try:
                    response.close()
                except Exception:
                    pass
                return self._solve_anubis(url, response.url)

            # Detect stale-cookie redirects (e.g. /en/msg-dmca) that indicate
            # the session is no longer valid and needs a fresh FlareSolverr solve.
            if response.url and response.url != url:
                final_path = response.url.rsplit("/", 1)[-1] if "/" in response.url else ""
                if final_path.startswith("msg-"):
                    logger.warning(
                        "Redirected to error page %s (stale cookies?), re-solving via FlareSolverr",
                        response.url,
                    )
                    try:
                        response.close()
                    except Exception:
                        pass
                    # Invalidate cached cookies so FlareSolverr runs fresh
                    self._flaresolverr_cookies = []
                    self._flaresolverr_user_agent = None
                    return self._fallback_to_flaresolverr(url)

            response.raise_for_status()
            logger.debug(f"Request successful: {response.status_code}")
            return response

        except (CloudflareError, ScrapingError, ServiceUnavailableError):
            raise
        except ConnectionError as e:
            logger.error(f"Connection error: {e}")
            self._cleanup_on_error()
            raise ServiceUnavailableError(f"Connection error: {e}")
        except RequestException as e:
            if response:
                try:
                    response.close()
                except Exception:
                    pass
            if hasattr(e, "response") and e.response is not None:
                try:
                    e.response.close()
                except Exception:
                    pass
                status_code = e.response.status_code
                if status_code == 403:
                    raise CloudflareError("Access forbidden - Cloudflare protection active")
                elif status_code == 503:
                    raise ServiceUnavailableError("OpenSubtitles.org is temporarily unavailable")
                else:
                    raise ScrapingError(f"HTTP error {status_code}: {e}")
            else:
                raise ScrapingError(f"Request error: {e}")
        finally:
            self._request_semaphore.release()

    def _cleanup_on_error(self):
        """Cleanup connections when an error occurs"""
        try:
            self._cleanup_idle_connections()
        except Exception as e:
            logger.warning(f"Error during cleanup on error: {e}")

    def get(self, url: str, **kwargs) -> cloudscraper.requests.Response:
        """Make a GET request"""
        return self.make_request('GET', url, **kwargs)

    def post(self, url: str, **kwargs) -> cloudscraper.requests.Response:
        """Make a POST request"""
        return self.make_request('POST', url, **kwargs)

    def close(self):
        """Close the session and release all resources"""
        with self._lock:
            if self.session:
                try:
                    for adapter in self.session.adapters.values():
                        if hasattr(adapter, 'poolmanager') and adapter.poolmanager:
                            try:
                                adapter.poolmanager.clear()
                            except Exception as e:
                                logger.debug(f"Error clearing pool manager: {e}")
                        if hasattr(adapter, 'close'):
                            try:
                                adapter.close()
                            except Exception as e:
                                logger.debug(f"Error closing adapter: {e}")

                    try:
                        self.session.close()
                    except Exception as e:
                        logger.debug(f"Error closing session: {e}")

                except Exception as e:
                    logger.warning(f"Error closing session: {e}")
                finally:
                    self.session = None
                    self.request_count = 0
                    logger.info("Closed cloudscraper session and released resources")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

