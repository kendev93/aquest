"""Docker 到本地桌面端迁移工具的基础逻辑测试。"""

from __future__ import annotations

import importlib.util
import io
import json
import socket
import stat
import sys
import threading
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "migrate_docker_to_local.py"


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migrate_docker_to_local", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


migrate = _load_module()


def _fake_postgres_root(tmp_path: Path) -> Path:
    root = tmp_path / "postgres"
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True)
    for name in ("postgres", "initdb", "pg_ctl"):
        (bin_dir / name).write_text("", encoding="utf-8")
    return root


def test_resolve_data_dir_prefers_override_then_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    override = tmp_path / "override"
    env_dir = tmp_path / "env"
    monkeypatch.setenv("AQEST_DATA_DIR", str(env_dir))

    assert migrate.resolve_data_dir(str(override)) == override.resolve()
    assert migrate.resolve_data_dir(None) == env_dir.resolve()


def test_build_local_target_reads_config_and_reuses_password(tmp_path: Path) -> None:
    data_dir = tmp_path / "Aquest"
    data_dir.mkdir()
    (data_dir / "config.json").write_text(json.dumps({"postgres_port": 5678}), encoding="utf-8")
    (data_dir / "postgres-password").write_text("p@ss word/?#", encoding="utf-8")

    target = migrate.build_local_target(data_dir, _fake_postgres_root(tmp_path))

    assert target.postgres_port == 5678
    assert target.password == "p@ss word/?#"
    assert target.pgdata_dir == data_dir / "pgdata"
    assert target.runtime_exe is None
    assert "p%40ss%20word%2F%3F%23" in target.dsn()


def test_build_local_target_generates_password_with_private_permissions(tmp_path: Path) -> None:
    data_dir = tmp_path / "Fresh"
    target = migrate.build_local_target(data_dir, _fake_postgres_root(tmp_path))
    password_path = data_dir / "postgres-password"

    assert len(target.password) == 48
    assert password_path.read_text(encoding="utf-8") == target.password
    assert stat.S_IMODE(password_path.stat().st_mode) == 0o600


def test_resolve_postgres_root_accepts_root_or_bin(tmp_path: Path) -> None:
    root = _fake_postgres_root(tmp_path)

    assert migrate.resolve_postgres_root(str(root)) == root
    assert migrate.resolve_postgres_root(str(root / "bin")) == root


def test_resolve_postgres_root_reports_missing_binary(tmp_path: Path) -> None:
    with pytest.raises(migrate.MigrationError, match="找不到本地 AQuest"):
        migrate.resolve_postgres_root(str(tmp_path / "missing"))


def test_tcp_forwarder_proxies_bytes() -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    server_port = int(server.getsockname()[1])
    received: list[bytes] = []

    def echo() -> None:
        connection, _ = server.accept()
        with connection:
            data = connection.recv(1024)
            received.append(data)
            connection.sendall(data.upper())

    thread = threading.Thread(target=echo, daemon=True)
    thread.start()
    try:
        with migrate.TcpForwarder("127.0.0.1", server_port) as forwarder:
            with socket.create_connection(("127.0.0.1", forwarder.port), timeout=3) as client:
                client.sendall(b"hello")
                assert client.recv(1024) == b"HELLO"
        thread.join(timeout=2)
    finally:
        server.close()
    assert received == [b"hello"]


def test_find_source_container_uses_explicit_name(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []

    def fake_docker(*args: str, timeout: float | None = 60) -> str:
        calls.append(args)
        return "true"

    monkeypatch.setattr(migrate, "_docker", fake_docker)
    assert migrate.find_source_container("my-pg") == "my-pg"
    assert calls == [("inspect", "-f", "{{.State.Running}}", "my-pg")]


def test_read_local_postgres_port_rejects_invalid_config(tmp_path: Path) -> None:
    config = tmp_path / "config.json"
    config.write_text('{"postgres_port": 70000}', encoding="utf-8")
    with pytest.raises(migrate.MigrationError, match="postgres_port"):
        migrate.read_local_postgres_port(config)


class _FakeProcess:
    """模拟 Popen 进程对象，供迁移成功路径测试使用。"""

    def poll(self) -> int | None:
        return None


def _prepare_existing_target(tmp_path: Path) -> tuple[Path, object, object]:
    data_dir = tmp_path / "Aquest"
    data_dir.mkdir()
    (data_dir / "config.json").write_text(json.dumps({"postgres_port": 5678}), encoding="utf-8")
    old_pgdata = data_dir / "pgdata"
    old_pgdata.mkdir()
    (old_pgdata / "OLD.txt").write_text("old", encoding="utf-8")
    local = migrate.build_local_target(data_dir, _fake_postgres_root(tmp_path))
    source = migrate.SourceDatabase(
        container="src",
        image="postgres:19.0-alpine",
        user="aquest",
        database="aquest",
        summary="1 MB|1",
    )
    return data_dir, source, local


def test_migrate_keeps_old_pgdata_backup_after_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir, source, local = _prepare_existing_target(tmp_path)

    def fake_init(target: object, log_path: Path) -> None:
        pgdata = getattr(target, "pgdata_dir")
        pgdata.mkdir()
        (pgdata / "NEW.txt").write_text("new", encoding="utf-8")

    monkeypatch.setattr(migrate, "_init_local_cluster", fake_init)
    monkeypatch.setattr(
        migrate, "_start_local_postgres", lambda local, log_path: (_FakeProcess(), io.BytesIO())
    )
    monkeypatch.setattr(migrate, "_stop_local_postgres", lambda local, process: None)
    monkeypatch.setattr(migrate, "_target_psql", lambda *args, **kwargs: "")
    monkeypatch.setattr(
        migrate, "_stream_dump_to_restore", lambda *args, **kwargs: (0, Path(), Path())
    )
    monkeypatch.setattr(migrate, "_verify_restored", lambda *args, **kwargs: "1 MB|1")
    monkeypatch.setattr(migrate, "_run_local_init_db", lambda local, log_path: None)

    migrate.migrate(source, local, source_password=None, yes=True, dry_run=False)

    assert (data_dir / "pgdata" / "NEW.txt").read_text(encoding="utf-8") == "new"
    backups = list(data_dir.glob("pgdata.backup-*"))
    assert len(backups) == 1
    assert (backups[0] / "OLD.txt").read_text(encoding="utf-8") == "old"


def test_migrate_restores_old_pgdata_when_init_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir, source, local = _prepare_existing_target(tmp_path)

    def fail_init(target: object, log_path: Path) -> None:
        raise migrate.MigrationError("initdb failed")

    monkeypatch.setattr(migrate, "_init_local_cluster", fail_init)

    with pytest.raises(migrate.MigrationError, match="initdb failed"):
        migrate.migrate(source, local, source_password=None, yes=True, dry_run=False)

    assert (data_dir / "pgdata" / "OLD.txt").read_text(encoding="utf-8") == "old"
    assert list(data_dir.glob("pgdata.backup-*")) == []
