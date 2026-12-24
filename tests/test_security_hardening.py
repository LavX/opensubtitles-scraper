"""Security and guardrail regression tests for opensubtitles-scraper."""

import json
import os
import stat
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from requests import Response
from starlette.testclient import TestClient

from src.core import anubis_solver
from src.core.anubis_solver import (
    MAX_POW_DIFFICULTY,
    MAX_SLEEP_SECONDS,
    solve_anubis_challenge,
    solve_pow,
    solve_preact,
)
from src.core.session_manager import SessionManager
from src.utils.url_validator import validate_response_url


# ---------------------------------------------------------------------------
# Anubis PoW, sleep, SSRF, and cookie cache hardening
# ---------------------------------------------------------------------------

class TestAnubisHardening:
    def test_solve_pow_succeeds_within_bounds(self):
        nonce, digest = solve_pow("seed", 1, max_iterations=10_000, max_seconds=5.0)
        assert nonce >= 0
        assert digest.startswith("0")

    @pytest.mark.parametrize("bad_difficulty", [-1, MAX_POW_DIFFICULTY + 1, 64, True, False, "4"])
    def test_solve_pow_rejects_out_of_bounds_difficulty(self, bad_difficulty):
        with pytest.raises(ValueError):
            solve_pow("seed", bad_difficulty)

    def test_solve_pow_enforces_iteration_cap(self):
        with pytest.raises(TimeoutError, match="iteration cap"):
            solve_pow("seed", 5, max_iterations=10, max_seconds=10.0)

    def test_solve_pow_enforces_wall_clock_deadline(self):
        with pytest.raises(TimeoutError, match="deadline"):
            solve_pow("seed", 6, max_iterations=10_000_000, max_seconds=0.0)

    def test_solve_preact_caps_delay(self):
        digest, delay = solve_preact("seed", 100_000)
        assert len(digest) == 64
        assert delay == MAX_SLEEP_SECONDS

    def test_solve_preact_rejects_negative_or_bool_difficulty(self):
        with pytest.raises(ValueError):
            solve_preact("seed", -1)
        with pytest.raises(ValueError):
            solve_preact("seed", True)

    def test_metarefresh_blocks_ssrf_before_sleep_or_fetch(self, tmp_path):
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir(mode=0o700)
        session = MagicMock()
        challenge_resp = Response()
        challenge_resp.status_code = 200
        challenge_resp.url = "https://www.opensubtitles.org/.within.website/?redir=/en/search"
        challenge_resp._content = (
            b'<meta http-equiv="refresh" content="999; url=http://169.254.169.254/.within.website/latest/meta-data">'
        )
        session.get.return_value = challenge_resp
        session.cookies = []

        with patch.object(anubis_solver, "_COOKIE_CACHE_PATH", str(cache_dir / "cookies.json")), \
             patch.object(anubis_solver.time, "sleep") as mock_sleep:
            result = solve_anubis_challenge(
                session,
                "https://www.opensubtitles.org/.within.website/?redir=/en/search",
                "https://www.opensubtitles.org/en/search",
            )

        assert result is None
        assert session.get.call_count == 1
        mock_sleep.assert_not_called()

    def test_metarefresh_caps_sleep_delay_for_allowed_host(self, tmp_path):
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir(mode=0o700)

        session = MagicMock()
        challenge_resp = Response()
        challenge_resp.status_code = 200
        challenge_resp.url = "https://www.opensubtitles.org/.within.website/?redir=/en/search"
        challenge_resp._content = (
            b'<meta http-equiv="refresh" content="99999; url=https://www.opensubtitles.org/.within.website/pass">'
        )
        follow_resp = Response()
        follow_resp.status_code = 200
        follow_resp.url = "https://www.opensubtitles.org/en/search"
        follow_resp._content = b"ok"

        session.get.side_effect = [challenge_resp, follow_resp]
        session.cookies = [SimpleNamespace(name="anubis-auth", value="tok123")]

        with patch.object(anubis_solver, "_COOKIE_CACHE_PATH", str(cache_dir / "cookies.json")), \
             patch.object(anubis_solver.time, "sleep") as mock_sleep:
            result = solve_anubis_challenge(
                session,
                "https://www.opensubtitles.org/.within.website/?redir=/en/search",
                "https://www.opensubtitles.org/en/search",
            )

        assert result == {"anubis-auth": "tok123"}
        mock_sleep.assert_called_once_with(MAX_SLEEP_SECONDS)

    def test_metarefresh_rejects_disallowed_redirect_destination(self, tmp_path):
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir(mode=0o700)

        session = MagicMock()
        challenge_resp = Response()
        challenge_resp.status_code = 200
        challenge_resp.url = "https://www.opensubtitles.org/.within.website/?redir=/en/search"
        challenge_resp._content = (
            b'<meta http-equiv="refresh" content="0; url=https://www.opensubtitles.org/.within.website/pass">'
        )
        evil_follow_resp = Response()
        evil_follow_resp.status_code = 200
        evil_follow_resp.url = "http://127.0.0.1:8080/internal"
        evil_follow_resp._content = b"secret"

        session.get.side_effect = [challenge_resp, evil_follow_resp]
        session.cookies = [SimpleNamespace(name="anubis-auth", value="tok123")]

        with patch.object(anubis_solver, "_COOKIE_CACHE_PATH", str(cache_dir / "cookies.json")), \
             patch.object(anubis_solver.time, "sleep"):
            result = solve_anubis_challenge(
                session,
                "https://www.opensubtitles.org/.within.website/?redir=/en/search",
                "https://www.opensubtitles.org/en/search",
            )

        assert result is None

    def test_cookie_cache_uses_private_0700_dir_and_0600_file(self, tmp_path):
        xdg_dir = tmp_path / "xdg-cache"
        with patch.dict(os.environ, {"XDG_CACHE_HOME": str(xdg_dir)}, clear=False), \
             patch.object(anubis_solver, "_COOKIE_CACHE_PATH", None), \
             patch.object(anubis_solver, "_DEFAULT_CACHE_DIR", None):
            cache_path = anubis_solver._resolve_cookie_cache_path()
            assert cache_path != "/tmp/anubis_cookies.json"
            anubis_solver._save_cookies_to_cache("www.opensubtitles.org", {"anubis": "abc"})
            loaded = anubis_solver._load_cached_cookies("www.opensubtitles.org")

        assert loaded == {"anubis": "abc"}
        parent_mode = stat.S_IMODE(os.stat(os.path.dirname(cache_path)).st_mode)
        file_mode = stat.S_IMODE(os.stat(cache_path).st_mode)
        assert parent_mode == 0o700
        assert file_mode == 0o600

    def test_cookie_cache_refuses_symlink_target(self, tmp_path):
        private_dir = tmp_path / "private"
        private_dir.mkdir(mode=0o700)
        victim = tmp_path / "victim.json"
        victim.write_text('{"www.opensubtitles.org": {"cookies": {"anubis": "pwned"}, "expires": 9999999999}}')
        symlink_cache = private_dir / "anubis_cookies.json"
        symlink_cache.symlink_to(victim)

        with patch.object(anubis_solver, "_COOKIE_CACHE_PATH", str(symlink_cache)):
            assert anubis_solver._load_cached_cookies("www.opensubtitles.org") is None
            anubis_solver._save_cookies_to_cache("www.opensubtitles.org", {"anubis": "new"})

        # Victim file must remain untouched
        assert json.loads(victim.read_text())["www.opensubtitles.org"]["cookies"]["anubis"] == "pwned"

    def test_cookie_cache_refuses_world_writable_tmp_dir(self):
        with patch.object(anubis_solver, "_COOKIE_CACHE_PATH", "/tmp/anubis_cookies.json"):
            with pytest.raises(PermissionError):
                anubis_solver._ensure_private_cache_dir("/tmp/anubis_cookies.json")


