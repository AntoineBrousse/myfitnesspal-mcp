import argparse
import logging
import sys

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8484


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="myfitnesspal-mcp",
        description="MCP server for MyFitnessPal (stdio by default).",
    )
    parser.add_argument(
        "command",
        nargs="?",
        choices=["serve", "auth", "hash-password", "revoke-tokens"],
        default="serve",
        help="serve (default); auth to connect your MyFitnessPal account; "
        "hash-password to make MFP_AUTH_PASSWORD_HASH for remote OAuth; "
        "revoke-tokens to sign out every remote OAuth client",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="with auth: report whether the saved session works, without prompting",
    )
    parser.add_argument(
        "--clipboard",
        action="store_true",
        help="with auth: wait for the session cookie on the clipboard (macOS) "
        "instead of prompting for a paste",
    )
    parser.add_argument(
        "--http",
        action="store_true",
        help="serve over streamable HTTP instead of stdio",
    )
    parser.add_argument(
        "--host",
        help="HTTP bind host (default 127.0.0.1, or 0.0.0.0 when MFP_PUBLIC_URL "
        "turns on OAuth)",
    )
    parser.add_argument(
        "--port",
        type=int,
        help="HTTP port (default 8484, or $PORT when MFP_PUBLIC_URL turns on OAuth)",
    )
    return parser


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()

    if args.check and args.command != "auth":
        parser.error("--check only applies to the auth command")
    if args.clipboard and (args.command != "auth" or args.check):
        parser.error("--clipboard only applies to the auth command, without --check")

    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)

    if args.command == "auth":
        from .auth_command import run_auth_flow, run_check

        if args.check:
            raise SystemExit(run_check())
        raise SystemExit(run_auth_flow(clipboard=args.clipboard))

    if args.command == "hash-password":
        from .oauth_commands import run_hash_password

        raise SystemExit(run_hash_password())
    if args.command == "revoke-tokens":
        from .oauth_commands import run_revoke_tokens

        raise SystemExit(run_revoke_tokens())

    if args.http:
        _serve_http(args.host, args.port)
    else:
        from .server import mcp

        mcp.run()


def _serve_http(host: str | None, port: int | None) -> None:
    from . import config
    from .db_backup import backup_from_env, backup_lifespan
    from .remote import RemoteConfigError, build_remote_server, remote_auth_from_env

    try:
        remote_auth = remote_auth_from_env()
    except RemoteConfigError as exc:
        raise SystemExit(f"mfp-mcp: {exc}") from None

    backup = backup_from_env()
    server_options = {} if backup is None else {"lifespan": backup_lifespan(backup)}

    if remote_auth is None:
        from .server import create_server, mcp

        server = create_server(**server_options) if server_options else mcp
        server.run(
            transport="streamable-http",
            host=host or DEFAULT_HOST,
            port=port or DEFAULT_PORT,
        )
        return

    server, security = build_remote_server(remote_auth, **server_options)
    # Stateless JSON mode: every request gets one JSON answer and the
    # connection closes. Cloud Run bills CPU while a connection stays open,
    # and long-lived streams cost hours of CPU for a few hundred calls.
    server.run(
        transport="streamable-http",
        host=host or "0.0.0.0",
        port=port or config.port_env() or DEFAULT_PORT,
        transport_security=security,
        stateless_http=True,
        json_response=True,
    )


if __name__ == "__main__":
    main()
