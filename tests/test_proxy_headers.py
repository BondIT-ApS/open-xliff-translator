"""
Tests for running behind a reverse proxy such as Caddy (issue #187).

In production uvicorn resolves the real client address and scheme from
``X-Forwarded-For`` / ``X-Forwarded-Proto`` -- but only when the connecting
peer is listed in ``FORWARDED_ALLOW_IPS``. These tests wrap the application in
the very same ``uvicorn`` ``ProxyHeadersMiddleware`` the server installs, so the
rate limiter and the session cookie are exercised exactly as they run behind a
trusted (and an untrusted) proxy.

``TestClient`` always connects from the peer address ``testclient``, which
``ProxyHeadersMiddleware`` accepts as a literal trusted host.
"""
import os
import re

import pytest
import yaml
from fastapi.testclient import TestClient
from limits import parse_many
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

import history
from app import app
from settings import settings

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: The peer address TestClient connects from.
PROXY_PEER = "testclient"


def proxied_client(trusted_hosts: str) -> TestClient:
    """A client whose requests pass through uvicorn's proxy-header handling."""
    return TestClient(ProxyHeadersMiddleware(app, trusted_hosts=trusted_hosts))


def upload_limit_amount() -> int:
    """The number of /upload requests allowed before a 429."""
    return parse_many(settings.rate_limit_upload)[0].amount


def post_rejected_upload(test_client, headers):
    """POST an upload the route refuses cheaply -- only the status code matters."""
    return test_client.post(
        "/upload",
        files={"file": ("not-xliff.txt", b"nope", "text/plain")},
        headers=headers,
    )


def session_cookie_attributes(response):
    """Lower-cased attributes of the history session Set-Cookie header, or None."""
    for header in response.headers.get_list("set-cookie"):
        if header.startswith(f"{history.SESSION_COOKIE_NAME}="):
            return [part.strip().lower() for part in header.split(";")]
    return None


# ---------------------------------------------------------------------------
# Rate limiting keys on the resolved client
# ---------------------------------------------------------------------------

class TestRateLimitBehindTrustedProxy:
    """The limiter sees the real client, never a client-supplied hop."""

    @pytest.mark.parametrize("legacy_flag", [False, True])
    def test_spoofed_leftmost_forwarded_for_has_no_effect(self, monkeypatch, legacy_flag):
        """
        Varying the leftmost X-Forwarded-For entry must not buy a fresh bucket.

        The proxy appends the address it saw, so the rightmost untrusted hop is
        the real client. ``legacy_flag`` covers deployments that still carry
        the deprecated RATE_LIMIT_TRUST_FORWARDED_FOR=true.
        """
        monkeypatch.setattr(settings, "rate_limit_trust_forwarded_for", legacy_flag)
        client = proxied_client(PROXY_PEER)
        real_client = "203.0.113.7"

        for attempt in range(upload_limit_amount()):
            headers = {"X-Forwarded-For": f"198.51.100.{attempt}, {real_client}"}
            assert post_rejected_upload(client, headers).status_code != 429

        spoofed = {"X-Forwarded-For": f"198.51.100.250, {real_client}"}
        assert post_rejected_upload(client, spoofed).status_code == 429

    def test_each_real_client_gets_its_own_bucket(self):
        """One client exhausting /upload leaves another client unaffected."""
        client = proxied_client(PROXY_PEER)
        noisy = {"X-Forwarded-For": "203.0.113.7"}
        for _ in range(upload_limit_amount()):
            post_rejected_upload(client, noisy)
        assert post_rejected_upload(client, noisy).status_code == 429

        quiet = {"X-Forwarded-For": "203.0.113.8"}
        assert post_rejected_upload(client, quiet).status_code != 429

    def test_forwarded_for_from_an_untrusted_peer_is_ignored(self):
        """A peer not in FORWARDED_ALLOW_IPS cannot pick its own key."""
        client = proxied_client("192.0.2.1")
        for attempt in range(upload_limit_amount()):
            headers = {"X-Forwarded-For": f"198.51.100.{attempt}"}
            assert post_rejected_upload(client, headers).status_code != 429

        headers = {"X-Forwarded-For": "198.51.100.250"}
        assert post_rejected_upload(client, headers).status_code == 429


# ---------------------------------------------------------------------------
# Session cookie Secure flag
# ---------------------------------------------------------------------------

