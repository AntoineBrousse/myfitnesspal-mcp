from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp, Receive, Scope, Send

from . import config
from .oauth import LOGIN_PATH, PasswordOAuthProvider
from .oauth_login import login_handler
from .oauth_store import OAuthStore
from .passwords import LoginThrottle, is_password_hash
from .server import create_server

MCP_PATH = "/mcp"
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")


class RemoteConfigError(ValueError):
    pass


@dataclass(frozen=True)
class RemoteAuth:
    public_url: str
    password_hash: str
    store_path: Path
    redirect_hosts: frozenset[str]


def remote_auth_from_env() -> RemoteAuth | None:
    """None when neither MFP_PUBLIC_URL nor MFP_AUTH_PASSWORD_HASH is set, which
    keeps `--http` unauthenticated as before. Setting only one of them is an
    error rather than a silent fallback to an open server."""
    public_url = config.public_url()
    password_hash = config.auth_password_hash()
    if public_url is None and password_hash is None:
        return None
    if public_url is None or password_hash is None:
        raise RemoteConfigError(
            "OAuth needs both MFP_PUBLIC_URL and MFP_AUTH_PASSWORD_HASH; "
            f"missing {'MFP_PUBLIC_URL' if public_url is None else 'MFP_AUTH_PASSWORD_HASH'}"
        )
    _check_public_url(public_url)
    if not is_password_hash(password_hash):
        raise RemoteConfigError(
            "MFP_AUTH_PASSWORD_HASH must be the line printed by "
            "`mfp-mcp hash-password`, not the password itself"
        )
    redirect_hosts = config.oauth_redirect_hosts()
    if not redirect_hosts:
        raise RemoteConfigError("MFP_OAUTH_REDIRECT_HOSTS lists no hosts")
    return RemoteAuth(
        public_url=public_url,
        password_hash=password_hash,
        store_path=config.oauth_store_path(),
        redirect_hosts=redirect_hosts,
    )


def _check_public_url(public_url: str) -> None:
    parts = urlsplit(public_url)
    loopback = parts.hostname in LOOPBACK_HOSTS
    if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
        raise RemoteConfigError(
            f"MFP_PUBLIC_URL must start with https:// (got {public_url!r}); "
            "plain http is only accepted for localhost"
        )
    if parts.path or parts.query or parts.fragment or not parts.hostname:
        raise RemoteConfigError(
            f"MFP_PUBLIC_URL must be just scheme and host, like "
            f"https://mfp.example.com (got {public_url!r})"
        )


def build_remote_server(
    auth: RemoteAuth, **server_options: Any
) -> tuple[MCPServer, TransportSecuritySettings]:
    """Returns the OAuth-protected server and the transport security settings
    to run it with."""
    resource_url = f"{auth.public_url}{MCP_PATH}"
    provider = PasswordOAuthProvider(
        OAuthStore(auth.store_path),
        issuer_url=auth.public_url,
        resource_url=resource_url,
        redirect_hosts=auth.redirect_hosts,
    )
    server = create_server(
        # No `subscriptions/listen` (MCP 2026-07-28): the tools never change,
        # and a listen request is a stream the SDK keeps open with pings, even
        # in JSON mode, until Cloud Run's request timeout, billed as CPU time.
        subscriptions=False,
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=auth.public_url,
            resource_server_url=resource_url,
            validate_token_resource=True,
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
        ),
        **server_options,
    )
    server.custom_route(LOGIN_PATH, methods=["GET", "POST"])(
        login_handler(provider, auth.password_hash, LoginThrottle())
    )
    public = urlsplit(auth.public_url)
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[public.netloc],
        allowed_origins=[
            f"{public.scheme}://{public.netloc}",
            *(f"https://{host}" for host in sorted(auth.redirect_hosts)),
        ],
    )
    return server, security


def remote_http_app(
    server: MCPServer, security: TransportSecuritySettings, host: str = "0.0.0.0"
) -> ASGIApp:
    """The ASGI app to serve: stateless MCP with JSON answers, so each request
    gets one response and its connection closes, and no `GET /mcp` stream.

    Cloud Run bills CPU for as long as a request is open. Clients open a GET
    stream for server-to-client messages, which this server never sends, and
    the SDK keeps it open, even when stateless, until the client leaves or the
    request timeout ends it: about an hour of billed CPU per conversation."""
    app = server.streamable_http_app(
        transport_security=security,
        host=host,
        stateless_http=True,
        json_response=True,
    )
    return refuse_get_streams(app)


def refuse_get_streams(app: ASGIApp) -> ASGIApp:
    """Answers `GET /mcp` with 405, the spec's way of saying the server offers
    no SSE stream there. Clients then carry on with POST only."""

    async def wrapped(scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope["method"] in ("GET", "HEAD")
            and scope["path"].rstrip("/") == MCP_PATH
        ):
            await send(
                {
                    "type": "http.response.start",
                    "status": 405,
                    "headers": [(b"allow", b"POST"), (b"content-length", b"0")],
                }
            )
            await send({"type": "http.response.body", "body": b""})
            return
        await app(scope, receive, send)

    return wrapped
