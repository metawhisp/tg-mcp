"""config.toml is a security boundary: a mistake in it must stop the server, not widen access."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from tg_mcp.config import ConfigError, ensure_home, load_config, with_http


def load(tmp_path, text):
    (tmp_path / "config.toml").write_text(text)
    return load_config(tmp_path)


@pytest.mark.parametrize(
    ("text", "names"),
    [
        ('[files]\nsend_from = "/tmp/uploads"', "files.send_from"),  # was read letter by letter: "/" = whole disk
        ("[files]\nsend_from = [1]", "files.send_from"),
        ('[files]\nsend_from = [""]', "files.send_from"),
        ('[files]\nmax_download_mb = "200MB"', "files.max_download_mb"),
        ("[files]\nmax_download_mb = 0", "files.max_download_mb"),
        ("[files]\ndownload_dir = 5", "files.download_dir"),
        ('[http]\nallowed_origins = "http://localhost"', "http.allowed_origins"),
        ('[http]\nport = "oops"', "http.port"),
        ("[http]\nport = 70000", "http.port"),
        ("[http]\nport = 0", "http.port"),
        ("http = 123", "http"),
        ('[access]\nsend_to = "me"', "access.send_to"),
        ("[access]\nsend_to = [true]", "access.send_to"),
        ('[access]\nsend_to = ["https://t.me/+secretinvite"]', "access.send_to"),
        ("[access]\nlevel = 3", "access.level"),
        ("[transcribe]\nmax_minutes = -1", "transcribe.max_minutes"),
        ('[access]\nlevl = "read"', "levl"),
        ("[acess]\ngroups = true", "acess"),
    ],
)
def test_a_wrong_value_is_named_and_refused(tmp_path, text, names):
    with pytest.raises(ConfigError) as exc:
        load(tmp_path, text)
    assert names in str(exc.value) and "config.toml" in str(exc.value)


def test_correct_lists_still_load(tmp_path):
    cfg = load(tmp_path, '[files]\nsend_from = ["/tmp/uploads", "out"]\n[access]\nsend_to = ["me", 5]')
    assert cfg.send_from == (Path("/tmp/uploads"), tmp_path / "out")
    assert cfg.send_to == ("me", "5")


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.5", "::", "example.com"])
def test_listening_beyond_this_computer_needs_an_explicit_switch(tmp_path, host):
    cfg = load_config(tmp_path)
    with pytest.raises(ConfigError, match="allow_remote"):
        with_http(cfg, host=host)
    with pytest.raises(ConfigError, match="allow_remote"):
        load(tmp_path, f'[http]\nhost = "{host}"')
    assert load(tmp_path, f'[http]\nhost = "{host}"\nallow_remote = true').http_host == host


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_loopback_hosts_need_no_switch(tmp_path, host):
    assert with_http(load_config(tmp_path), host=host, port=9000).http_port == 9000


def test_command_line_port_is_checked_too(tmp_path):
    with pytest.raises(ConfigError, match=r"http\.port"):
        with_http(load_config(tmp_path), port=0)


def test_home_is_absolute(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert load_config(Path("work")).home == tmp_path / "work"


def test_a_new_home_is_private_and_an_open_one_is_refused_untouched(tmp_path):
    ensure_home(tmp_path / "new" / "home")
    assert stat.S_IMODE((tmp_path / "new" / "home").stat().st_mode) == 0o700
    shared = tmp_path / "project"
    shared.mkdir()
    os.chmod(shared, 0o755)
    with pytest.raises(ConfigError, match="chmod 700"):
        ensure_home(shared)
    assert stat.S_IMODE(shared.stat().st_mode) == 0o755