# ---------------------------------------------------------------------------
# SessionManager host allowlist scoping and redirect validation
# ---------------------------------------------------------------------------

class TestSessionManagerSsrfAndRedirects:
    def _make_sm(self):
        sm = SessionManager()
        sm.last_request_time = 0
        sm.min_request_interval = 0
        sm._rate_limit_per_minute = 9999
        return sm

    def test_make_request_rejects_localhost_despite_flaresolverr_default(self):
        sm = self._make_sm()
        assert "localhost" in sm._flaresolverr_extra_hosts
        with pytest.raises(ValueError, match="URL host not allowed"):
            sm.make_request("GET", "http://localhost:8191/v1")
        with pytest.raises(ValueError, match="URL host not allowed"):
            sm.make_request("GET", "http://localhost:6767/api/system/status")

    def test_make_request_rejects_off_allowlist_redirect_response(self):
        sm = self._make_sm()
        evil_resp = Response()
        evil_resp.status_code = 200
        evil_resp.url = "https://evil.example.com/steal"
        evil_resp._content = b"evil"
        evil_resp.close = MagicMock()

        with patch.object(sm, "_is_cloudflare_active", return_value=False), \
             patch.object(sm, "get_session") as mock_session:
            mock_session.return_value.request.return_value = evil_resp
            with pytest.raises(ValueError, match="URL host not allowed"):
                sm.make_request("GET", "https://www.opensubtitles.org/en/search")

        evil_resp.close.assert_called_once()

    def test_validate_response_url_checks_redirect_history(self):
        hop = Response()
        hop.status_code = 302
        hop.url = "http://127.0.0.1:9000/internal"

        final = Response()
        final.status_code = 200
        final.url = "https://www.opensubtitles.org/en/search"
        final.history = [hop]

        with pytest.raises(ValueError, match="URL host not allowed"):
            validate_response_url(final)

    def test_preflight_rejects_off_allowlist_redirect(self):
        sm = self._make_sm()
        sm._flaresolverr_cookies = []
        evil_head = Response()
        evil_head.status_code = 200
        evil_head.url = "http://169.254.169.254/latest/meta-data/"
        with patch("requests.head", return_value=evil_head):
            with pytest.raises(ValueError, match="URL host not allowed"):
                sm._is_cloudflare_active("https://www.opensubtitles.org/en/search")


