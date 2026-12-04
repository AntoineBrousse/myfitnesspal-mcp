import secrets
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    IdentityAssertionParams,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from .oauth_store import OAuthStore, token_digest

ACCESS_TOKEN_SECONDS = 60 * 60
REFRESH_TOKEN_SECONDS = 30 * 24 * 60 * 60
AUTHORIZATION_CODE_SECONDS = 5 * 60
LOGIN_REQUEST_SECONDS = 10 * 60
MAX_PENDING_LOGINS = 100
LOGIN_PATH = "/login"
OWNER = "owner"


class GrantedAccessToken(AccessToken):
    grant_id: str


class GrantedRefreshToken(RefreshToken):
    grant_id: str


@dataclass
class PendingLogin:
    client_id: str
    params: AuthorizationParams
    csrf_token: str
    expires_at: float


def redirect_host_allowed(uri: str, allowed_hosts: frozenset[str]) -> bool:
    parts = urlsplit(uri)
    return parts.scheme == "https" and (parts.hostname or "") in allowed_hosts


class PasswordOAuthProvider:
    """OAuth authorization server for a single owner who proves themselves with
    a password on this server's own login page (see oauth_login)."""

    def __init__(
        self,
        store: OAuthStore,
        *,
        issuer_url: str,
        resource_url: str,
        redirect_hosts: frozenset[str],
    ):
        self.store = store
        self.issuer_url = issuer_url
        self.resource_url = resource_url
        self.redirect_hosts = redirect_hosts
        self._lock = threading.Lock()
        self._pending: dict[str, PendingLogin] = {}
        self._codes: dict[str, AuthorizationCode] = {}

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        stored = self.store.get_client(client_id)
        if stored is None:
            return None
        return OAuthClientInformationFull.model_validate(stored)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        rejected = [
            str(uri)
            for uri in client_info.redirect_uris or []
            if not redirect_host_allowed(str(uri), self.redirect_hosts)
        ]
        if rejected or not client_info.redirect_uris:
            raise RegistrationError(
                "invalid_redirect_uri",
                f"redirect URIs must be https on one of {sorted(self.redirect_hosts)}; "
                f"refused: {rejected or 'none given'}",
            )
        self.store.save_client(
            client_info.client_id, client_info.model_dump(mode="json")
        )

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        if not redirect_host_allowed(str(params.redirect_uri), self.redirect_hosts):
            raise AuthorizeError("invalid_request", "redirect URI host not allowed")
        if params.resource and not _same_resource(params.resource, self.resource_url):
            raise AuthorizeError(
                "invalid_target",
                f"this server only issues tokens for {self.resource_url}",
            )
        request_id = secrets.token_urlsafe(32)
        with self._lock:
            self._drop_expired_logins()
            if len(self._pending) >= MAX_PENDING_LOGINS:
                raise AuthorizeError(
                    "temporarily_unavailable", "too many sign-ins in progress"
                )
            self._pending[request_id] = PendingLogin(
                client_id=client.client_id,
                params=params,
                csrf_token=secrets.token_urlsafe(32),
                expires_at=time.time() + LOGIN_REQUEST_SECONDS,
            )
        return f"{self.issuer_url}{LOGIN_PATH}?{urlencode({'request': request_id})}"

    def pending_login(self, request_id: str) -> PendingLogin | None:
        with self._lock:
            self._drop_expired_logins()
            return self._pending.get(request_id)

    def approve_login(self, request_id: str) -> str | None:
        """Called once the owner's password checked out. Returns the client's
        redirect URL carrying a fresh one-time code, or None if the sign-in
        request has expired or was already used."""
        with self._lock:
            self._drop_expired_logins()
            pending = self._pending.pop(request_id, None)
            if pending is None:
                return None
            code = secrets.token_urlsafe(32)
            self._codes[token_digest(code)] = AuthorizationCode(
                code=code,
                scopes=pending.params.scopes or [],
                expires_at=time.time() + AUTHORIZATION_CODE_SECONDS,
                client_id=pending.client_id,
                code_challenge=pending.params.code_challenge,
                redirect_uri=pending.params.redirect_uri,
                redirect_uri_provided_explicitly=(
                    pending.params.redirect_uri_provided_explicitly
                ),
                resource=self.resource_url,
                subject=OWNER,
            )
        return construct_redirect_uri(
            str(pending.params.redirect_uri), code=code, state=pending.params.state
        )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        with self._lock:
            now = time.time()
            self._codes = {d: c for d, c in self._codes.items() if c.expires_at >= now}
            code = self._codes.get(token_digest(authorization_code))
        if code is None or code.client_id != client.client_id:
            return None
        return code

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        with self._lock:
            used = self._codes.pop(token_digest(authorization_code.code), None)
        if used is None:
            raise TokenError("invalid_grant", "authorization code already used")
        return self._issue_tokens(client.client_id, authorization_code.scopes)

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> GrantedRefreshToken | None:
        record = self.store.get_token("refresh_tokens", refresh_token)
        if record is None or record["client_id"] != client.client_id:
            return None
        return GrantedRefreshToken(token=refresh_token, subject=OWNER, **record)

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: GrantedRefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        if self.store.take_refresh_token(refresh_token.token) is None:
            raise TokenError("invalid_grant", "refresh token already used or revoked")
        return self._issue_tokens(client.client_id, scopes)

    async def load_access_token(self, token: str) -> GrantedAccessToken | None:
        record = self.store.get_token("access_tokens", token)
        if record is None:
            return None
        return GrantedAccessToken(
            token=token,
            subject=OWNER,
            claims={"iss": self.issuer_url},
            **record,
        )

    async def revoke_token(
        self, token: GrantedAccessToken | GrantedRefreshToken
    ) -> None:
        self.store.revoke_grant(token.grant_id)

    async def exchange_identity_assertion(
        self, client: OAuthClientInformationFull, params: IdentityAssertionParams
    ) -> OAuthToken:
        raise TokenError(
            "unsupported_grant_type", "only authorization_code is supported"
        )

    def _issue_tokens(self, client_id: str, scopes: list[str]) -> OAuthToken:
        access_token = secrets.token_urlsafe(32)
        refresh_token = secrets.token_urlsafe(32)
        now = int(time.time())
        common = {
            "client_id": client_id,
            "scopes": scopes,
            "resource": self.resource_url,
            "grant_id": secrets.token_hex(16),
        }
        self.store.add_tokens(
            {
                "access_tokens": (
                    access_token,
                    {**common, "expires_at": now + ACCESS_TOKEN_SECONDS},
                ),
                "refresh_tokens": (
                    refresh_token,
                    {**common, "expires_at": now + REFRESH_TOKEN_SECONDS},
                ),
            }
        )
        return OAuthToken(
            access_token=access_token,
            expires_in=ACCESS_TOKEN_SECONDS,
            refresh_token=refresh_token,
            scope=" ".join(scopes) or None,
        )

    def _drop_expired_logins(self) -> None:
        now = time.time()
        self._pending = {
            key: pending
            for key, pending in self._pending.items()
            if pending.expires_at >= now
        }


def _same_resource(requested: str, ours: str) -> bool:
    return requested.rstrip("/").lower() == ours.rstrip("/").lower()
