import hashlib
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class OAuthStore:
    """Registered clients and issued tokens, persisted as JSON.

    Tokens are stored only as SHA-256 digests, so the file can't be replayed
    against the server. The file is re-read whenever it changes on disk, so
    `mfp-mcp revoke-tokens` takes effect on a server that is already running.
    """

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._data: dict[str, dict[str, Any]] = _empty()
        self._loaded_stamp: tuple[int, int] | None = None

    def get_client(self, client_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._fresh()["clients"].get(client_id)

    def save_client(self, client_id: str, client: dict[str, Any]) -> None:
        with self._lock:
            data = self._fresh()
            data["clients"][client_id] = client
            self._write(data)

    def get_token(self, kind: str, token: str) -> dict[str, Any] | None:
        with self._lock:
            record = self._fresh()[kind].get(token_digest(token))
        if record is None or record["expires_at"] < time.time():
            return None
        return record

    def add_tokens(self, records: dict[str, tuple[str, dict[str, Any]]]) -> None:
        """records maps a kind ("access_tokens" or "refresh_tokens") to a
        (token, record) pair."""
        with self._lock:
            data = self._fresh()
            _drop_expired(data)
            for kind, (token, record) in records.items():
                data[kind][token_digest(token)] = record
            self._write(data)

    def take_refresh_token(self, token: str) -> dict[str, Any] | None:
        """Removes and returns a refresh token in one locked step, so a token
        presented twice at once is honoured only once."""
        with self._lock:
            data = self._fresh()
            record = data["refresh_tokens"].pop(token_digest(token), None)
            if record is None:
                return None
            _drop_grant(data, record["grant_id"])
            self._write(data)
        if record["expires_at"] < time.time():
            return None
        return record

    def revoke_grant(self, grant_id: str) -> None:
        with self._lock:
            data = self._fresh()
            _drop_grant(data, grant_id)
            self._write(data)

    def revoke_all(self) -> int:
        with self._lock:
            data = self._fresh()
            count = len(data["access_tokens"]) + len(data["refresh_tokens"])
            data["access_tokens"] = {}
            data["refresh_tokens"] = {}
            self._write(data)
        return count

    def _fresh(self) -> dict[str, dict[str, Any]]:
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            self._data, self._loaded_stamp = _empty(), None
            return self._data
        stamp = (stat.st_mtime_ns, stat.st_size)
        if stamp != self._loaded_stamp:
            loaded = json.loads(self.path.read_text())
            self._data = {**_empty(), **loaded}
            self._loaded_stamp = stamp
        return self._data

    def _write(self, data: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temp_path = tempfile.mkstemp(
            dir=self.path.parent, prefix=".oauth-", suffix=".json"
        )
        try:
            with os.fdopen(descriptor, "w") as handle:
                json.dump(data, handle, indent=2)
            os.replace(temp_path, self.path)
        except BaseException:
            os.unlink(temp_path)
            raise
        stat = self.path.stat()
        self._data, self._loaded_stamp = data, (stat.st_mtime_ns, stat.st_size)


def _empty() -> dict[str, dict[str, Any]]:
    return {"clients": {}, "access_tokens": {}, "refresh_tokens": {}}


def _drop_grant(data: dict[str, dict[str, Any]], grant_id: str) -> None:
    for kind in ("access_tokens", "refresh_tokens"):
        data[kind] = {
            digest: record
            for digest, record in data[kind].items()
            if record["grant_id"] != grant_id
        }


def _drop_expired(data: dict[str, dict[str, Any]]) -> None:
    now = time.time()
    for kind in ("access_tokens", "refresh_tokens"):
        data[kind] = {
            digest: record
            for digest, record in data[kind].items()
            if record["expires_at"] >= now
        }
