"""Configuration: one home directory holds everything the server owns.

Layout of ``$TG_MCP_HOME`` (default ``~/.config/tg-mcp``)::

    config.toml     non-secret settings (access level, send list, folders, http)
    .env            secrets: TG_API_ID, TG_API_HASH, TG_MCP_HTTP_TOKEN (mode 600)
    tg-mcp.session  Telethon session (mode 600)
    state.db        SQLite: account id, mention queue, transcript cache, whom send_to names mean
    audit.jsonl     journal of writes: what was asked, whether it happened
    files/          default download folder
    exports/        default export folder

Secrets come from the process environment first, then from ``.env``.
Nothing in this module ever prints a secret.
"""

from __future__ import annotations

import enum
import ipaddress
import os
import re
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

HOME_ENV = "TG_MCP_HOME"
SECRET_KEYS = ("TG_API_ID", "TG_API_HASH", "TG_MCP_HTTP_TOKEN")
DEFAULT_TRANSCRIBE_MODEL = "mlx-community/whisper-large-v3-turbo"

CONFIG_TEMPLATE = """\
# tg-mcp settings. Secrets live in .env next to this file, never here.

[access]
# read   - reading tools only (default)
# draft  - + save_draft (writes into the Telegram input field, sends nothing)
# send   - + send_message, send_file, react, schedule_message, forward_messages, mark_read, polls,
#          stickers, albums, pins, bot buttons
# manage - + edit_message, delete_message (own messages only)
# full   - + everything else an account can do: moderation, profile, contacts, folders,
#          privacy, stories, joining and leaving. Money, the password, the phone number,
#          logins and deleting the account stay closed at every level.
level = "read"
# Chats the tools may write to: "me" (Saved Messages), a numeric chat id,
# "@username", or "*" for any chat. Empty list = nowhere. A @username is looked up once
# and then keeps meaning that account, even if somebody else takes the name later.
# What only you see (folders, muting, contacts) and your profile need only the level.
# send_after_yes may write elsewhere: one message, after you answer "yes" in Saved Messages.
send_to = ["me"]
# true = + create_group, add_members, set_admin, create_invite_link (needs level "send"
# or higher). They work on groups in send_to and on groups this server created.
groups = false

[tools]
# Everyday tools are always listed. The rest, and every other action of Telegram, are found
# with find_action. true = list each of them as a tool of its own: hundreds of tools, only for
# clients that load tool descriptions on demand.
show_all = false

[files]
# Relative paths are inside the tg-mcp home folder.
download_dir = "files"
export_dir = "exports"
# List of folders send_file may read from. Empty = the download folder only.
send_from = []
max_download_mb = 200

[http]
host = "127.0.0.1"
port = 8765
# Extra browser origins allowed to call the HTTP endpoint (normally none).
allowed_origins = []
# Needed when host is an address other computers can reach (give the address itself,
# not 0.0.0.0). The traffic is not encrypted.
allow_remote = false

[transcribe]
model = "mlx-community/whisper-large-v3-turbo"
# Empty = detect the language per message.
language = ""
# Longer recordings are transcribed up to this point.
max_minutes = 120
"""


class Access(enum.IntEnum):
    READ = 0
    DRAFT = 1
    SEND = 2
    MANAGE = 3
    FULL = 4

    @classmethod
    def parse(cls, value: str) -> Access:
        try:
            return cls[value.strip().upper()]
        except KeyError:
            allowed = ", ".join(m.name.lower() for m in cls)
            raise ConfigError(f"access.level must be one of: {allowed}; got {value!r}") from None


class ConfigError(Exception):
    """The configuration cannot be used."""


