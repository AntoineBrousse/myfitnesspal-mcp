import asyncio
import sqlite3
from contextlib import closing

from myfitnesspal_mcp import cli, db_backup
from myfitnesspal_mcp.db_backup import DatabaseBackup, backup_from_env, backup_lifespan


def write_pins(path, *queries):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS pins (query TEXT)")
        conn.executemany("INSERT INTO pins VALUES (?)", [(q,) for q in queries])
        conn.commit()


def read_pins(path):
    with closing(sqlite3.connect(path)) as conn:
        return [row[0] for row in conn.execute("SELECT query FROM pins ORDER BY rowid")]


def make_backup(tmp_path):
    return DatabaseBackup(tmp_path / "local" / "data.db", tmp_path / "mnt" / "data.db")


def test_restore_copies_backup_into_missing_local_database(tmp_path):
    backup = make_backup(tmp_path)
    backup.backup.parent.mkdir()
    write_pins(backup.backup, "oats")

    assert backup.restore() is True
    assert read_pins(backup.database) == ["oats"]


def test_restore_without_backup_starts_empty(tmp_path):
    backup = make_backup(tmp_path)

    assert backup.restore() is False
    assert not backup.database.exists()


def test_restore_never_overwrites_an_existing_local_database(tmp_path):
    backup = make_backup(tmp_path)
    backup.backup.parent.mkdir()
    backup.database.parent.mkdir()
    write_pins(backup.backup, "old")
    write_pins(backup.database, "new")

    assert backup.restore() is False
    assert read_pins(backup.database) == ["new"]


def test_save_writes_a_consistent_copy_and_leaves_no_temp_files(tmp_path):
    backup = make_backup(tmp_path)
    backup.database.parent.mkdir()
    write_pins(backup.database, "oats", "whey")

    assert backup.save() is True
    assert read_pins(backup.backup) == ["oats", "whey"]
    assert sorted(p.name for p in backup.backup.parent.iterdir()) == ["data.db"]
    assert sorted(p.name for p in backup.database.parent.iterdir()) == ["data.db"]


def test_save_failure_is_logged_not_raised(tmp_path, monkeypatch, caplog):
    backup = make_backup(tmp_path)
    backup.database.parent.mkdir()
    write_pins(backup.database, "oats")

    def broken(*_args):
        raise OSError("mount gone")

    monkeypatch.setattr(db_backup.shutil, "copyfile", broken)
    backup.save_logged()
    assert "mount gone" in caplog.text


def test_lifespan_restores_saves_periodically_and_on_shutdown(tmp_path):
    backup = make_backup(tmp_path)
    backup.backup.parent.mkdir()
    write_pins(backup.backup, "restored")

    async def run():
        async with backup_lifespan(backup, interval=0.01)(None):
            assert read_pins(backup.database) == ["restored"]
            write_pins(backup.database, "periodic")
            for _ in range(200):
                await asyncio.sleep(0.01)
                if "periodic" in read_pins(backup.backup):
                    break
            assert read_pins(backup.backup) == ["restored", "periodic"]
            write_pins(backup.database, "at-shutdown")

    asyncio.run(run())
    assert read_pins(backup.backup) == ["restored", "periodic", "at-shutdown"]


def test_shutdown_saves_even_before_first_periodic_backup(tmp_path):
    backup = make_backup(tmp_path)

    async def run():
        async with backup_lifespan(backup, interval=3600)(None):
            backup.database.parent.mkdir()
            write_pins(backup.database, "only-at-shutdown")

    asyncio.run(run())
    assert read_pins(backup.backup) == ["only-at-shutdown"]


def test_backup_from_env_is_none_without_variable(monkeypatch):
    monkeypatch.delenv("MFP_DB_BACKUP_PATH", raising=False)
    assert backup_from_env() is None


def test_backup_from_env_uses_variable_and_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("MFP_DB_BACKUP_PATH", str(tmp_path / "mnt" / "data.db"))
    monkeypatch.setenv("MFP_MCP_DATA_DIR", str(tmp_path / "data"))

    backup = backup_from_env()
    assert backup.backup == tmp_path / "mnt" / "data.db"
    assert backup.database == tmp_path / "data" / "data.db"


def test_http_without_backup_variable_serves_the_unchanged_module_server(
    monkeypatch,
):
    from myfitnesspal_mcp import server

    for name in ("MFP_DB_BACKUP_PATH", "MFP_PUBLIC_URL", "MFP_AUTH_PASSWORD_HASH"):
        monkeypatch.delenv(name, raising=False)
    served = []
    monkeypatch.setattr(server.mcp, "run", lambda **kw: served.append(server.mcp))

    cli._serve_http(None, None)
    assert served == [server.mcp]
    assert server.mcp.settings.lifespan is None


def test_http_with_backup_variable_serves_with_backup_lifespan(tmp_path, monkeypatch):
    from myfitnesspal_mcp import server

    for name in ("MFP_PUBLIC_URL", "MFP_AUTH_PASSWORD_HASH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MFP_DB_BACKUP_PATH", str(tmp_path / "mnt" / "data.db"))
    monkeypatch.setenv("MFP_MCP_DATA_DIR", str(tmp_path / "data"))
    built = []
    real_create = server.create_server

    def create(**options):
        instance = real_create(**options)
        instance.run = lambda **kw: built.append(options)
        return instance

    monkeypatch.setattr(server, "create_server", create)
    monkeypatch.setattr(server.mcp, "run", lambda **kw: built.append("module mcp"))
    cli._serve_http(None, None)
    assert len(built) == 1 and "lifespan" in built[0]
