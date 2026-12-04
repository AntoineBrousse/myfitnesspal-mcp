import asyncio
import logging
import os
import shutil
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, closing
from pathlib import Path
from typing import Any

from . import config

logger = logging.getLogger(__name__)

BACKUP_INTERVAL_SECONDS = 300


class DatabaseBackup:
    """Keeps a copy of the local SQLite cache on durable storage, such as a
    Cloud Storage bucket mounted with gcsfuse. The live database stays on local
    disk because SQLite needs file locking, which bucket mounts don't provide;
    the snapshot is taken locally and only finished files reach the mount."""

    def __init__(self, database: Path, backup: Path):
        self.database = database
        self.backup = backup

    def restore(self) -> bool:
        if not self.backup.exists():
            logger.info("No database backup at %s yet; starting empty", self.backup)
            return False
        if self.database.exists():
            logger.info(
                "Local database %s already exists; not restoring over it",
                self.database,
            )
            return False
        self.database.parent.mkdir(parents=True, exist_ok=True)
        staging = self.database.with_name(self.database.name + ".restore")
        shutil.copyfile(self.backup, staging)
        os.replace(staging, self.database)
        logger.info("Restored database from %s", self.backup)
        return True

    def save(self) -> bool:
        if not self.database.exists():
            return False
        snapshot = self.database.with_name(self.database.name + ".snapshot")
        with (
            closing(sqlite3.connect(self.database)) as source,
            closing(sqlite3.connect(snapshot)) as target,
        ):
            source.backup(target)
        self.backup.parent.mkdir(parents=True, exist_ok=True)
        staging = self.backup.with_name(self.backup.name + ".tmp")
        shutil.copyfile(snapshot, staging)
        os.replace(staging, self.backup)
        snapshot.unlink()
        logger.info("Saved database backup to %s", self.backup)
        return True

    def save_logged(self) -> None:
        """A failed backup must not take the server down; the next one retries."""
        try:
            self.save()
        except (OSError, sqlite3.Error) as exc:
            logger.warning("Database backup to %s failed: %s", self.backup, exc)


def backup_from_env() -> DatabaseBackup | None:
    path = config.db_backup_path()
    if path is None:
        return None
    return DatabaseBackup(config.database_path(), path)


def backup_lifespan(
    backup: DatabaseBackup, interval: float = BACKUP_INTERVAL_SECONDS
) -> Callable[[Any], AbstractAsyncContextManager[dict]]:
    @asynccontextmanager
    async def lifespan(_server: Any) -> AsyncIterator[dict]:
        await asyncio.to_thread(backup.restore)
        periodic = asyncio.create_task(_save_every(backup, interval))
        try:
            yield {}
        finally:
            periodic.cancel()
            try:
                await periodic
            except asyncio.CancelledError:
                pass
            await asyncio.to_thread(backup.save_logged)

    return lifespan


async def _save_every(backup: DatabaseBackup, interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        await asyncio.to_thread(backup.save_logged)
