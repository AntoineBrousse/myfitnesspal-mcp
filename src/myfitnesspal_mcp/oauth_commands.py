import getpass

from . import config
from .oauth_store import OAuthStore
from .passwords import MIN_PASSWORD_LENGTH, hash_password


def run_hash_password() -> int:
    password = getpass.getpass("Password for the OAuth login page: ")
    if len(password) < MIN_PASSWORD_LENGTH:
        print(f"Use at least {MIN_PASSWORD_LENGTH} characters.")
        return 1
    if getpass.getpass("Same password again: ") != password:
        print("The two passwords differ; nothing was printed.")
        return 1
    print("Set MFP_AUTH_PASSWORD_HASH to this line (it is not the password):")
    print(hash_password(password))
    return 0


def run_revoke_tokens() -> int:
    path = config.oauth_store_path()
    count = OAuthStore(path).revoke_all()
    print(f"Revoked {count} token(s) in {path}. Clients must sign in again.")
    return 0
