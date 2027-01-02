"""
Tests for the cross-site request guard (issue #185).

A web page on another site can make a visitor's browser send a "simple"
``multipart/form-data`` POST without any CORS preflight. The guard rejects
unsafe methods that the browser labels cross-site (``Sec-Fetch-Site``), or whose
``Origin`` does not match the ``Host`` they were sent to, while leaving
same-origin browser traffic and header-less API clients untouched.
"""
import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import db
import glossary
import middleware
from app import app
from middleware import (
    STATIC_SECURITY_HEADERS,
    CrossSiteRequestGuardMiddleware,
    install_middleware,
    is_cross_site_request,
)

CSV_HEADER = "source_term,target_term,match_case,enabled,note\n"

#: TestClient sends ``Host: testserver``, so this is the same-origin Origin.
SAME_ORIGIN = "http://testserver"
FOREIGN_ORIGIN = "https://evil.example"


@pytest.fixture
def client(tmp_path, monkeypatch):
    """A test client for the real app, backed by an isolated database."""
    connection = db.connect(str(tmp_path / "guard.db"))
    monkeypatch.setattr(db, "connection", connection)
    monkeypatch.setattr(db, "get_connection", lambda: connection)
    glossary.invalidate_cache()
    yield TestClient(app)
    connection.close()
    glossary.invalidate_cache()


def seed_term(test_client):
    response = test_client.post(
        "/api/glossary",
        json={"target_lang": "da", "source_term": "Ticket", "target_term": "Ticket"},
    )
    assert response.status_code == 201
    return response.json()["id"]


def term_count(test_client):
    return len(test_client.get("/api/glossary?target_lang=da").json())


def post_import(test_client, headers=None, text=CSV_HEADER + "Ban,Bloker,0,1,\n", mode="replace"):
    return test_client.post(
        f"/api/glossary/import?target_lang=da&mode={mode}",
        files={"file": ("terms.csv", text.encode("utf-8"), "text/csv")},
        headers=headers or {},
    )


def post_upload(test_client, headers=None):
    # A non-.xlf file is refused by the route (400) before any job is created,
    # so "not 403" proves the guard let the request through.
    return test_client.post(
        "/upload",
        files={"file": ("not-xliff.txt", b"nope", "text/plain")},
        headers=headers or {},
    )


# ---------------------------------------------------------------------------
# Cross-site requests are refused
# ---------------------------------------------------------------------------


class TestCrossSiteRejected:
    def test_cross_site_import_is_403_and_vocabulary_intact(self, client):
        seed_term(client)
        response = post_import(client, {"Sec-Fetch-Site": "cross-site", "Origin": FOREIGN_ORIGIN})
        assert response.status_code == 403
        terms = client.get("/api/glossary?target_lang=da").json()
        assert [t["source_term"] for t in terms] == ["Ticket"]

    def test_cross_site_upload_is_403(self, client):
        response = post_upload(client, {"Sec-Fetch-Site": "cross-site", "Origin": FOREIGN_ORIGIN})
        assert response.status_code == 403

    def test_same_site_is_403(self, client):
        """A sibling subdomain is a different origin and gets no write access."""
        response = post_upload(client, {"Sec-Fetch-Site": "same-site", "Origin": "https://other.testserver"})
        assert response.status_code == 403

    def test_unknown_sec_fetch_site_value_is_403(self, client):
        assert post_upload(client, {"Sec-Fetch-Site": "bogus"}).status_code == 403

    def test_foreign_origin_without_sec_fetch_site_is_403(self, client):
        seed_term(client)
        assert post_import(client, {"Origin": FOREIGN_ORIGIN}).status_code == 403
        assert post_upload(client, {"Origin": FOREIGN_ORIGIN}).status_code == 403
        assert term_count(client) == 1

    def test_null_origin_is_403(self, client):
        """Sandboxed iframes and data: URLs send ``Origin: null``."""
        assert post_upload(client, {"Origin": "null"}).status_code == 403

    def test_origin_on_a_different_port_is_403(self, client):
        assert post_upload(client, {"Origin": "http://testserver:8080"}).status_code == 403

    def test_json_put_and_delete_are_guarded_too(self, client):
        term_id = seed_term(client)
        headers = {"Sec-Fetch-Site": "cross-site"}
        put = client.put(f"/api/glossary/{term_id}", json={"target_term": "X"}, headers=headers)
        delete = client.delete(f"/api/glossary/{term_id}", headers=headers)
        assert put.status_code == 403
        assert delete.status_code == 403
        assert term_count(client) == 1

    def test_403_is_json_and_carries_security_headers(self, client):
        response = post_upload(client, {"Sec-Fetch-Site": "cross-site"})
        assert response.status_code == 403
        assert "cross-site" in response.json()["detail"].lower()
        for name, value in STATIC_SECURITY_HEADERS.items():
            assert response.headers.get(name) == value
        assert response.headers.get("content-security-policy")


