"""What counts as the owner being tagged.

A tag is a group or supergroup message, written by somebody else who is not a
bot, that carries a mention entity pointing at the owner:

* ``MessageEntityMention`` whose text is ``@`` + one of the owner's usernames;
* ``MessageEntityMentionName`` (a "text mention") with the owner's user id.

Everything else is not a tag: a reply to the owner's message without an
``@`` (Telegram's own ``mentioned`` flag counts those, which is why it is not
used here), private chats, broadcast channels, the owner's own messages,
bots, and service messages.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from telethon.tl import types

from .serialize import entity_text, usernames


@dataclass(frozen=True)
class Owner:
    id: int
    usernames: frozenset[str]

    @classmethod
    def from_user(cls, me: types.User) -> Owner:
        return cls(id=me.id, usernames=frozenset(u.lower() for u in usernames(me)))


def is_group_message(message: Any) -> bool:
    peer = getattr(message, "peer_id", None)
    if isinstance(peer, types.PeerChat):
        return True
    if isinstance(peer, types.PeerChannel):
        # Broadcast channel posts carry post=True; supergroup messages do not.
        return not message.post
    return False


def tag_reason(message: Any, owner: Owner, sender: Any) -> str | None:
    """Return "username" or "text_mention" when the message tags the owner, else None.

    ``sender`` may be None when it is unknown; then only a bot can slip through.
    """
    if not isinstance(message, types.Message):
        return None
    if message.out or not is_group_message(message):
        return None
    if message.sender_id == owner.id:
        return None
    if isinstance(sender, types.User) and sender.bot:
        return None
    text = message.message or ""
    for ent in message.entities or []:
        if isinstance(ent, types.MessageEntityMentionName) and ent.user_id == owner.id:
            return "text_mention"
        if isinstance(ent, types.MessageEntityMention):
            name = entity_text(text, ent).lstrip("@").lower()
            if name in owner.usernames:
                return "username"
    return None
