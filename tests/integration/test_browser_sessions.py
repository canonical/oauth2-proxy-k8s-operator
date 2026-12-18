# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Loopback session tests. Put Hydra (SQLite build) and oauth2-proxy on PATH."""

import os
import secrets
import shutil
import socket
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from urllib.parse import parse_qs, urljoin, urlsplit

import pytest
import requests

pytestmark = pytest.mark.skipif(
    not shutil.which("hydra") or not shutil.which("oauth2-proxy"),
    reason="requires the Hydra and oauth2-proxy workload binaries",
)


def local_urls():
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(3)]
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        return [f"http://127.0.0.1:{sock.getsockname()[1]}" for sock in sockets]


def serve(stack, command, settings, ready_url, client):
    process = subprocess.Popen(
        command,
        env={"PATH": os.environ["PATH"], **settings},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    stack.callback(process.wait, 10)
    stack.callback(process.terminate)
    for _ in range(200):
        assert process.poll() is None, f"{command[0]} exited during startup"
        try:
            if client.get(ready_url, timeout=1).ok:
                return
        except requests.ConnectionError:
            pass
        time.sleep(0.1)
    pytest.fail(f"{command[0]} did not become ready")


def login(browser, proxy, admin, scope):
    """Complete login and consent as one synthetic user on the local Hydra instance."""
    url = proxy + "/oauth2/start"
    for _ in range(20):
        target = urlsplit(url)
        if target.path in ("/test-login", "/test-consent"):
            action = target.path.removeprefix("/test-")
            params = parse_qs(target.query)
            endpoint = f"{admin}/admin/oauth2/auth/requests/{action}"
            body = {"subject": "test-user"}
            if action == "consent":
                consent = browser.get(endpoint, params=params, timeout=5)
                consent.raise_for_status()
                assert set(consent.json()["requested_scope"]) == set(scope.split())
                body = {
                    "grant_scope": scope.split(),
                    "session": {"id_token": {"email": "user@example.org", "email_verified": True}},
                }
            response = browser.put(endpoint + "/accept", params=params, json=body, timeout=5)
            response.raise_for_status()
            url = response.json()["redirect_to"]
            continue
        response = browser.get(url, allow_redirects=False, timeout=5)
        if not response.is_redirect:
            assert response.status_code == 200 and target.netloc == urlsplit(proxy).netloc
            return
        url = urljoin(url, response.headers["Location"])
    pytest.fail("login did not complete")


@pytest.mark.parametrize("renew", [False, True], ids=["login-again", "refresh"])
def test_expired_session(renew):
    """Exercise the two cookie policies with short lifetimes and an in-memory Hydra."""
    with ExitStack() as stack:
        browser = stack.enter_context(requests.Session())
        browser.trust_env = False
        issuer, admin, proxy = local_urls()
        serve(
            stack,
            ["hydra", "serve", "all", "--dev"],
            {
                "DSN": "memory",
                "SERVE_PUBLIC_HOST": "127.0.0.1",
                "SERVE_ADMIN_HOST": "127.0.0.1",
                "SERVE_PUBLIC_PORT": str(urlsplit(issuer).port),
                "SERVE_ADMIN_PORT": str(urlsplit(admin).port),
                "URLS_SELF_ISSUER": issuer,
                "URLS_LOGIN": issuer + "/test-login",
                "URLS_CONSENT": issuer + "/test-consent",
                "TTL_ID_TOKEN": "8s",
                "SECRETS_SYSTEM": secrets.token_hex(32),
            },
            admin + "/health/ready",
            browser,
        )
        scope = "openid email profile offline_access" if renew else "openid email profile"
        callback = proxy + "/oauth2/callback"
        registration = browser.post(
            admin + "/admin/clients",
            json={
                "grant_types": ["authorization_code", "refresh_token"]
                if renew
                else ["authorization_code"],
                "response_types": ["code"],
                "scope": scope,
                "redirect_uris": [callback],
            },
            timeout=5,
        )
        registration.raise_for_status()
        serve(
            stack,
            [
                "oauth2-proxy",
                "--provider=oidc",
                "--oidc-issuer-url=" + issuer,
                "--http-address=" + urlsplit(proxy).netloc,
                "--redirect-url=" + callback,
                "--scope=" + scope,
                "--email-domain=*",
                "--cookie-secure=false",
                "--set-authorization-header",
                "--upstream=static://200",
                "--skip-provider-button",
                "--cookie-refresh=2s" if renew else "--cookie-expire=5s",
            ],
            {
                "OAUTH2_PROXY_CLIENT_ID": registration.json()["client_id"],
                "OAUTH2_PROXY_CLIENT_SECRET": registration.json()["client_secret"],
                "OAUTH2_PROXY_COOKIE_SECRET": secrets.token_urlsafe(32),
            },
            proxy + "/ping",
            browser,
        )
        login(browser, proxy, admin, scope)
        auth_url = proxy + "/oauth2/auth"
        original = browser.get(auth_url, timeout=5)
        assert original.status_code == 202
        old_cookie = original.request.headers["Cookie"]
        time.sleep(9)
        if renew:
            refreshed = browser.get(auth_url, timeout=5)
            assert refreshed.status_code == 202
            assert refreshed.headers["Authorization"] != original.headers["Authorization"]
            assert "_oauth2_proxy=" in refreshed.headers["Set-Cookie"]
            next_request = browser.get(auth_url, timeout=5)
            assert next_request.status_code == 202
            assert next_request.request.headers["Cookie"] != old_cookie
        else:
            # Include the old cookie explicitly to check the proxy also enforces its age.
            def request_with_old_cookie(_):
                with requests.Session() as client:
                    client.trust_env = False
                    return client.get(auth_url, headers={"Cookie": old_cookie}, timeout=5)

            with ThreadPoolExecutor(max_workers=4) as executor:
                for response in executor.map(request_with_old_cookie, range(4)):
                    assert response.status_code == 401 and "Authorization" not in response.headers
            redirect = browser.get(proxy, allow_redirects=False, timeout=5)
            assert (
                redirect.is_redirect
                and urlsplit(redirect.headers["Location"]).netloc == urlsplit(issuer).netloc
            )
            login(browser, proxy, admin, scope)
            assert browser.get(auth_url, timeout=5).status_code == 202
