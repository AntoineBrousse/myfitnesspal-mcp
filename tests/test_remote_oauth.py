import asyncio
import base64
import hashlib
import json
import secrets
import stat
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient

from myfitnesspal_mcp import cli, oauth_store, server
from myfitnesspal_mcp.oauth import redirect_host_allowed
from myfitnesspal_mcp.oauth_commands import run_revoke_tokens
from myfitnesspal_mcp.passwords import (
    LoginThrottle,
    hash_password,
    is_password_hash,
    verify_password,
)
from myfitnesspal_mcp.remote import (
    RemoteConfigError,
    build_remote_server,
    remote_auth_from_env,
    remote_http_app,
)
from myfitnesspal_mcp.store import Store

PUBLIC_URL = "https://mfp.example.test"
RESOURCE = f"{PUBLIC_URL}/mcp"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
PASSWORD = "synthetic test password"
PASSWORD_HASH = hash_password(PASSWORD)
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


@pytest.fixture
def remote_env(tmp_path, monkeypatch):
    for name in ("MFP_OAUTH_REDIRECT_HOSTS", "PORT", "MFP_COOKIE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MFP_MCP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("MFP_PUBLIC_URL", PUBLIC_URL)
    monkeypatch.setenv("MFP_AUTH_PASSWORD_HASH", PASSWORD_HASH)
    monkeypatch.setattr(server, "_store", Store(tmp_path / "cache.db"))
    return tmp_path


def open_client(remote_env):
    remote_server, security = build_remote_server(remote_auth_from_env())
    return TestClient(remote_http_app(remote_server, security), base_url=PUBLIC_URL)


@pytest.fixture
def client(remote_env):
    with open_client(remote_env) as test_client:
        yield test_client


def register(client, redirect_uris=(REDIRECT,)):
    return client.post(
        "/register",
        json={
            "redirect_uris": list(redirect_uris),
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "client_name": "synthetic client",
        },
    )


def pkce_pair():
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).decode().rstrip("=")


def start_login(client, client_id, challenge):
    response = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "synthetic-state",
            "resource": RESOURCE,
        },
        follow_redirects=False,
    )
    assert response.status_code == 302, response.text
    login_url = response.headers["location"]
    assert login_url.startswith(f"{PUBLIC_URL}/login?request=")
    page = client.get(login_url)
    assert page.status_code == 200
    request_id = parse_qs(urlsplit(login_url).query)["request"][0]
    csrf = page.text.split('name="csrf" value="')[1].split('"')[0]
    return request_id, csrf


def submit_password(client, request_id, csrf, password):
    return client.post(
        "/login",
        data={"request": request_id, "csrf": csrf, "password": password},
        follow_redirects=False,
    )


def code_from(response):
    assert response.status_code == 303, response.text
    location = urlsplit(response.headers["location"])
    assert f"https://{location.netloc}{location.path}" == REDIRECT
    query = parse_qs(location.query)
    assert query["state"] == ["synthetic-state"]
    return query["code"][0]


def exchange_code(client, client_id, code, verifier):
    return client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT,
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": RESOURCE,
        },
    )


def refresh(client, client_id, refresh_token):
    return client.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        },
    )


def sign_in(client):
    client_id = register(client).json()["client_id"]
    verifier, challenge = pkce_pair()
    request_id, csrf = start_login(client, client_id, challenge)
    code = code_from(submit_password(client, request_id, csrf, PASSWORD))
    tokens = exchange_code(client, client_id, code, verifier)
    assert tokens.status_code == 200, tokens.text
    return client_id, tokens.json()


def rpc(client, access_token, method, params, request_id=1):
    headers = {**MCP_HEADERS, "Authorization": f"Bearer {access_token}"}
    return client.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
    )


def rpc_result(response):
    assert response.status_code == 200, response.text
    for line in response.text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[len("data:") :])
    return response.json()