class TestSessionCookieBehindProxy:
    """Secure follows the resolved scheme, or is forced by COOKIE_SECURE."""

    def test_secure_behind_https_proxy(self):
        """TLS terminated at a trusted proxy still yields a Secure cookie."""
        client = proxied_client(PROXY_PEER)
        response = client.get("/api/history", headers={"X-Forwarded-Proto": "https"})
        assert "secure" in session_cookie_attributes(response)

    def test_forwarded_proto_from_an_untrusted_peer_is_ignored(self):
        """An untrusted peer cannot claim HTTPS; plain HTTP stays non-Secure."""
        client = proxied_client("192.0.2.1")
        response = client.get("/api/history", headers={"X-Forwarded-Proto": "https"})
        assert "secure" not in session_cookie_attributes(response)

    def test_cookie_secure_setting_forces_secure(self, monkeypatch):
        """COOKIE_SECURE=true marks the cookie Secure regardless of scheme."""
        monkeypatch.setattr(settings, "cookie_secure", True)
        response = TestClient(app).get("/api/history")
        assert "secure" in session_cookie_attributes(response)

    def test_cookie_secure_defaults_to_following_the_scheme(self):
        """Off by default, so plain-HTTP local development keeps working."""
        assert settings.cookie_secure is False
        response = TestClient(app).get("/api/history")
        assert "secure" not in session_cookie_attributes(response)


# ---------------------------------------------------------------------------
# Deprecated RATE_LIMIT_TRUST_FORWARDED_FOR
# ---------------------------------------------------------------------------

class TestLegacyForwardedForFlag:
    """The old flag no longer changes the key, and says so once at startup."""

    def test_install_warns_when_legacy_flag_is_set(self, monkeypatch, caplog):
        """Operators still carrying the flag are pointed at FORWARDED_ALLOW_IPS."""
        from fastapi import FastAPI  # pylint: disable=import-outside-toplevel

        import middleware  # pylint: disable=import-outside-toplevel

        monkeypatch.setattr(settings, "rate_limit_trust_forwarded_for", True)
        with caplog.at_level("WARNING", logger="middleware"):
            middleware.install_middleware(FastAPI())
        assert "FORWARDED_ALLOW_IPS" in caplog.text
        assert "RATE_LIMIT_TRUST_FORWARDED_FOR" in caplog.text


# ---------------------------------------------------------------------------
# Container and compose wiring
# ---------------------------------------------------------------------------

def dockerfile_cmd() -> str:
    """The Dockerfile's CMD line."""
    with open(os.path.join(PROJECT_ROOT, "Dockerfile"), encoding="utf-8") as handle:
        lines = [line for line in handle if line.startswith("CMD ")]
    assert len(lines) == 1
    return lines[0]


def compose_file() -> dict:
    """The parsed docker-compose.yml."""
    with open(os.path.join(PROJECT_ROOT, "docker-compose.yml"), encoding="utf-8") as handle:
        return yaml.safe_load(handle)


class TestDockerfileCmd:
    """uvicorn trusts proxy headers only from the configured proxies."""

    def test_proxy_headers_enabled_explicitly(self):
        assert "--proxy-headers" in dockerfile_cmd()

    def test_forwarded_allow_ips_comes_from_configuration(self):
        """Driven by FORWARDED_ALLOW_IPS, defaulting to container loopback only."""
        match = re.search(
            r'--forwarded-allow-ips \\"\$\{FORWARDED_ALLOW_IPS:-([^}]*)\}\\"', dockerfile_cmd()
        )
        assert match, "CMD must pass --forwarded-allow-ips from FORWARDED_ALLOW_IPS"
        assert match.group(1) == "127.0.0.1,::1"


class TestComposeExposure:
    """Nothing bypasses the reverse proxy by default."""

    def test_libretranslate_is_not_published(self):
        libretranslate = compose_file()["services"]["libretranslate"]
        assert "ports" not in libretranslate

    def test_app_binds_to_localhost_by_default(self):
        ports = compose_file()["services"]["open-xliff-translator"]["ports"]
        assert ports, "the app must still be reachable by the proxy"
        for mapping in ports:
            assert mapping.startswith("${APP_BIND_ADDRESS:-127.0.0.1}:"), mapping

    def test_libretranslate_image_is_pinned(self):
        image = compose_file()["services"]["libretranslate"]["image"]
        name, _, tag = image.partition(":")
        assert name == "libretranslate/libretranslate"
        assert re.fullmatch(r"v\d+\.\d+\.\d+", tag), image

    @pytest.mark.parametrize("service", ["open-xliff-translator", "libretranslate"])
    def test_services_have_resource_limits(self, service):
        limits = compose_file()["services"][service]["deploy"]["resources"]["limits"]
        assert limits.get("memory")
        assert limits.get("cpus")
