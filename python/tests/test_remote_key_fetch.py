"""The fetch of remote keys (``jwks_url`` and ``oidc_issuer``) over a real HTTPS connection."""

from __future__ import annotations

import datetime
import ipaddress
import json
import socket
import ssl
import subprocess
import sys
import threading
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

import pytest
import truststore
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from django.core.exceptions import ImproperlyConfigured

from django_bolt.auth import JWTAuthentication
from django_bolt.auth import backends as auth_backends

KEYS = {"keys": []}


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    for name in ("https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY", "no_proxy", "NO_PROXY", "SSL_CERT_DIR"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(scope="module")
def certificate(tmp_path_factory):
    """A PEM file with a self-signed certificate for 127.0.0.1, and its key."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path = tmp_path_factory.mktemp("tls") / "cert.pem"
    path.write_bytes(
        cert.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return path


@pytest.fixture
def provider(certificate, monkeypatch):
    """An HTTPS server that the process trusts. ``provider.seen`` has the path and the User-Agent of each request."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.server.seen.append((self.path, self.headers["User-Agent"]))
            self.server.hosts.append(self.headers["Host"])
            path = self.path.partition("?")[0]
            status = {"/keys": 200, "/cut": 200, "/moved": 302, "/.well-known/openid-configuration": 200}.get(path, 503)
            body = self.server.body
            if path == "/.well-known/openid-configuration":
                body = json.dumps({"issuer": self.server.url, "jwks_uri": self.server.jwks_uri}).encode()
            self.send_response(status)
            if status == 302:
                self.send_header("Location", self.server.location)
            if self.server.send_length:
                self.send_header("Content-Length", str(len(body) + (path == "/cut")))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    class Server(HTTPServer):
        def handle_error(self, request, client_address):
            pass  # A client that refuses the certificate ends the handshake.

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate)
    server = Server(("127.0.0.1", 0), Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.seen = []
    server.hosts = []
    server.url = f"https://127.0.0.1:{server.server_port}"
    server.body = json.dumps(KEYS).encode()
    server.jwks_uri = server.url + "/keys"
    server.location = "/keys"
    server.send_length = True
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield server
    server.shutdown()
    thread.join()
    server.server_close()


def _auth(jwks_url: str) -> JWTAuthentication:
    return JWTAuthentication(jwks_url=jwks_url, algorithms=["RS256"], issuer="https://issuer.example", audience="api")


def test_the_key_set_comes_from_the_provider(provider):
    assert json.loads(_auth(f"{provider.url}/keys")._resolve_jwks()) == KEYS
    # Some firewalls refuse the default User-Agent of urllib.
    assert provider.seen == [("/keys", "django-bolt")]


@pytest.mark.parametrize(
    "authority",
    [
        "issuer%40example.com",
        "issuer%3A443",
        "issuer\\name",
        "issuer\tname",
        "issuer:0",
        "issuer:65536",
        "issuer:",
        "[::1]extra",
        "[::1",
    ],
)
def test_ambiguous_provider_addresses_are_rejected_before_connection(authority, monkeypatch):
    def refuse(*args, **kwargs):
        pytest.fail("The client tried to connect to an invalid provider")

    monkeypatch.setattr(socket, "create_connection", refuse)
    url = f"https://{authority}"
    with pytest.raises(ImproperlyConfigured, match="jwks_url"):
        _auth(f"{url}/keys")
    with pytest.raises(ImproperlyConfigured, match="oidc_issuer"):
        JWTAuthentication(oidc_issuer=url, audience="api")


@pytest.mark.parametrize("suffix", ["?param=x", "#fragment"])
def test_the_issuer_cannot_change_the_discovery_path(provider, suffix):
    with pytest.raises(ImproperlyConfigured, match="oidc_issuer"):
        JWTAuthentication(oidc_issuer=provider.url + suffix, audience="api")
    assert provider.seen == []


def test_the_fetch_rechecks_the_current_key_address(provider):
    auth = _auth(f"{provider.url}/keys")
    auth.jwks_url = "data:text/plain,invalid"
    with pytest.raises(ImproperlyConfigured, match="HTTPS"):
        auth._resolve_jwks()


def test_discovery_cannot_supply_an_ambiguous_key_address(provider):
    provider.jwks_uri = "https://issuer%40example.com/keys"
    with pytest.raises(ImproperlyConfigured, match="jwks_url"):
        JWTAuthentication(oidc_issuer=provider.url, audience="api")
    assert provider.seen == [("/.well-known/openid-configuration", "django-bolt")]


def test_oversized_discovery_fails_before_the_key_request(provider):
    provider.jwks_uri += "?q=" + "x" * (1024 * 1024)
    with pytest.raises(ValueError, match="1 MiB"):
        JWTAuthentication(oidc_issuer=provider.url, audience="api")
    assert provider.seen == [("/.well-known/openid-configuration", "django-bolt")]


@pytest.mark.parametrize("send_length", [True, False])
def test_a_large_response_cannot_replace_the_cached_keys(provider, send_length):
    auth = _auth(f"{provider.url}/keys")
    provider.send_length = send_length
    provider.body = provider.body.ljust(1024 * 1024)
    cached = auth._resolve_jwks()
    assert json.loads(cached) == KEYS
    provider.body += b" "
    assert auth._refresh_jwks() is None
    assert auth._resolve_jwks() == cached
    with pytest.raises(ValueError, match="1 MiB"):
        _auth(f"{provider.url}/keys")._resolve_jwks()


def test_a_redirect_is_refused(provider):
    """A redirect could lead from HTTPS to plain HTTP, and then the keys could come from an attacker."""
    with pytest.raises(HTTPError, match="302"):
        _auth(f"{provider.url}/moved")._resolve_jwks()
    assert [path for path, _ in provider.seen] == ["/moved"]


def test_a_redirect_cannot_put_secrets_in_a_startup_error(provider):
    provider.location = "invalid://example.com/?token=secret-redirect-value"
    with pytest.raises(HTTPError, match="302") as error:
        _auth(f"{provider.url}/moved?token=secret-request-value")._resolve_jwks()
    assert "secret-" not in str(error.value)
    assert "secret-" not in error.value.url
    assert provider.seen == [("/moved?token=secret-request-value", "django-bolt")]


@pytest.mark.parametrize(("path", "error"), [("/down", HTTPError), ("/cut", IncompleteRead)])
def test_an_error_status_or_a_cut_response_is_not_a_key_set(provider, path, error):
    auth = _auth(provider.url + path)
    with pytest.raises(error):
        auth._resolve_jwks()
    assert auth._refresh_jwks() is None


def test_a_certificate_that_is_not_trusted_is_refused(provider, monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE")
    with pytest.raises(URLError) as error:
        _auth(f"{provider.url}/keys")._resolve_jwks()
    assert isinstance(error.value.reason, ssl.SSLCertVerificationError)
    assert provider.seen == []


def test_the_certificate_is_checked_when_a_package_turns_off_the_default_check(provider, monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE")
    monkeypatch.setattr(ssl, "_create_default_https_context", ssl._create_unverified_context)
    with pytest.raises(URLError) as error:
        _auth(f"{provider.url}/keys")._resolve_jwks()
    assert isinstance(error.value.reason, ssl.SSLCertVerificationError)


def test_ssl_cert_file_has_priority_over_ssl_cert_dir(provider, tmp_path, monkeypatch):
    """With the two variables, a certificate that only the directory has is not trusted."""
    contexts = []
    create = ssl.create_default_context
    monkeypatch.setattr(ssl, "create_default_context", lambda **kwargs: contexts.append(kwargs) or create(**kwargs))
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
    _auth(f"{provider.url}/keys")._resolve_jwks()
    monkeypatch.delenv("SSL_CERT_FILE")
    with pytest.raises(URLError, match="CERTIFICATE_VERIFY_FAILED"):
        _auth(f"{provider.url}/keys")._resolve_jwks()
    assert [context.get("capath") for context in contexts] == [None, str(tmp_path)]


def test_the_default_fetch_uses_the_system_trust_store(provider, certificate, monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE")
    original = truststore.SSLContext
    contexts = []

    def trust_test_provider(protocol):
        context = original(protocol)
        contexts.append(context)
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert context.check_hostname
        context.load_verify_locations(cafile=str(certificate))
        return context

    monkeypatch.setattr(truststore, "SSLContext", trust_test_provider)
    assert json.loads(_auth(f"{provider.url}/keys")._resolve_jwks()) == KEYS
    if sys.version_info >= (3, 13):
        assert contexts[0].verify_flags & ssl.VERIFY_X509_STRICT


def test_a_trusted_certificate_for_another_host_is_rejected(provider):
    with pytest.raises(URLError) as error:
        _auth(f"https://localhost:{provider.server_port}/keys")._resolve_jwks()
    assert isinstance(error.value.reason, ssl.SSLCertVerificationError)
    assert provider.seen == []


@pytest.mark.parametrize("proxy_url", ["https://127.0.0.1:1", "socks5://127.0.0.1:1", "127.0.0.1:1", "http://"])
def test_an_unsupported_proxy_does_not_fall_back_to_a_direct_request(provider, monkeypatch, proxy_url):
    monkeypatch.setenv("HTTPS_PROXY", proxy_url)
    with pytest.raises(URLError, match="http://"):
        _auth(f"{provider.url}/keys")._resolve_jwks()
    assert provider.seen == []


@pytest.mark.parametrize("variable", ["HTTPS_PROXY", "all_proxy"])
@pytest.mark.parametrize("scheme", ["https://", "socks5://", "http://", ""])
def test_a_proxy_cannot_receive_credentials(provider, monkeypatch, scheme, variable):
    """Reject credentials before opening a connection to the proxy."""
    with socket.create_server(("127.0.0.1", 0)) as proxy:
        proxy.setblocking(False)
        monkeypatch.setenv(variable, f"{scheme}user:secret@127.0.0.1:{proxy.getsockname()[1]}")
        monkeypatch.setattr(auth_backends, "_FETCH_TIMEOUT", 0.2)
        auth = _auth(f"{provider.url}/keys")
        with pytest.raises(URLError, match="http://") as error:
            auth._resolve_jwks()
        assert "secret" not in str(error.value)
        with pytest.raises(BlockingIOError):  # No connection came in.
            proxy.accept()
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        assert json.loads(auth._resolve_jwks()) == KEYS


@pytest.mark.parametrize("variable", ["HTTPS_PROXY", "ALL_PROXY"])
@pytest.mark.parametrize("allow", [True, False])
def test_a_plain_proxy_gets_only_the_connect_target(provider, monkeypatch, variable, allow):
    seen = []

    class Proxy(BaseHTTPRequestHandler):
        def do_CONNECT(self):
            seen.append((self.path, self.headers.get("Proxy-Authorization")))
            if not allow:
                self.send_error(403)
                return
            self.send_response(200)
            self.end_headers()
            # Serve the provider on the same socket after the client starts TLS.
            with provider.socket.context.wrap_socket(self.connection, server_side=True) as tunnel:
                provider.RequestHandlerClass(tunnel, self.client_address, provider)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Proxy) as proxy:
        monkeypatch.setenv(variable, f"http://127.0.0.1:{proxy.server_port}")
        thread = threading.Thread(target=proxy.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            auth = _auth(f"{provider.url}/keys?token=private")
            if allow:
                assert json.loads(auth._resolve_jwks()) == KEYS
            else:
                with pytest.raises(URLError, match="403"):
                    auth._resolve_jwks()
        finally:
            proxy.shutdown()
            thread.join()
    assert seen == [(f"127.0.0.1:{provider.server_port}", None)]
    assert provider.seen == ([("/keys?token=private", "django-bolt")] if allow else [])
    assert provider.hosts == ([f"127.0.0.1:{provider.server_port}"] if allow else [])


def test_an_http_proxy_without_a_port_uses_port_80(provider, monkeypatch):
    addresses = []

    def refuse(address, *args, **kwargs):
        addresses.append(address)
        raise ConnectionRefusedError

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example")
    monkeypatch.setenv("ALL_PROXY", "http://fallback.example:8080")
    with pytest.raises(URLError):
        _auth(f"{provider.url}/keys")._resolve_jwks()
    assert addresses == [("proxy.example", 80)]


@pytest.mark.parametrize(
    ("rule", "target", "direct"),
    [
        ("::1", "[::1]", True),
        ("::1", "[::1]:8443", True),
        ("[::1]:443", "[::1]", True),
        ("[::1]:443", "[::1]:8443", False),
        ("[::1]:8443", "[::1]:8443", True),
        ("::1:8443", "[::1]:8443", False),
        ("::1", "[::2]", False),
        (".example.com", "example.com", False),
        (".example.com", "keys.example.com", True),
        ("example.com", "example.com", True),
        ("example.com", "keys.example.com", True),
        ("example.com", "otherexample.com", False),
        ("example.com:443", "example.com:8443", False),
        ("other, EXAMPLE.com:443", "keys.example.com", True),
        ("0.0.1", "127.0.0.1", False),
        ("127.0.0.1", "127.0.0.1", True),
        ("127.0.0.1", "other.127.0.0.1", False),
        ("example.com:bad", "keys.example.com", False),
        ("localhost", "other.localhost", False),
        ("[0:0:0:0:0:0:0:1]", "[::1]", True),
        ("*", "keys.example.com", True),
    ],
)
def test_proxy_bypass_respects_host_and_port(monkeypatch, rule, target, direct):
    addresses = []

    def refuse(address, *args, **kwargs):
        addresses.append(address)
        raise ConnectionRefusedError

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
    monkeypatch.setenv("NO_PROXY", rule)
    with pytest.raises(URLError):
        _auth(f"https://{target}/keys")._resolve_jwks()
    endpoint = urlsplit(f"https://{target}")
    assert addresses == [(endpoint.hostname, endpoint.port or 443) if direct else ("proxy.example", 8080)]


@pytest.mark.parametrize(("path", "status"), [("/down", 503), ("/moved", 302)])
def test_a_failed_refresh_does_not_log_the_query_string(provider, caplog, path, status):
    provider.location = "invalid://example.com/?token=secret-redirect-value"
    assert _auth(f"{provider.url}{path}?token=secret-query-value")._refresh_jwks() is None
    assert f"{provider.url}{path}" in caplog.text
    assert str(status) in caplog.text
    assert "secret-query-value" not in caplog.text
    assert "secret-redirect-value" not in caplog.text
    [record] = [r for r in caplog.records if r.name == "django_bolt.auth"]
    assert record.exc_info is None
    assert "secret-" not in repr(record.args)


def test_a_missing_ssl_cert_file_is_an_error(monkeypatch):
    """OpenSSL ignores a missing SSL_CERT_FILE and trusts the default certificates."""
    monkeypatch.setenv("SSL_CERT_FILE", "/no/such/file.pem")
    with pytest.raises(FileNotFoundError):
        _auth("https://127.0.0.1:1/keys")._resolve_jwks()


def test_a_provider_that_does_not_answer_times_out(monkeypatch):
    """The server accepts the connection and sends nothing."""
    assert auth_backends._FETCH_TIMEOUT == 10.0
    monkeypatch.setattr(auth_backends, "_FETCH_TIMEOUT", 0.2)
    with HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as silent:
        auth = _auth(f"https://127.0.0.1:{silent.server_port}/keys")
        with pytest.raises(OSError, match="timed out"):
            auth._resolve_jwks()
        assert auth._refresh_jwks() is None


def _run_without_http_clients(code: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", f"import sys; sys.modules['httpx'] = sys.modules['httpx2'] = None\n{code}"],
        capture_output=True,
        text=True,
    )


def test_the_server_modules_import_without_http_clients():
    result = _run_without_http_clients("import django_bolt, django_bolt.auth.backends")
    assert result.returncode == 0, result.stderr


def test_the_test_client_names_the_extra_when_httpx2_is_missing():
    result = _run_without_http_clients("import django_bolt.testing")
    assert "needs httpx2" in result.stderr
    assert 'pip install "django-bolt[testing]"' in result.stderr
