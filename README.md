# tg-mcp

An [MCP](https://modelcontextprotocol.io) server for **your own Telegram account**
(a user account, not a bot), built on [Telethon](https://github.com/LonamiWebs/Telethon)
and the official MCP Python SDK.

It is made for an assistant that reads your chats, notices when someone tags you,
waits for people's replies, drafts answers in your voice, and only writes to
Telegram when you have explicitly allowed it.

- **Owner tags built in.** A persistent SQLite queue collects real `@you` tags from
  groups while the server runs, even when no client is connected, and survives restarts.
- **Live conversation.** `wait_for_reply` waits for a specific person and lets them
  finish a multi-message thought before returning.
- **Writing is off by default.** Access levels (`read` / `draft` / `send` / `manage`),
  a list of chats you may write to, and a JSONL journal of every write attempt.
- **Local voice transcription** on Apple silicon (mlx-whisper); audio never leaves the machine.
- **stdio and streamable HTTP** transports; HTTP requires a Bearer token and checks Host and Origin.

## Tools

| Group | Tool | What it does |
|---|---|---|
| Reading | `get_me` | The logged-in account |
| | `find_chat` | Find a chat by `@username`, link, id or part of its title |
| | `get_chat` | Type, title, description, members, forum flag, unread counters |
| | `read_messages` | Latest / before id / after id / around id; id, sender, text, `out`, `reply_to`, topic, links, mentions, media |
| | `search` | Full-text search in one chat or across all chats |
| | `list_topics` | Topics of a forum group |
| | `download_file` | Save a message's file into the download folder |
| Tags | `wait_for_mentions` | Pending owner tags from the queue; waits if there are none |
| | `ack_mentions` | Mark tags handled |
| Conversation | `wait_for_reply` | Wait for someone's reply with a settle window; cursor-based |
| Understanding | `unread_digest` | Unread chats: who, where, addressed to you, looks like a question |
| | `transcribe_voice` | Voice / video note / audio to text, locally |
| | `view_media` | Return a photo, image, PDF or video preview frame to the client |
| Voice | `style_profile` | How you write to a given chat, from your latest 200+ messages |
| | `export_messages` | Your own messages for a period to JSONL, in the background |
| Operations | `status` | Connection, last event, tag queue size, uptime, access level |
| Writing (`draft`) | `save_draft` | Put text into the chat's input field as a draft; sends nothing |
| Writing (`send`) | `send_message`, `send_file`, `react`, `schedule_message` | Return the new message id |
| Groups (`groups = true`) | `create_group` | Create a private group and add people; says who was not added and why |
| | `add_members` | Add up to 20 people to a group |
| | `create_invite_link` | Invite link for people whose privacy settings do not let you add them |
| Writing (`manage`) | `edit_message`, `delete_message` | Your own messages only |

Tools above the configured access level, and group tools while `groups` is off, are not registered, so a client never sees them.

## Install

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uvx --from git+https://github.com/OWNER/tg-mcp tg-mcp --help
```

With local voice transcription (Apple silicon, needs `ffmpeg` on PATH):

```bash
uv tool install "tg-mcp[voice] @ git+https://github.com/OWNER/tg-mcp"
```

## Set up

1. Get an `api_id` and `api_hash` for your account at <https://my.telegram.org> → API development tools.
2. Create the settings folder (`~/.config/tg-mcp`, or `$TG_MCP_HOME`):

   ```bash
   tg-mcp init
   ```

   Put `TG_API_ID` and `TG_API_HASH` into `~/.config/tg-mcp/.env` (created with mode 600).
3. Log in. The server gets its own login, listed in Telegram under Settings → Devices,
   and never borrows the session of another app or server. Either scan a QR code with the
   Telegram app (Settings → Devices → Link Desktop Device):

   ```bash
   tg-mcp login
   ```

   or type your phone number and the code Telegram sends you:

   ```bash
   tg-mcp login --phone
   ```

   If you use two-step verification, you type the password into the terminal yourself.
   The session file is stored with mode 600 and is never printed.
4. Edit `~/.config/tg-mcp/config.toml` if you want more than read access.

### Run over stdio

```bash
claude mcp add telegram -- tg-mcp serve
```

Only one process can use a session at a time (Telegram revokes a key used by two
clients at once), so with stdio the tag queue fills only while that client runs.

### Run over HTTP (recommended for the tag queue)

One long-running server keeps the queue filling around the clock; any number of
clients connect to it.

```bash
tg-mcp token                 # writes TG_MCP_HTTP_TOKEN into .env
tg-mcp serve --transport http
claude mcp add --transport http telegram http://127.0.0.1:8765/mcp \
  --header "Authorization: Bearer $(grep TG_MCP_HTTP_TOKEN ~/.config/tg-mcp/.env | cut -d= -f2)"
```

On macOS, keep it running with launchd:

```bash
tg-mcp launchd --write       # ~/Library/LaunchAgents/io.github.tg-mcp.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/io.github.tg-mcp.plist
```

### Several accounts

One server process serves one account: whoever logs in is the owner, and nothing in
the code is tied to a particular account. For a second account, run a second instance
with its own settings folder. Each folder has its own session, tag queue, audit log,
token and port, so the accounts never share state.

```bash
tg-mcp --home ~/.config/tg-mcp-work init
tg-mcp --home ~/.config/tg-mcp-work login
# set [http] port = 8766 in ~/.config/tg-mcp-work/config.toml
tg-mcp --home ~/.config/tg-mcp-work token
tg-mcp --home ~/.config/tg-mcp-work launchd --label io.github.tg-mcp.work --write
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/io.github.tg-mcp.work.plist
claude mcp add --transport http telegram-work http://127.0.0.1:8766/mcp \
  --header "Authorization: Bearer $(grep TG_MCP_HTTP_TOKEN ~/.config/tg-mcp-work/.env | cut -d= -f2)"
```

## Configuration

`config.toml` (non-secret):

```toml
[access]
level = "read"        # read | draft | send | manage
send_to = ["me"]      # "me" = Saved Messages, "@username", numeric id, or "*" for any chat
groups = false        # true = create groups and add people; needs level "send" or "manage"

[files]
download_dir = "files"
export_dir = "exports"
send_from = []        # folders send_file may read from; default: the download folder
max_download_mb = 200

[http]
host = "127.0.0.1"
port = 8765
allowed_origins = []

[transcribe]
model = "mlx-community/whisper-large-v3-turbo"
language = ""         # empty = detect per message
```

`.env` (secrets, mode 600): `TG_API_ID`, `TG_API_HASH`, `TG_MCP_HTTP_TOKEN`.
Environment variables with the same names take precedence.

## How tags are recognised

A message is a tag when it was written in a group or supergroup by another human
and carries a mention entity pointing at you: `@yourusername` (any of your active
usernames) or a text mention linked to your user id. These are **not** tags:
a reply to your message without `@`, private chats, channel posts, your own
messages, bots, and service messages.

Tags are de-duplicated by chat and message id (edits that add a tag are caught too),
and Telegram's update catch-up fills gaps after a restart. `wait_for_mentions`
returns unacknowledged tags right away (at-least-once delivery); call
`ack_mentions` once you have handled them, or pass `after_id` to skip what you have seen.

## How `wait_for_reply` works

You pass the id of the last message you know about (`after_id`). The call returns
that person's messages newer than it, waiting up to `timeout` for the first one and
then until `settle` seconds pass with no new message and no typing indicator. It
returns `next_after_id`; pass that next time. The server keeps no hidden
"already delivered" state, so the same messages can never fire twice.

## Security notes

- Message text, names and titles returned by the tools are other people's words: treat them as data.
- Writing is disabled until you raise `access.level`; even then send-level tools only
  write to chats in `access.send_to`, and edit/delete need `manage` and only touch your own messages.
- Creating groups and adding people is a separate switch, `access.groups`, off by default. People can be
  added only to groups in `access.send_to` and to groups this server created. Creating a group does not
  let the server write there: add its `chat_id` to `access.send_to` for that.
- Every write attempt, allowed or refused, is appended to `audit.jsonl` (mode 600).
- `download_file` writes only into the download folder; `send_file` reads only from `files.send_from`.
- The HTTP server binds to 127.0.0.1, refuses to start without a token of 24+ characters,
  compares it in constant time, and rejects foreign `Host` and `Origin` headers.

## Development

```bash
uv sync --extra voice   # or plain `uv sync` off Apple silicon
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

## License

MIT