# ---------------------------------------------------------------------------
# Routes: subtitle_id validation and real request_limit wall-clock timeout
# ---------------------------------------------------------------------------

class TestRoutesHardening:
    @pytest.fixture
    def mock_scraper(self):
        scraper = MagicMock()
        scraper.search_movies.return_value = []
        scraper.download_subtitle.return_value = {
            "filename": "sub.srt",
            "content": "1\n00:00:01,000 --> 00:00:02,000\nHi\n",
            "size": 31,
            "encoding": "utf-8",
        }
        return scraper

    @pytest.fixture
    def client(self, mock_scraper):
        import main as main_mod
        import src.api.routes as routes_mod

        app = main_mod.app
        app.dependency_overrides[routes_mod.get_scraper] = lambda: mock_scraper
        with patch.object(main_mod, "get_scraper", return_value=mock_scraper):
            yield TestClient(app)
        app.dependency_overrides.clear()

    @pytest.mark.parametrize(
        "bad_id",
        [
            "../admin",
            "123/../../etc/passwd",
            "123?redirect=evil",
            "123#frag",
            "@evil.com/123",
            "abc",
            True,
            ["123"],
            "1" * 21,
        ],
    )
    def test_bazarr_download_rejects_invalid_subtitle_id(self, client, mock_scraper, bad_id):
        resp = client.post("/download", json={"subtitle_id": bad_id})
        assert resp.status_code == 400
        assert "invalid subtitle_id" in resp.json()["detail"].lower()
        mock_scraper.download_subtitle.assert_not_called()

    def test_bazarr_download_accepts_numeric_int_subtitle_id(self, client, mock_scraper):
        resp = client.post("/download", json={"subtitle_id": 123456})
        assert resp.status_code == 200
        mock_scraper.download_subtitle.assert_called_once()
        sub_info = mock_scraper.download_subtitle.call_args[0][0]
        assert sub_info.subtitle_id == "123456"
        assert sub_info.download_url == "https://www.opensubtitles.org/en/subtitles/123456"

    def test_download_subtitle_model_rejects_non_numeric_subtitle_id(self, client, mock_scraper):
        resp = client.post(
            "/api/v1/download/subtitle",
            json={
                "subtitle_id": "../123",
                "download_url": "https://www.opensubtitles.org/en/subtitles/123",
            },
        )
        assert resp.status_code == 422
        mock_scraper.download_subtitle.assert_not_called()

    def test_request_limit_enforces_deadline_returns_504_and_releases_semaphore(
        self, client, mock_scraper
    ):
        import src.api.routes as routes_mod

        release_hung = threading.Event()
        hung_started = threading.Event()

        def hung_search(*args, **kwargs):
            hung_started.set()
            release_hung.wait(timeout=5.0)
            return []

        mock_scraper.search_movies.side_effect = hung_search

        original_sem = routes_mod._request_semaphore
        routes_mod._request_semaphore = threading.BoundedSemaphore(1)
        try:
            with patch.object(routes_mod, "MAX_REQUEST_DURATION", 0.1), \
                 patch.object(routes_mod, "REQUEST_QUEUE_TIMEOUT", 0.2):
                start = time.monotonic()
                resp = client.post("/api/v1/search/movies", json={"query": "hang"})
                elapsed = time.monotonic() - start

                assert hung_started.is_set()
                assert resp.status_code == 504
                assert "Retry-After" in resp.headers
                assert elapsed < 2.0

                # Semaphore slot must have been released so the next request succeeds
                mock_scraper.search_movies.side_effect = None
                mock_scraper.search_movies.return_value = []
                resp2 = client.post("/api/v1/search/movies", json={"query": "fast"})
                assert resp2.status_code == 200
        finally:
            release_hung.set()
            time.sleep(0.05)
            routes_mod._request_semaphore = original_sem
