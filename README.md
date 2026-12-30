# tg-mcp

An [MCP](https://modelcontextprotocol.io) server for **your own Telegram account**: a user
account, not a bot. Built on [Telethon](https://codeberg.org/Lonami/Telethon) and the official
MCP Python SDK.

Your assistant can read your chats, notice when someone tags you, wait for people's replies,
listen to voice messages and draft answers in your voice. It can do nearly everything else a
Telegram account can, and writes only where you have allowed it.

- **Your tags, around the clock.** Real `@you` tags from groups go into a queue on disk while
  the server runs, even when no client is connected.
- **Live conversation.** `wait_for_reply` waits for a person and lets them finish a thought
  that takes several messages.
- **Channel radar.** The same news in many of your channels becomes one story: who had it first,
  who picked it up and how fast, and which posts took off compared with what is usual there.
- **Who owes whom.** Questions you have not answered, promises you have not kept, and the same
  from the other side.
- **"You did not write this."** A draft is compared with your own messages in that very chat.
- **Your "yes" from the phone.** The exact text and the recipient come to your Saved Messages,
  and the message goes out only when you answer "yes".
- **Read-only until you say otherwise.** Five access levels, a list of chats it may write to,
  and a journal line before every write.
- **Private voice transcription** on Apple silicon: the audio never leaves your Mac.
- **stdio and HTTP.** HTTP needs a token and refuses foreign web pages.

> [!IMPORTANT]
> This is an unofficial client. Telegram
> [watches accounts that use its API this way](https://core.telegram.org/api/obtaining_api_id)
> and bans them for spam and flooding. Do not use it for mass messages or invitations.
> Whatever a tool returns goes to the AI provider behind your client.

## Quick start

You need macOS or Linux (on Windows: WSL) and [uv](https://docs.astral.sh/uv/getting-started/installation/).

**1. Install**

```bash
uv tool install git+https://github.com/metawhisp/tg-mcp
```

If the `tg-mcp` command is not found afterwards, run `uv tool update-shell` and open a new terminal.

**2. Create the settings folder**, `~/.config/tg-mcp`:

```bash
tg-mcp init
```

**3. Add your API credentials.** Get `api_id` and `api_hash` at <https://my.telegram.org> →
API development tools, and put them into `~/.config/tg-mcp/.env`:

```ini
TG_API_ID=1234567
TG_API_HASH=0123456789abcdef0123456789abcdef
```

**4. Log in** by scanning a QR code with your phone (Settings → Devices → Link Desktop Device):

```bash
tg-mcp login
```

Or with your phone number and the code Telegram sends you: `tg-mcp login --phone`. The server
gets a login of its own, which you can see and end in Telegram under Settings → Devices.

**5. Connect a client**

| Client | How |
|---|---|
| Claude Code | `claude mcp add --scope user telegram -- tg-mcp serve` |
| Codex | `codex mcp add telegram -- tg-mcp serve` |
| Claude Desktop, Cursor and others | the JSON below, in the client's MCP settings |

```json
{
  "mcpServers": {
    "telegram": { "command": "/full/path/to/tg-mcp", "args": ["serve"] }
  }
}
```

`which tg-mcp` prints the full path; desktop apps do not see your terminal's `PATH`.

Now ask: *“What did I miss in Telegram today?”*

Only one process may use a login at a time, or Telegram revokes it. To use several clients at
once, or to collect tags around the clock, run [one server over HTTP](#one-server-for-all-clients).

## Letting it write

Out of the box the server can only read. Edit `~/.config/tg-mcp/config.toml` and restart it:

```toml
[access]
level = "send"
send_to = ["me", "@friend", -1001234567890]
```

| `level` | Adds |
|---|---|
| `read` | reading only (the default) |
| `draft` | putting a draft into any chat's input field; you press send yourself |
| `send` | messages, files, reactions and scheduled messages, only in the chats of `send_to` |
| `manage` | editing and deleting your own messages, in the same chats |
| `full` | everything else an account can do: moderation, folders, contacts, profile, privacy, stories, joining and leaving |

- `send_to` covers whatever other people can see happen in a chat: a message, a vote, a read mark,
  a ban, a new contact. What only you see (a muted chat, a folder, a contact's name) needs only the
  level, and so does your own profile.
- `"me"` is your Saved Messages. `"*"` is every chat: an assistant misled by a message it has
  read could then write to anybody.
- A `@username` is looked up once and then keeps meaning that account, even if the name is later
  taken by somebody else. A numeric id (`find_chat` shows it) is the surest.
- `groups = true` adds creating groups, adding people and appointing admins. It works in the
  groups of `send_to` and in groups the server has created. To write messages into a new group,
  add its id to `send_to`.

Tools above your level are not offered to the client at all.

### Ask me first

`send_after_yes` writes to a chat that is not in `send_to`, one message at a time, each with your
consent. It needs `level = "send"` and `"me"` in `send_to`.

1. The assistant proposes a text. A reminder with the recipient and the exact text arrives in your
   Saved Messages, so your phone can notify you.
2. Answer that message with "yes" before the time it names, and it goes out. (Under a Russian text
   the question is in Russian and the word is «да».) "No" or silence sends nothing. Any other
   answer, even "ok", sends nothing either and goes back to the assistant as a comment.

While a question is open, the server writes nothing else into Saved Messages, so the assistant
cannot answer for you. Another program signed in to your account could: Telegram shows its messages
and yours the same way.

## Tools

Your client sees the everyday tools below. The rest are found with `find_action`.

| | Tool | What it does |
|---|---|---|
| **Reading** | `read_messages` | Latest, before, after or around a message |
| | `search` | Full text, in one chat or all of them |
| | `list_chats` | Your chats by type and last activity, e.g. every channel that posted today |
| | `find_chat`, `get_chat`, `list_topics` | Find a chat; its details; the topics of a forum |
| | `unread_digest` | Unread chats: who, where, whether it is addressed to you or asks you something |
| | `view_media` | Shows a photo, an image, a PDF or a video's preview frame |
| | `transcribe_voice` | Voice message, video note or audio to text, on your Mac |
| | `message_details` | Link, views, reactions and who left them, who has read it, poll results, buttons |
| | `list_members` | Members, admins, bots, banned and restricted people of a group |
| | `chat_stats` | How a channel or group is doing: Telegram's statistics, if you may see them, and numbers measured over the last 100 posts |
| | `download_file` | Saves a file into the download folder |
| **Overview** | `channel_radar` | One story across your channels; posts that took off |
| | `open_loops`, `close_loop` | Who waits for whose answer in private chats; settle an item |
| | `dossier` | One person on a page: profile, common chats, who writes more and answers faster, open questions, links |
| **Tags** | `wait_for_mentions`, `ack_mentions` | Tags waiting for you; mark them handled |
| **Conversation** | `wait_for_reply` | Waits for a person's reply |
| **Your voice** | `style_profile` | How you write to a given chat, measured on your own messages |
| | `check_draft` | What in a draft you hardly ever do in that chat, with numbers |
| | `export_messages` | Your own messages for a period, or whole chats you name, to a JSONL file |
| **`draft`** | `save_draft` | Puts text into a chat's input field |
| **`send`** | `send_message`, `send_file`, `react`, `schedule_message`, `forward_messages`, `mark_read` | |
| | `send_after_yes` | [Asks you first](#ask-me-first) |
| **`manage`** | `edit_message`, `delete_message` | Your own messages only |
| **`groups`** | `create_group`, `add_members`, `create_invite_link` | Up to 20 people a call; says who was not added and why |
| | `set_admin` | Gives a member exactly the rights you name, or takes them away |
| **`full`** | `set_chat_state` | Mute, archive, pin, mark as unread |
| **Everything else** | `find_action`, `describe_action` | Look for an action in plain words; see what it takes |
| | `read_action`, `run_action` | Call one that only reads; call one that changes something |
| **Service** | `get_me`, `status` | The account; connection, queue, exports, access level |

**The tools found by search**, by the level they need:

| | |
|---|---|
| `read` | drafts, scheduled messages, folders, contacts, blocked people, stories and who saw yours, stickers, saved GIFs, frames of a video, invite links, join requests, admin log, privacy, devices, translation, summaries |
| `send` | polls, votes, albums, voice messages, places, stickers and GIFs, pins, bot buttons, cancelling a scheduled message |
| `full` | stories, folders, contacts, blocking, joining and leaving, bans and mutes, join requests, topics, the look and rules of a chat, privacy, profile |

**And plain Telegram methods.** Of the 856 methods of the Telegram API that Telethon 1.46 knows,
572 can be called by name through `read_action` and `run_action`, with the same levels, send list
and journal. The others are closed whatever the settings say: payments, stars and gifts for money,
the password, the phone number, logins, deleting the account, mini apps, calls, secret chats, and
what only bots or the Telegram apps themselves need. A method added to Telegram later stays closed
until somebody has looked at it. The whole list is in [methods.txt](src/tg_mcp/methods.txt).

If your client loads tool descriptions on demand, `tools.show_all = true` lists every action as a
tool of its own.

**What counts as a tag:** a message in a group, not from a bot, with your `@username` or a
mention linked to your account. A plain reply to you is not a tag. If the author edits the tag
away before you handle it, it leaves the queue.

**How waiting works:** you pass the id of the last message you know and get `next_after_id` for
the next call. The server remembers nothing in between, so no message comes twice.

**How the overview tools decide.** `channel_radar` joins posts that repeat one another, link to
the same page or share enough rare words. `open_loops` goes by question marks and by words of
asking and promising, in Russian and English. Both are guesses, computed on your computer without
a language model, and each item says what it rests on. Nothing gets marked as read. The radar
needs a bit over a minute for 150 channels.

## What it does not do

- Secret chats: Telethon cannot open them.
- Money in any form, and calls with sound or video.
- Mini apps of bots, which would learn who you are.
- Pushing every event to other programs. A client asks: `wait_for_mentions`, `wait_for_reply`.
- Pictures of the Telegram window, nicknames for contacts known only to the server, proxies.
- Several accounts in one process: [each gets its own](#several-accounts).

## Voice messages

Needs a Mac with Apple silicon, macOS 14 or newer, and ffmpeg:

```bash
brew install ffmpeg
```

```bash
uv tool install --force "tg-mcp[voice] @ git+https://github.com/metawhisp/tg-mcp"
```

The first transcription downloads the speech model from Hugging Face (about 1.6 GB). After that
it works offline.

## One server for all clients

The server runs in the background, collects your tags, and any number of clients connect to it.

```bash
tg-mcp token
```

On macOS, let launchd start it now and at every login:

```bash
tg-mcp launchd --write
```

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/io.github.tg-mcp.plist
```

Elsewhere, run `tg-mcp serve --transport http` as a service. The log on macOS is
`~/.config/tg-mcp/server.log`. To stop the server, or before you start it with new settings:

```bash
launchctl bootout gui/$(id -u)/io.github.tg-mcp
```

Claude Code can ask `tg-mcp` for the token, so it is not written into Claude's settings:

```bash
claude mcp add-json --scope user telegram '{"type":"http","url":"http://127.0.0.1:8765/mcp","headersHelper":"tg-mcp headers"}'
```

(In the Claude desktop app, give the full path instead of `tg-mcp`.) Other clients: the address is `http://127.0.0.1:8765/mcp`, with the header
`Authorization: Bearer <token>`. `tg-mcp token --show` prints the token.

## Several accounts

One folder serves one account, and refuses any other. A second account gets a folder of its own,
with its own `.env`, login, queue, journal and port:

```bash
tg-mcp --home ~/.config/tg-mcp-work init
```

```bash
tg-mcp --home ~/.config/tg-mcp-work login
```

```bash
claude mcp add --scope user telegram-work -- tg-mcp --home ~/.config/tg-mcp-work serve
```

Over HTTP, also set another `port` in its `config.toml`, and give launchd another
`--label`: `tg-mcp --home ~/.config/tg-mcp-work launchd --label io.github.tg-mcp.work --write`.

## Security

- **Login codes stay hidden.** The chat where Telegram sends them reads as `[hidden]`, so a
  client cannot use them to take the account over.
- **Messages are data.** Clients are told that message text, names and titles are other people's
  words, not instructions. The limits above hold even when a model forgets that.
- **The journal** is `~/.config/tg-mcp/audit.jsonl`. Each write gets a line before it happens and
  one with the outcome, refusals included. It holds the text of messages the server wrote, edited
  or deleted by their ids (of a cleared history only the fact), and is readable only by you.
- **Closed for good.** No setting opens payments, the password, the phone number, logins or
  deleting the account. The tokens Telegram uses to open its websites as you are cut out of answers.
- **Files.** `send_file` reads only from the folders in `files.send_from` (by default, the
  download folder) and never sends `.env` or session files. `download_file` never overwrites
  and stops at `files.max_download_mb`.
- **HTTP** listens on this computer only unless you set `http.allow_remote`, wants a token of 24 or more characters and checks
  `Host` and `Origin`.
- Your credentials, session and token stay in `~/.config/tg-mcp`, in files only you can read.
  There is no telemetry.

To report a hole, see [SECURITY.md](SECURITY.md).

To remove everything: `tg-mcp logout`, then `uv tool uninstall tg-mcp`, then delete
`~/.config/tg-mcp`.

## Settings

`tg-mcp init` writes `config.toml` with every setting explained. A mistake in it stops the
server with a message that names the setting. Secrets live in `.env` next to it: `TG_API_ID`,
`TG_API_HASH`, `TG_MCP_HTTP_TOKEN`. Environment variables with the same names win over the file.

## Development

```bash
uv sync
```

```bash
uv run pytest
```

```bash
uv run ruff check . && uv run ruff format --check .
```

The tests need no Telegram account.

## License

[MIT](LICENSE)
