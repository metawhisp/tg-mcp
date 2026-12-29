"""Configuration: one home directory holds everything the server owns.

Layout of ``$TG_MCP_HOME`` (default ``~/.config/tg-mcp``)::

    config.toml     non-secret settings (access level, send list, folders, http)
    .env            secrets: TG_API_ID, TG_API_HASH, TG_MCP_HTTP_TOKEN (mode 600)
    tg-mcp.session  Telethon session (mode 600)
    state.db        SQLite: mention queue, transcript cache
    audit.jsonl     one line per write attempt
    files/          default download folder
    exports/        default export folder

Secrets come from the process environment first, then from ``.env``.
Nothing in this module ever prints a secret.
"""

from __future__ import annotations

import enum
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

HOME_ENV = "TG_MCP_HOME"
SECRET_KEYS = ("TG_API_ID", "TG_API_HASH", "TG_MCP_HTTP_TOKEN")
DEFAULT_TRANSCRIBE_MODEL = "mlx-community/whisper-large-v3-turbo"

CONFIG_TEMPLATE = """\
# tg-mcp settings. Secrets live in .env next to this file, never here.

[access]
# read   - reading tools only (default)
# draft  - + save_draft (writes into the Telegram input field, sends nothing)
# send   - + send_message, send_file, react, schedule_message
# manage - + edit_message, delete_message (own messages only)
level = "read"
# Chats the send-level tools may write to: "me" (Saved Messages), "@username",
# a numeric chat id, or "*" for any chat. Empty list = nowhere.
send_to = ["me"]
# true = + create_group, add_members, create_invite_link (needs level "send" or higher).
# People can be added to groups in send_to and to groups this server created.
groups = false

[files]
# Relative paths are inside the tg-mcp home folder.
download_dir = "files"
export_dir = "exports"
# Folders send_file may read from. Empty = the download folder only.
send_from = []
max_download_mb = 200

[http]
host = "127.0.0.1"
port = 8765
# Extra browser origins allowed to call the HTTP endpoint (normally none).
allowed_origins = []

[transcribe]
model = "mlx-community/whisper-large-v3-turbo"
# Empty = detect the language per message.
language = ""
"""


class Access(enum.IntEnum):
    READ = 0
    DRAFT = 1
    SEND = 2
    MANAGE = 3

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
    home.mkdir(parents=True, exist_ok=True)
    os.chmod(home, 0o700)


def _resolve_dir(home: Path, value: str | None, default: str) -> Path:
    path = Path(value or default).expanduser()
    return path if path.is_absolute() else home / path


def load_config(home: Path | None = None) -> Config:
    home = (home or default_home()).expanduser()
    data: dict = {}
    cfg_file = home / "config.toml"
    if cfg_file.exists():
        try:
            data = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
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

    access = data.get("access", {})
    files = data.get("files", {})
    http = data.get("http", {})
    transcribe = data.get("transcribe", {})

    send_to = access.get("send_to", ["me"])
    if not isinstance(send_to, list) or not all(isinstance(x, str | int) for x in send_to):
        raise ConfigError("access.send_to must be a list of chat references")

    groups = access.get("groups", False)
    if not isinstance(groups, bool):
        raise ConfigError(f"access.groups must be true or false; got {groups!r}")

    language = str(transcribe.get("language", "") or "").strip() or None

    return Config(
        home=home,
        api_id=api_id,
        api_hash=env.get("TG_API_HASH") or None,
        access=Access.parse(str(access.get("level", "read"))),
        send_to=tuple(str(x).strip() for x in send_to if str(x).strip()),
        groups=groups,
        download_dir=_resolve_dir(home, files.get("download_dir"), "files"),
        export_dir=_resolve_dir(home, files.get("export_dir"), "exports"),
        send_from=tuple(_resolve_dir(home, p, "files") for p in files.get("send_from", []) or []),
        max_download_mb=int(files.get("max_download_mb", 200)),
        http_host=str(http.get("host", "127.0.0.1")),
        http_port=int(http.get("port", 8765)),
        http_token=env.get("TG_MCP_HTTP_TOKEN") or None,
        allowed_origins=tuple(str(o) for o in http.get("allowed_origins", []) or []),
        transcribe_model=str(transcribe.get("model", DEFAULT_TRANSCRIBE_MODEL)),
        transcribe_language=language,
    )