@dataclass(frozen=True)
class Config:
    home: Path
    api_id: int | None = None
    api_hash: str | None = None
    access: Access = Access.READ
    send_to: tuple[str, ...] = ("me",)
    groups: bool = False
    show_all: bool = False
    download_dir: Path = field(default_factory=Path)
    export_dir: Path = field(default_factory=Path)
    send_from: tuple[Path, ...] = ()
    max_download_mb: int = 200
    http_host: str = "127.0.0.1"
    http_port: int = 8765
    http_token: str | None = None
    allowed_origins: tuple[str, ...] = ()
    transcribe_model: str = DEFAULT_TRANSCRIBE_MODEL
    transcribe_language: str | None = None
    transcribe_max_minutes: int = 120
    allow_remote: bool = False

    @property
    def session_path(self) -> Path:
        return self.home / "tg-mcp.session"

    @property
    def lock_path(self) -> Path:
        return self.home / "session.lock"

    @property
    def state_db(self) -> Path:
        return self.home / "state.db"

    @property
    def audit_path(self) -> Path:
        return self.home / "audit.jsonl"

    @property
    def env_path(self) -> Path:
        return self.home / ".env"

    @property
    def config_path(self) -> Path:
        return self.home / "config.toml"

    @property
    def tmp_dir(self) -> Path:
        return self.home / "tmp"

    @property
    def send_roots(self) -> tuple[Path, ...]:
        return self.send_from or (self.download_dir,)

    def require_api(self) -> tuple[int, str]:
        if not self.api_id or not self.api_hash:
            raise ConfigError(
                f"TG_API_ID and TG_API_HASH are not set. Get them at https://my.telegram.org "
                f"and put them in {self.env_path} or the environment."
            )
        return self.api_id, self.api_hash


def default_home() -> Path:
    explicit = os.environ.get(HOME_ENV)
    if explicit:
        return Path(explicit).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "tg-mcp"


def read_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines. Quotes around the value are stripped."""
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return values
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key] = value
    return values


def write_env_value(path: Path, key: str, value: str) -> None:
    """Set one KEY=VALUE in an env file, keeping other lines; file mode 600."""
    lines: list[str] = []
    if path.exists():
        lines = path.read_text(encoding="utf-8").splitlines()
    out, replaced = [], False
    for line in lines:
        if line.strip().removeprefix("export ").partition("=")[0].strip() == key:
            out.append(f"{key}={value}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(f"{key}={value}")
    write_private(path, "\n".join(out) + "\n")


def write_private(path: Path, text: str) -> None:
    """Write a file readable only by the owner (mode 600), atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def ensure_home(home: Path) -> None:
    """Create the settings folder for the owner only. An existing folder is never re-moded:
    `--home .` must not lock other people out of a shared project."""
    if not home.is_dir():
        home.mkdir(parents=True, mode=0o700)
        os.chmod(home, 0o700)
    elif home.stat().st_mode & 0o077:
        raise ConfigError(
            f"{home} can be opened by other users of this computer, and it holds the Telegram session. "
            f"Use a folder just for tg-mcp, or run: chmod 700 '{home}'"
        )


def _resolve_dir(home: Path, value: str | None, default: str) -> Path:
    path = Path(value or default).expanduser()
    return path if path.is_absolute() else home / path


