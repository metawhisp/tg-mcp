# Security

tg-mcp holds a login to a personal Telegram account. A hole in it is a hole in somebody's
private messages, so reports are welcome and come first.

**Report privately:** [open a security advisory](https://github.com/metawhisp/tg-mcp/security/advisories/new).
Please do not open a public issue, and do not attach session files, tokens or real messages.

## What the server protects against

- A client, or an agent misled by text it has read, that tries to write where the owner did
  not allow it, send files it should not, or do more than the access level permits.
- Telegram users who send crafted messages, names, files or usernames.
- Web pages and other computers that try to reach the HTTP endpoint.

Closed at every level: payments, the two-step password, the phone number, logins and sessions,
deleting the account. `tests/test_catalog.py` checks that against the names of all Telegram methods.

## What it does not protect against

- **Programs running under your own user.** They can read the session file directly.
- **What a client does with the messages it reads.** Everything a tool returns goes to the AI
  provider behind your client. At the `read` level a client can read all your chats, except the
  one where Telegram sends login codes.
- **A misled agent inside the limits you set.** With `send_to = ["*"]` it can write to anybody.
  With `level = "full"` it can change your profile, privacy, folders and the names of your contacts
  even if `send_to` is empty, because no chat is written to.
- **Another program signed in to the same account.** It can answer the question of
  `send_after_yes`: Telegram shows its messages and yours the same way.

Fixes go to the `main` branch; `uv tool upgrade tg-mcp` installs them.
