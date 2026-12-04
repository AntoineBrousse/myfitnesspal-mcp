import asyncio
import hmac
import html
import logging
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

from mcp.server.auth.provider import AuthorizationParams
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from .oauth import LOGIN_PATH, LOGIN_REQUEST_SECONDS, PasswordOAuthProvider
from .passwords import LoginThrottle, verify_password

logger = logging.getLogger(__name__)

CSRF_COOKIE = "mfp_login_csrf"


def login_handler(
    provider: PasswordOAuthProvider,
    password_hash: str,
    throttle: LoginThrottle,
) -> Callable[[Request], Awaitable[Response]]:
    secure_cookie = provider.issuer_url.startswith("https://")
    security_headers = _security_headers(provider.redirect_hosts)

    async def handle(request: Request) -> Response:
        if request.method == "GET":
            response = _show_form(request)
        else:
            response = await _submit_form(request)
        response.headers.update(security_headers)
        return response

    def _show_form(request: Request) -> Response:
        request_id = request.query_params.get("request", "")
        pending = provider.pending_login(request_id)
        if pending is None:
            return _expired_page()
        response = _form_page(request_id, pending.csrf_token, pending.params)
        response.set_cookie(
            CSRF_COOKIE,
            pending.csrf_token,
            max_age=LOGIN_REQUEST_SECONDS,
            path=LOGIN_PATH,
            secure=secure_cookie,
            httponly=True,
            samesite="strict",
        )
        return response

    async def _submit_form(request: Request) -> Response:
        form = await request.form()
        request_id = str(form.get("request", ""))
        pending = provider.pending_login(request_id)
        if pending is None:
            return _expired_page()
        expected = pending.csrf_token.encode()
        submitted = str(form.get("csrf", "")).encode()
        cookie = request.cookies.get(CSRF_COOKIE, "").encode()
        if not (
            hmac.compare_digest(submitted, expected)
            and hmac.compare_digest(cookie, expected)
        ):
            logger.warning("Login form rejected: CSRF check failed")
            return _page(
                "Requête refusée", "<p>Rechargez la page de connexion.</p>", 403
            )

        wait = throttle.seconds_locked()
        if wait:
            response = _form_page(
                request_id,
                pending.csrf_token,
                pending.params,
                error=f"Trop d'essais. Réessayez dans {wait} secondes.",
                status_code=429,
            )
            response.headers["Retry-After"] = str(wait)
            return response

        password = str(form.get("password", ""))
        if not await asyncio.to_thread(verify_password, password, password_hash):
            throttle.record_failure()
            logger.warning("Login form rejected: wrong password")
            return _form_page(
                request_id,
                pending.csrf_token,
                pending.params,
                error="Mot de passe incorrect.",
                status_code=401,
            )

        throttle.record_success()
        redirect = provider.approve_login(request_id)
        if redirect is None:
            return _expired_page()
        response = RedirectResponse(redirect, status_code=303)
        response.delete_cookie(CSRF_COOKIE, path=LOGIN_PATH)
        return response

    return handle


def _security_headers(redirect_hosts: frozenset[str]) -> dict[str, str]:
    # Browsers apply form-action to the redirect that follows the POST as
    # well, so the client's redirect hosts are listed next to 'self'.
    form_targets = " ".join(
        ["'self'", *(f"https://{host}" for host in sorted(redirect_hosts))]
    )
    return {
        "Cache-Control": "no-store",
        "Content-Security-Policy": (
            f"default-src 'none'; style-src 'unsafe-inline'; "
            f"form-action {form_targets}; frame-ancestors 'none'; base-uri 'none'"
        ),
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
    }


def _form_page(
    request_id: str,
    csrf_token: str,
    params: AuthorizationParams,
    *,
    error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    destination = urlsplit(str(params.redirect_uri)).hostname or "?"
    error_html = f'<p class="error">{html.escape(error)}</p>' if error else ""
    body = f"""<p>Autoriser <strong>{html.escape(destination)}</strong> à utiliser
votre serveur MyFitnessPal&nbsp;?</p>
{error_html}
<form method="post" action="{LOGIN_PATH}">
<input type="hidden" name="request" value="{html.escape(request_id)}">
<input type="hidden" name="csrf" value="{html.escape(csrf_token)}">
<label>Mot de passe <input type="password" name="password"
autocomplete="current-password" required autofocus></label>
<button type="submit">Autoriser</button>
</form>"""
    return _page("Connexion", body, status_code)


def _expired_page() -> HTMLResponse:
    return _page(
        "Demande expirée",
        "<p>Cette demande de connexion a expiré ou a déjà servi. "
        "Relancez la connexion depuis votre client MCP.</p>",
        400,
    )


def _page(title: str, body: str, status_code: int) -> HTMLResponse:
    document = f"""<!doctype html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)} · mfp-mcp</title>
<style>body{{font-family:system-ui,sans-serif;max-width:26rem;margin:4rem auto;padding:0 1rem}}
input,button{{font-size:1rem;padding:.5rem;margin-top:.5rem;width:100%;box-sizing:border-box}}
.error{{color:#b00020}}</style></head>
<body><h1>{html.escape(title)}</h1>
{body}
</body></html>"""
    return HTMLResponse(document, status_code=status_code)