class _Table:
    """One [table] of config.toml. A wrong type or an unknown name is an error: a setting
    that silently means something else is worse than a server that does not start."""

    def __init__(self, data: dict[str, Any], name: str):
        self.name = name
        self.values = data.pop(name, {})
        if not isinstance(self.values, dict):
            raise ConfigError(f"[{name}] must be a table")

    def take(self, key: str, default: Any, kind: type, wanted: str) -> Any:
        value = self.values.pop(key, default)
        if not isinstance(value, kind) or (isinstance(value, bool) and kind is not bool):
            raise ConfigError(f"{self.name}.{key} must be {wanted}; got {value!r}")
        return value

    def text(self, key: str, default: str) -> str:
        return self.take(key, default, str, "text in quotes").strip()

    def flag(self, key: str) -> bool:
        return self.take(key, False, bool, "true or false")

    def number(self, key: str, default: int, low: int, high: int) -> int:
        value = self.take(key, default, int, "a number")
        if not low <= value <= high:
            raise ConfigError(f"{self.name}.{key} must be between {low} and {high}; got {value}")
        return value

    def items(self, key: str, default: list, kinds: Any = str) -> tuple[str, ...]:
        values = self.take(key, default, list, 'a list, like ["one", "two"]')
        for v in values:
            if isinstance(v, bool) or not isinstance(v, kinds) or not str(v).strip():
                raise ConfigError(f"{self.name}.{key} has an entry that cannot be used: {v!r}")
        return tuple(str(v).strip() for v in values)

    def finish(self) -> None:
        if self.values:
            raise ConfigError(f"unknown setting: {self.name}.{next(iter(self.values))}")


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def with_http(cfg: Config, host: str | None = None, port: int | None = None) -> Config:
    """The configuration with the HTTP address set, checked the same way wherever it came from."""
    cfg = replace(
        cfg,
        http_host=cfg.http_host if host is None else host,
        http_port=cfg.http_port if port is None else port,
    )
    if not 1 <= cfg.http_port <= 65535:
        raise ConfigError(f"http.port must be between 1 and 65535; got {cfg.http_port}")
    if not cfg.allow_remote and not is_loopback(cfg.http_host):
        raise ConfigError(
            f"http.host {cfg.http_host} can be reached from other computers, and the traffic is not encrypted. "
            "Use 127.0.0.1, or set [http] allow_remote = true if something else protects the connection"
        )
    return cfg


def load_config(home: Path | None = None) -> Config:
    home = (home or default_home()).expanduser().absolute()
    cfg_file = home / "config.toml"
    data: dict[str, Any] = {}
    if cfg_file.exists():
        try:
            data = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
            raise ConfigError(f"{cfg_file}: {exc}") from exc

    env = read_env_file(home / ".env")
    for key in SECRET_KEYS:
        if os.environ.get(key):
            env[key] = os.environ[key]

    api_id: int | None = None
    if env.get("TG_API_ID"):
        try:
            api_id = int(env["TG_API_ID"])
        except ValueError:
            raise ConfigError("TG_API_ID must be a number") from None

    secrets = {
        "api_id": api_id,
        "api_hash": env.get("TG_API_HASH") or None,
        "http_token": env.get("TG_MCP_HTTP_TOKEN") or None,
    }
    try:
        return replace(_from_toml(home, data), **secrets)
    except ConfigError as exc:
        raise ConfigError(f"{cfg_file}: {exc}") from None


def _from_toml(home: Path, data: dict[str, Any]) -> Config:
    access, files = _Table(data, "access"), _Table(data, "files")
    http, transcribe = _Table(data, "http"), _Table(data, "transcribe")
    tools = _Table(data, "tools")
    if data:
        raise ConfigError(f"unknown section: {next(iter(data))}")

    send_to = access.items("send_to", ["me"], str | int)
    for entry in send_to:
        if re.search(r"/(\+|joinchat/)", entry):
            raise ConfigError(
                "access.send_to has an invite link, which lets anybody join; "
                "use the numeric chat id (find_chat shows it)"
            )
    cfg = Config(
        home=home,
        access=Access.parse(access.text("level", "read")),
        send_to=send_to,
        groups=access.flag("groups"),
        show_all=tools.flag("show_all"),
        download_dir=_resolve_dir(home, files.text("download_dir", "files"), "files"),
        export_dir=_resolve_dir(home, files.text("export_dir", "exports"), "exports"),
        send_from=tuple(_resolve_dir(home, p, "files") for p in files.items("send_from", [])),
        max_download_mb=files.number("max_download_mb", 200, 1, 4096),
        http_host=http.text("host", "127.0.0.1"),
        http_port=http.number("port", 8765, 1, 65535),
        allowed_origins=http.items("allowed_origins", []),
        allow_remote=http.flag("allow_remote"),
        transcribe_model=transcribe.text("model", DEFAULT_TRANSCRIBE_MODEL),
        transcribe_language=transcribe.text("language", "") or None,
        transcribe_max_minutes=transcribe.number("max_minutes", 120, 1, 1440),
    )
    for table in (access, files, http, transcribe, tools):
        table.finish()
    return with_http(cfg)