def open_session(client, access_token):
    response = rpc(
        client,
        access_token,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "synthetic", "version": "1"},
        },
    )
    result = rpc_result(response)
    # Stateless mode: the server hands out no session id, and each request
    # stands on its own.
    assert "mcp-session-id" not in response.headers
    assert response.headers["content-type"].startswith("application/json")
    client.post(
        "/mcp",
        headers={**MCP_HEADERS, "Authorization": f"Bearer {access_token}"},
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    return result["result"]


def call_tool(client, access_token, name, arguments):
    open_session(client, access_token)
    response = rpc(
        client,
        access_token,
        "tools/call",
        {"name": name, "arguments": arguments},
        request_id=2,
    )
    return rpc_result(response)["result"]


def test_full_flow_from_registration_to_a_tool_call(client):
    registration = register(client)
    assert registration.status_code == 201, registration.text
    client_id = registration.json()["client_id"]
    verifier, challenge = pkce_pair()
    request_id, csrf = start_login(client, client_id, challenge)

    wrong = submit_password(client, request_id, csrf, "not the password")
    assert wrong.status_code == 401
    assert "Mot de passe incorrect" in wrong.text
    assert "location" not in wrong.headers

    code = code_from(submit_password(client, request_id, csrf, PASSWORD))
    tokens = exchange_code(client, client_id, code, verifier)
    assert tokens.status_code == 200, tokens.text
    body = tokens.json()
    assert body["token_type"] == "Bearer"
    assert 3000 <= body["expires_in"] <= 3600
    assert body["refresh_token"]

    result = call_tool(client, body["access_token"], "fitness_list_food_pins", {})
    assert not result.get("isError"), result
    assert json.loads(result["content"][0]["text"]) == {"pins": []}


def test_tool_errors_keep_their_message_over_authenticated_http(client):
    _, tokens = sign_in(client)
    result = call_tool(client, tokens["access_token"], "fitness_clear_food_pin", {})
    assert result["isError"]
    assert "pass query, or clear_all=True" in result["content"][0]["text"]


def test_mcp_without_a_token_gets_401_with_resource_metadata(client):
    response = client.post("/mcp", headers=MCP_HEADERS, json={})
    assert response.status_code == 401
    challenge = response.headers["www-authenticate"]
    assert challenge.startswith("Bearer ")
    assert (
        f'resource_metadata="{PUBLIC_URL}/.well-known/oauth-protected-resource/mcp"'
        in challenge
    )
    metadata = client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert metadata["resource"] == RESOURCE
    assert metadata["authorization_servers"] == [PUBLIC_URL]


def test_invalid_bearer_token_is_rejected(client):
    response = rpc(client, "made-up-token", "tools/list", {})
    assert response.status_code == 401


def test_wrong_pkce_verifier_is_rejected(client):
    client_id = register(client).json()["client_id"]
    _, challenge = pkce_pair()
    request_id, csrf = start_login(client, client_id, challenge)
    code = code_from(submit_password(client, request_id, csrf, PASSWORD))
    other_verifier, _ = pkce_pair()
    response = exchange_code(client, client_id, code, other_verifier)
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"


def test_authorization_code_works_only_once(client):
    client_id = register(client).json()["client_id"]
    verifier, challenge = pkce_pair()
    request_id, csrf = start_login(client, client_id, challenge)
    code = code_from(submit_password(client, request_id, csrf, PASSWORD))
    assert exchange_code(client, client_id, code, verifier).status_code == 200
    again = exchange_code(client, client_id, code, verifier)
    assert again.status_code == 400
    assert again.json()["error"] == "invalid_grant"


def test_login_request_works_only_once(client):
    client_id = register(client).json()["client_id"]
    _, challenge = pkce_pair()
    request_id, csrf = start_login(client, client_id, challenge)
    code_from(submit_password(client, request_id, csrf, PASSWORD))
    assert submit_password(client, request_id, csrf, PASSWORD).status_code == 400


def test_expired_access_token_is_rejected(client, monkeypatch):
    _, tokens = sign_in(client)
    later = time.time() + 3601
    monkeypatch.setattr(oauth_store.time, "time", lambda: later)
    assert rpc(client, tokens["access_token"], "tools/list", {}).status_code == 401


def test_refresh_rotates_both_tokens(client):
    client_id, first = sign_in(client)
    rotated = refresh(client, client_id, first["refresh_token"])
    assert rotated.status_code == 200, rotated.text
    second = rotated.json()
    assert second["refresh_token"] != first["refresh_token"]
    assert second["access_token"] != first["access_token"]

    replay = refresh(client, client_id, first["refresh_token"])
    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"
    assert rpc(client, first["access_token"], "tools/list", {}).status_code == 401
    assert open_session(client, second["access_token"])


@pytest.mark.parametrize(
    "redirect_uri",
    [
        "https://claude.ai.evil.example/api/mcp/auth_callback",
        "https://evil.example/claude.ai",
        "http://claude.ai/api/mcp/auth_callback",
        "https://notclaude.ai/api/mcp/auth_callback",
    ],
)
def test_registration_refuses_redirects_outside_the_allowlist(client, redirect_uri):
    response = register(client, redirect_uris=[REDIRECT, redirect_uri])
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_redirect_uri"


def test_redirect_allowlist_matches_hosts_exactly():
    allowed = frozenset({"claude.ai", "claude.com"})
    assert redirect_host_allowed("https://claude.ai/cb", allowed)
    assert redirect_host_allowed("https://claude.com/cb", allowed)
    assert not redirect_host_allowed("https://claude.ai.evil.example/cb", allowed)
    assert not redirect_host_allowed("https://sub.claude.ai/cb", allowed)
    assert not redirect_host_allowed("http://claude.ai/cb", allowed)


def test_redirect_hosts_are_configurable(remote_env, monkeypatch):
    monkeypatch.setenv("MFP_OAUTH_REDIRECT_HOSTS", "client.example")
    with open_client(remote_env) as client:
        assert register(client, ["https://client.example/cb"]).status_code == 201
        assert register(client).status_code == 400


def test_tokens_survive_a_restart(remote_env):
    with open_client(remote_env) as first:
        client_id, tokens = sign_in(first)
    with open_client(remote_env) as second:
        assert open_session(second, tokens["access_token"])
        assert refresh(second, client_id, tokens["refresh_token"]).status_code == 200


def test_store_holds_only_token_digests(client, remote_env):
    _, tokens = sign_in(client)
    path = remote_env / "data" / "oauth.json"
    text = path.read_text()
    assert tokens["access_token"] not in text
    assert tokens["refresh_token"] not in text
    assert oauth_store.token_digest(tokens["access_token"]) in text
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_revoke_tokens_command_signs_out_a_running_server(client, capsys):
    _, tokens = sign_in(client)
    assert run_revoke_tokens() == 0
    assert "Revoked 2 token(s)" in capsys.readouterr().out
    assert rpc(client, tokens["access_token"], "tools/list", {}).status_code == 401


def test_revocation_endpoint_revokes_the_grant(client):
    client_id, tokens = sign_in(client)
    response = client.post(
        "/revoke",
        # mcp 2.3 requires the client_secret field even for public clients.
        data={
            "token": tokens["access_token"],
            "client_id": client_id,
            "client_secret": "",
        },
    )
    assert response.status_code == 200
    assert rpc(client, tokens["access_token"], "tools/list", {}).status_code == 401
    assert refresh(client, client_id, tokens["refresh_token"]).status_code == 400


def test_login_post_without_the_csrf_cookie_is_refused(client):
    client_id = register(client).json()["client_id"]
    _, challenge = pkce_pair()
    request_id, csrf = start_login(client, client_id, challenge)
    client.cookies.clear()
    assert submit_password(client, request_id, csrf, PASSWORD).status_code == 403


def test_login_page_sets_protective_headers(client):
    client_id = register(client).json()["client_id"]
    _, challenge = pkce_pair()
    request_id, _ = start_login(client, client_id, challenge)
    page = client.get("/login", params={"request": request_id})
    assert page.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert page.headers["cache-control"] == "no-store"
    assert "samesite=strict" in page.headers["set-cookie"].lower()


def test_unknown_login_request_is_refused(client):
    assert client.get("/login", params={"request": "nope"}).status_code == 400


def test_repeated_wrong_passwords_lock_the_form(client):
    client_id = register(client).json()["client_id"]
    _, challenge = pkce_pair()
    request_id, csrf = start_login(client, client_id, challenge)
    for _ in range(5):
        assert submit_password(client, request_id, csrf, "wrong").status_code == 401
    locked = submit_password(client, request_id, csrf, PASSWORD)
    assert locked.status_code == 429
    assert int(locked.headers["retry-after"]) > 0


def test_throttle_doubles_the_wait_and_resets_on_success():
    now = [0.0]
    throttle = LoginThrottle(free_attempts=2, base_delay=10, clock=lambda: now[0])
    throttle.record_failure()
    assert throttle.seconds_locked() == 0
    throttle.record_failure()
    assert throttle.seconds_locked() == 10
    throttle.record_failure()
    assert throttle.seconds_locked() == 20
    now[0] = 25
    assert throttle.seconds_locked() == 0
    throttle.record_success()
    throttle.record_failure()
    assert throttle.seconds_locked() == 0


def test_authorize_refuses_a_foreign_resource(client):
    client_id = register(client).json()["client_id"]
    _, challenge = pkce_pair()
    response = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": "https://other.example/mcp",
        },
        follow_redirects=False,
    )
    assert "error=invalid_target" in response.headers["location"]