# ---------------------------------------------------------------------------
# Legitimate traffic still works
# ---------------------------------------------------------------------------


class TestLegitimateRequestsAllowed:
    def test_same_origin_browser_import(self, client):
        seed_term(client)
        response = post_import(client, {"Sec-Fetch-Site": "same-origin", "Origin": SAME_ORIGIN})
        assert response.status_code == 200
        assert response.json()["imported"] == 1

    def test_same_origin_upload_reaches_the_route(self, client):
        response = post_upload(client, {"Sec-Fetch-Site": "same-origin", "Origin": SAME_ORIGIN})
        assert response.status_code == 400

    def test_user_initiated_navigation_is_allowed(self, client):
        """``none`` means the user typed the URL or used a bookmark."""
        assert post_upload(client, {"Sec-Fetch-Site": "none"}).status_code == 400

    def test_header_less_api_client_is_allowed(self, client):
        assert post_upload(client).status_code == 400
        assert post_import(client).status_code == 200

    def test_matching_origin_without_sec_fetch_site_is_allowed(self, client):
        assert post_upload(client, {"Origin": SAME_ORIGIN}).status_code == 400

    def test_origin_match_ignores_case_and_explicit_default_port(self, client):
        assert post_upload(client, {"Origin": "HTTP://TestServer:80"}).status_code == 400

    def test_https_origin_behind_tls_terminating_proxy_is_allowed(self, client):
        """Caddy terminates TLS and forwards plain http with the Host preserved."""
        assert post_upload(client, {"Origin": "https://testserver"}).status_code == 400

    def test_sec_fetch_site_wins_over_origin(self, client):
        """A proxy that rewrites Host must not break modern browsers."""
        headers = {"Sec-Fetch-Site": "same-origin", "Origin": "https://public.example"}
        assert post_upload(client, headers).status_code == 400

    def test_safe_methods_are_never_guarded(self, client):
        seed_term(client)
        headers = {"Sec-Fetch-Site": "cross-site", "Origin": FOREIGN_ORIGIN}
        assert client.get("/api/glossary?target_lang=da", headers=headers).status_code == 200
        assert client.head("/", headers=headers).status_code != 403
        assert client.options("/api/glossary", headers=headers).status_code != 403


# ---------------------------------------------------------------------------
# Unit level
# ---------------------------------------------------------------------------


class TestIsCrossSiteRequest:
    @pytest.mark.parametrize(
        "method,headers,expected",
        [
            ("POST", {}, False),
            ("POST", {"sec-fetch-site": "same-origin"}, False),
            ("POST", {"sec-fetch-site": "none"}, False),
            ("POST", {"sec-fetch-site": "cross-site"}, True),
            ("POST", {"sec-fetch-site": "same-site"}, True),
            ("PATCH", {"sec-fetch-site": "cross-site"}, True),
            ("GET", {"sec-fetch-site": "cross-site"}, False),
            ("HEAD", {"origin": FOREIGN_ORIGIN, "host": "testserver"}, False),
            ("POST", {"origin": "http://a.example", "host": "a.example"}, False),
            ("POST", {"origin": "https://a.example", "host": "a.example:443"}, False),
            ("POST", {"origin": "http://a.example:5003", "host": "a.example:5003"}, False),
            ("POST", {"origin": "http://a.example", "host": "b.example"}, True),
            ("POST", {"origin": "http://a.example"}, True),
            ("POST", {"origin": "not a url", "host": "a.example"}, True),
            ("POST", {"origin": "http://a.example:notaport", "host": "a.example"}, True),
            ("POST", {"origin": "http://a.example", "host": "a.example:notaport"}, True),
            ("POST", {"origin": "http://[::1]:5003", "host": "[::1]:5003"}, False),
        ],
    )
    def test_decision(self, method, headers, expected):
        assert is_cross_site_request(method, headers) is expected


class TestGuardWiring:
    def test_non_http_scopes_pass_through(self):
        seen = {}

        async def inner(scope, _receive, _send):
            seen["scope"] = scope

        guard = CrossSiteRequestGuardMiddleware(inner)
        asyncio.run(guard({"type": "lifespan"}, None, None))
        assert seen["scope"] == {"type": "lifespan"}

    def test_install_middleware_adds_the_guard(self):
        test_app = FastAPI()

        @test_app.post("/anything")
        async def _anything():
            return {"ok": True}

        install_middleware(test_app)
        middleware.reset_rate_limits()
        with TestClient(test_app) as test_client:
            assert test_client.post("/anything").status_code == 200
            blocked = test_client.post("/anything", headers={"Sec-Fetch-Site": "cross-site"})
            assert blocked.status_code == 403
