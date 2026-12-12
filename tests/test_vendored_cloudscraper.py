"""Tests for the vendored cloudscraper copy in vendor/cloudscraper.

main.py puts vendor/ first on sys.path, so the vendored copy is the one that runs
in production. CI installs vendor/cloudscraper-3.0.0.zip instead, which means a
plain ``import cloudscraper`` here would test the zip, not the vendored code.
Load the vendored package explicitly under its own module name.
"""

import datetime
import importlib.util
import ipaddress
import ssl
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from src.core import session_manager as session_manager_module
from src.core.session_manager import (
    MAX_POOL_CONNECTIONS,
    MAX_POOL_SIZE,
    MAX_RETRIES,
    RETRY_BACKOFF_FACTOR,
    SessionManager,
)

VENDOR_DIR = Path(__file__).resolve().parent.parent / "vendor" / "cloudscraper"
MODULE_NAME = "_vendored_cloudscraper"


def _load_vendored_cloudscraper():
    if MODULE_NAME in sys.modules:
        return sys.modules[MODULE_NAME]
    spec = importlib.util.spec_from_file_location(
        MODULE_NAME,
        VENDOR_DIR / "__init__.py",
        submodule_search_locations=[str(VENDOR_DIR)],
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


def _write_localhost_self_signed_cert(directory: Path) -> tuple[Path, Path]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.IPv4Address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = directory / "cert.pem"
    key_path = directory / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


class TestTlsCipherRotation:
    def setup_method(self):
        self.cloudscraper = _load_vendored_cloudscraper()
        assert Path(self.cloudscraper.__file__).resolve().parent == VENDOR_DIR

    def _assert_session_manager_adapter_settings(self, adapter, expected_backoff=RETRY_BACKOFF_FACTOR):
        assert isinstance(adapter, self.cloudscraper.CipherSuiteAdapter)
        retry = adapter.max_retries
        assert retry.total == MAX_RETRIES
        assert retry.backoff_factor == expected_backoff
        assert set(retry.status_forcelist) == {429, 500, 502, 503, 504}
        assert set(retry.allowed_methods) == {"HEAD", "GET", "OPTIONS"}
        assert retry.raise_on_status is False
        assert adapter._pool_connections == MAX_POOL_CONNECTIONS
        assert adapter._pool_maxsize == MAX_POOL_SIZE
        assert adapter._pool_block is True
        assert adapter.poolmanager.connection_pool_kw["maxsize"] == MAX_POOL_SIZE
        assert adapter.poolmanager.connection_pool_kw["block"] is True

    def test_rotation_closes_replaced_adapter(self):
        """The replaced HTTPS adapter must be closed, or its pooled keep-alive
        sockets stay open for the life of the process."""
        scraper = self.cloudscraper.create_scraper(min_request_interval=0)
        old_adapter = scraper.adapters["https://"]
        # Creating a pool does not open a connection, so this stays offline.
        old_adapter.poolmanager.connection_from_url("https://www.opensubtitles.org/")
        assert len(old_adapter.poolmanager.pools) == 1

        scraper._rotate_tls_cipher_suite()

        new_adapter = scraper.adapters["https://"]
        assert new_adapter is not old_adapter
        assert isinstance(new_adapter, self.cloudscraper.CipherSuiteAdapter)
        assert len(old_adapter.poolmanager.pools) == 0

    def test_rotation_keeps_new_adapter_usable(self):
        scraper = self.cloudscraper.create_scraper(min_request_interval=0)
        scraper._rotate_tls_cipher_suite()
        new_adapter = scraper.adapters["https://"]

        new_adapter.poolmanager.connection_from_url("https://www.opensubtitles.org/")
        assert len(new_adapter.poolmanager.pools) == 1
        assert new_adapter.ssl_context.get_ciphers()

    def test_rotation_preserves_retry_and_pool_settings_across_rotations(self):
        """Rotating TLS ciphers must preserve Retry and pool settings on https://
        while closing every replaced adapter and applying the rotated suite."""
        with patch.object(session_manager_module, "cloudscraper", self.cloudscraper):
            sm = SessionManager()
            session = sm._create_session()

        try:
            http_adapter = session.adapters["http://"]
            https_adapter = session.adapters["https://"]
            assert http_adapter is not https_adapter
            self._assert_session_manager_adapter_settings(https_adapter)

            seen_ciphers = {session.cipherSuite}
            for _ in range(5):
                old_adapter = session.adapters["https://"]
                old_cipher = session.cipherSuite
                old_adapter.poolmanager.connection_from_url("https://www.opensubtitles.org/")
                assert len(old_adapter.poolmanager.pools) == 1

                session._rotate_tls_cipher_suite()

                new_adapter = session.adapters["https://"]
                assert new_adapter is not old_adapter
                assert len(old_adapter.poolmanager.pools) == 0
                assert session.cipherSuite != old_cipher
                assert new_adapter.cipherSuite == session.cipherSuite
                assert new_adapter.ssl_context.get_ciphers()
                seen_ciphers.add(session.cipherSuite)

                self._assert_session_manager_adapter_settings(new_adapter)
                # Rotating https:// must leave the http:// adapter intact
                assert session.adapters["http://"] is http_adapter

            assert len(seen_ciphers) >= 5
        finally:
            session.close()

    def test_rotated_https_adapter_retries_503_from_local_stub_server(self, tmp_path):
        """End-to-end verification that the rotated HTTPS adapter retries 503
        responses according to SessionManager's Retry configuration."""
        cert_path, key_path = _write_localhost_self_signed_cert(tmp_path)
        attempts = []

        class Stub503Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                attempts.append(self.path)
                if len(attempts) <= MAX_RETRIES:
                    self.send_response(503)
                    self.send_header("Content-Type", "text/plain")
                    self.end_headers()
                    self.wfile.write(b"temporarily unavailable")
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.end_headers()
                    self.wfile.write(b"recovered-after-503")

            def log_message(self, format, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Stub503Handler)
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.load_cert_chain(str(cert_path), str(key_path))
        server.socket = ssl_ctx.wrap_socket(server.socket, server_side=True)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            with patch.object(session_manager_module, "cloudscraper", self.cloudscraper), \
                 patch.object(session_manager_module, "RETRY_BACKOFF_FACTOR", 0.01):
                sm = SessionManager()
                session = sm._create_session()
            try:
                session.min_request_interval = 0
                session.enable_stealth = False
                session.trust_env = False
                session.verify = str(cert_path)

                resp = session.get(f"https://127.0.0.1:{port}/en/search", timeout=5)

                assert session._cipher_rotation_count >= 1
                assert resp.status_code == 200
                assert resp.text == "recovered-after-503"
                assert len(attempts) == MAX_RETRIES + 1
                self._assert_session_manager_adapter_settings(
                    session.adapters["https://"],
                    expected_backoff=0.01,
                )
            finally:
                session.close()
        finally:
            server.shutdown()
            server.server_close()