def test_mcp_refuses_a_foreign_host_header(client):
    _, tokens = sign_in(client)
    response = client.post(
        "/mcp",
        headers={
            **MCP_HEADERS,
            "Authorization": f"Bearer {tokens['access_token']}",
            "Host": "attacker.example",
        },
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert response.status_code == 421


def test_password_hash_round_trip():
    encoded = hash_password("another synthetic one")
    assert is_password_hash(encoded)
    assert "another synthetic one" not in encoded
    assert verify_password("another synthetic one", encoded)
    assert not verify_password("another synthetic two", encoded)
    assert encoded != hash_password("another synthetic one")
    assert not verify_password("x", "scrypt$broken")
    assert not verify_password("x", "plaintext")


def test_no_remote_auth_without_configuration(monkeypatch):
    monkeypatch.delenv("MFP_PUBLIC_URL", raising=False)
    monkeypatch.delenv("MFP_AUTH_PASSWORD_HASH", raising=False)
    assert remote_auth_from_env() is None


@pytest.mark.parametrize(
    "public_url, password_hash, message",
    [
        (PUBLIC_URL, None, "missing MFP_AUTH_PASSWORD_HASH"),
        (None, PASSWORD_HASH, "missing MFP_PUBLIC_URL"),
        (PUBLIC_URL, "the-plain-password", "not the password itself"),
        ("http://mfp.example.test", PASSWORD_HASH, "https://"),
        (f"{PUBLIC_URL}/sub", PASSWORD_HASH, "just scheme and host"),
    ],
)
def test_incomplete_remote_configuration_refuses_to_start(
    monkeypatch, public_url, password_hash, message
):
    for name, value in (
        ("MFP_PUBLIC_URL", public_url),
        ("MFP_AUTH_PASSWORD_HASH", password_hash),
    ):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    with pytest.raises(RemoteConfigError, match=message):
        remote_auth_from_env()


def record_runs(monkeypatch):
    runs = []

    def fake_run(self, transport="stdio", **kwargs):
        runs.append((self, transport, kwargs))

    monkeypatch.setattr(server._Server, "run", fake_run)
    return runs


def test_stdio_ignores_remote_configuration(remote_env, monkeypatch):
    monkeypatch.setenv("PORT", "9999")
    runs = record_runs(monkeypatch)
    monkeypatch.setattr("sys.argv", ["mfp-mcp"])
    cli.main()
    assert runs == [(server.mcp, "stdio", {})]
    assert server.mcp.settings.auth is None


def test_http_without_remote_configuration_is_unchanged(monkeypatch):
    monkeypatch.delenv("MFP_PUBLIC_URL", raising=False)
    monkeypatch.delenv("MFP_AUTH_PASSWORD_HASH", raising=False)
    monkeypatch.setenv("PORT", "9999")
    runs = record_runs(monkeypatch)
    monkeypatch.setattr("sys.argv", ["mfp-mcp", "--http"])
    cli.main()
    assert runs == [
        (server.mcp, "streamable-http", {"host": "127.0.0.1", "port": 8484})
    ]


def test_http_with_remote_configuration_serves_oauth_on_cloud_run_port(
    remote_env, monkeypatch
):
    monkeypatch.setenv("PORT", "9999")
    served = []
    monkeypatch.setattr(
        "uvicorn.run", lambda app, **kwargs: served.append((app, kwargs))
    )
    runs = record_runs(monkeypatch)
    monkeypatch.setattr("sys.argv", ["mfp-mcp", "--http"])
    cli.main()
    assert runs == []
    [(app, kwargs)] = served
    assert kwargs["host"] == "0.0.0.0"
    assert kwargs["port"] == 9999
    with TestClient(app, base_url=PUBLIC_URL) as remote:
        metadata = remote.get("/.well-known/oauth-authorization-server")
        assert metadata.status_code == 200
        assert metadata.json()["issuer"].rstrip("/") == PUBLIC_URL
        assert remote.get("/mcp", headers=MCP_HEADERS).status_code == 405
        foreign = remote.post("/mcp", headers={**MCP_HEADERS, "Host": "evil.example"})
        assert foreign.status_code in (400, 401, 421)


MODERN = "2026-07-28"


def modern_rpc(client, access_token, method, params=None):
    meta = {
        "io.modelcontextprotocol/protocolVersion": MODERN,
        "io.modelcontextprotocol/clientInfo": {"name": "synthetic", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    headers = {
        **MCP_HEADERS,
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "mcp-protocol-version": MODERN,
        "mcp-method": method,
    }
    if method == "tools/call":
        headers["mcp-name"] = params["name"]
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": {**(params or {}), "_meta": meta},
    }
    return client.post("/mcp", headers=headers, json=body)


def test_modern_clients_get_no_listen_stream(client):
    """claude.ai speaks MCP 2026-07-28. A `subscriptions/listen` request there
    is a stream the SDK keeps open even in JSON mode, until the request
    timeout. The server serves no such stream and says so up front."""
    _, tokens = sign_in(client)
    access = tokens["access_token"]

    discover = modern_rpc(client, access, "server/discover")
    assert discover.status_code == 200, discover.text
    capabilities = discover.json()["result"]["capabilities"]
    assert capabilities["tools"]["listChanged"] is False
    assert capabilities["resources"]["subscribe"] is False

    listen = modern_rpc(
        client,
        access,
        "subscriptions/listen",
        {"notifications": {"toolsListChanged": True}},
    )
    assert listen.headers["content-type"].startswith("application/json")
    assert listen.json()["error"]["message"] == "Method not found"

    call = modern_rpc(
        client,
        access,
        "tools/call",
        {"name": "fitness_list_food_pins", "arguments": {}},
    )
    assert call.status_code == 200, call.text
    assert json.loads(call.json()["result"]["content"][0]["text"]) == {"pins": []}


def test_mcp_get_stream_is_refused_so_no_connection_stays_open(client):
    _, tokens = sign_in(client)
    headers = {**MCP_HEADERS, "Authorization": f"Bearer {tokens['access_token']}"}
    for path in ("/mcp", "/mcp/"):
        response = client.get(path, headers=headers)
        assert response.status_code == 405
        assert response.headers["allow"] == "POST"
    assert client.get("/mcp").status_code == 405
    # POST still works and answers in plain JSON, then closes.
    assert open_session(client, tokens["access_token"])["serverInfo"]


def test_remote_server_has_every_tool(remote_env):
    remote_server, _ = build_remote_server(remote_auth_from_env())

    async def names(target):
        return sorted(tool.name for tool in await target.list_tools())

    assert asyncio.run(names(remote_server)) == asyncio.run(names(server.mcp))


def test_hash_password_command_prints_a_usable_hash(monkeypatch, capsys):
    from myfitnesspal_mcp import oauth_commands

    answers = iter([PASSWORD, PASSWORD])
    monkeypatch.setattr(oauth_commands.getpass, "getpass", lambda prompt: next(answers))
    assert oauth_commands.run_hash_password() == 0
    printed = capsys.readouterr().out.strip().splitlines()[-1]
    assert PASSWORD not in printed
    assert verify_password(PASSWORD, printed)


@pytest.mark.parametrize(
    "answers", [["short", "short"], [PASSWORD, "a different password"]]
)
def test_hash_password_command_refuses_bad_input(monkeypatch, capsys, answers):
    from myfitnesspal_mcp import oauth_commands

    replies = iter(answers)
    monkeypatch.setattr(oauth_commands.getpass, "getpass", lambda prompt: next(replies))
    assert oauth_commands.run_hash_password() == 1
    assert "scrypt$" not in capsys.readouterr().out
