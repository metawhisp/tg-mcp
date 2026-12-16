from __future__ import annotations

import os
import stat

import pytest

from tg_mcp.config import Access, ConfigError, load_config, read_env_file, write_env_value
from tg_mcp.guard import AuditLog, Denied, SendList, inside, safe_filename, unique_path


def test_defaults_are_read_only(tmp_path, monkeypatch):
    for key in ("TG_API_ID", "TG_API_HASH", "TG_MCP_HTTP_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    cfg = load_config(tmp_path)
    assert cfg.access is Access.READ
    assert cfg.send_to == ("me",)
    assert cfg.download_dir == tmp_path / "files"
    assert cfg.http_host == "127.0.0.1"
    with pytest.raises(ConfigError):
        cfg.require_api()


def test_env_file_and_environment_precedence(tmp_path, monkeypatch):
    monkeypatch.delenv("TG_API_HASH", raising=False)
    (tmp_path / ".env").write_text('TG_API_ID=123\nexport TG_API_HASH="abc"\n# comment\n')
    monkeypatch.setenv("TG_API_ID", "456")
    cfg = load_config(tmp_path)
    assert cfg.require_api() == (456, "abc")


def test_config_file_values(tmp_path):
    (tmp_path / "config.toml").write_text(
        '[access]\nlevel = "send"\nsend_to = ["me", "@friend", -100123]\n'
        '[files]\ndownload_dir = "/tmp/dl"\n[http]\nport = 9999\n[transcribe]\nlanguage = "ru"\n'
    )
    cfg = load_config(tmp_path)
    assert cfg.access is Access.SEND
    assert cfg.send_to == ("me", "@friend", "-100123")
    assert str(cfg.download_dir) == "/tmp/dl"
    assert cfg.http_port == 9999
    assert cfg.transcribe_language == "ru"


def test_bad_access_level(tmp_path):
    (tmp_path / "config.toml").write_text('[access]\nlevel = "admin"\n')
    with pytest.raises(ConfigError):
        load_config(tmp_path)


def test_write_env_value_keeps_other_lines_and_is_private(tmp_path):
    env = tmp_path / ".env"
    env.write_text("TG_API_ID=1\nTG_MCP_HTTP_TOKEN=old\n")
    write_env_value(env, "TG_MCP_HTTP_TOKEN", "new")
    assert read_env_file(env) == {"TG_API_ID": "1", "TG_MCP_HTTP_TOKEN": "new"}
    assert stat.S_IMODE(os.stat(env).st_mode) == 0o600


def test_inside_blocks_traversal_and_symlinks(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "ok.txt").write_text("x")
    assert inside(root / "ok.txt", (root,)) == (root / "ok.txt").resolve()
    with pytest.raises(Denied):
        inside(root / ".." / "secret", (root,))
    outside = tmp_path / "outside.txt"
    outside.write_text("x")
    (root / "link").symlink_to(outside)
    with pytest.raises(Denied):
        inside(root / "link", (root,))


def test_safe_filename_and_unique_path(tmp_path):
    assert safe_filename("../../etc/passwd", "f") == "passwd"
    assert safe_filename("", "fallback.bin") == "fallback.bin"
    assert safe_filename("отчёт: итог?.pdf", "f") == "отчёт_ итог_.pdf"
    first = unique_path(tmp_path, "a.txt")
    first.write_text("x")
    assert unique_path(tmp_path, "a.txt").name == "a (1).txt"


async def test_send_list_resolves_entries_and_retries_failures():
    calls = []

    async def resolve(ref):
        calls.append(ref)
        if ref == "@gone":
            raise ValueError("nope")
        return {"me": 1, "@friend": 2}[ref]

    sl = SendList(("me", "@friend", "@gone"))
    assert await sl.allows(1, resolve)
    assert await sl.allows(2, resolve)
    assert not await sl.allows(3, resolve)
    assert calls.count("@gone") == 3 and calls.count("me") == 1
    assert await SendList(("*",)).allows(42, resolve)
    assert not await SendList(()).allows(1, resolve)


def test_audit_log_is_jsonl_and_private(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl")
    log.write("send_message", ok=True, chat_id=5, text="привет", result={"message_id": 9})
    log.write("send_message", ok=False, chat_id=6, denied="not in access.send_to")
    lines = (tmp_path / "audit.jsonl").read_text().splitlines()
    assert len(lines) == 2 and '"привет"' in lines[0]
    assert stat.S_IMODE(os.stat(tmp_path / "audit.jsonl").st_mode) == 0o600


def test_download_folder_is_created_owner_only(tmp_path):
    import stat

    from tg_mcp.guard import unique_path

    target = tmp_path / "a" / "files"
    unique_path(target, "x.jpg")
    assert stat.S_IMODE(target.stat().st_mode) == 0o700


def test_private_dir_leaves_an_existing_folder_alone(tmp_path):
    import os
    import stat

    from tg_mcp.guard import private_dir

    chosen = tmp_path / "Downloads"
    chosen.mkdir()
    os.chmod(chosen, 0o755)
    private_dir(chosen)
    assert stat.S_IMODE(chosen.stat().st_mode) == 0o755
