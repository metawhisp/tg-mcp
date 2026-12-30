"""Tools that find and call everything that is not in the list of everyday tools: the rarer
tools of this server and the plain methods of the Telegram API."""

from __future__ import annotations

import functools
import inspect
from typing import Annotated, Any

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult
from pydantic import Field

from . import catalog, rawcall
from .config import Access
from .guard import Denied
from .kit import DESTRUCTIVE, READ, Kit, Named, reply, tool_errors

Params = Annotated[
    dict[str, Any] | None,
    Field(
        description='The fields as describe_action shows them. Chats as numeric id, "@username", link or "me"; '
        'nested objects as {"_": "TypeName", ...}; dates in ISO with offset'
    ),
]
MAX_TYPES = 40  # variants of one nested type spelled out in a description


def register(kit: Kit) -> None:
    add, cfg = kit.add, kit.cfg

    def state_of(level: Access, why_off: str | None) -> dict[str, Any]:
        """Whether the owner's settings allow an action, and what is missing if not."""
        if why_off:
            return {"available": False, "why": why_off}
        if cfg.access < level:
            needs = f'needs access.level = "{level.name.lower()}"; the owner has set "{cfg.access.name.lower()}"'
            return {"available": False, "why": needs}
        return {"available": True}

    def named_card(named: Named) -> dict[str, Any]:
        waiting = named.off if named.tool is None and cfg.access >= named.level else None
        card = {"action": named.name, "about": first_sentence(named.about), **state_of(named.level, waiting)}
        card["call_with"] = "itself" if named.listed else runner(bool(named.annotations.read_only_hint))
        return card

    def raw_card(m: catalog.Method) -> dict[str, Any]:
        if m.closed:
            return {"action": m.name, "about": m.about, "available": False, "why": f"closed: {m.closed}"}
        off = None
        if m.rule == "blind" and not kit.app.send_list.any:
            off = 'needs access.level = "full" and access.send_to = ["*"]'
        card = {"action": m.name, "about": m.about, **state_of(m.level, off)}
        return {**card, "call_with": runner(m.rule == "read"), "fields": m.signature().partition("(")[2][:-1]}

    @add(READ)
    async def find_action(
        query: Annotated[
            str, Field(description='What to do, in a few English words, e.g. "mute chat", "poll results"')
        ],
        limit: Annotated[int, Field(ge=1, le=50)] = 12,
    ) -> CallToolResult:
        """Find an action that is not among the listed tools. Everything a Telegram account can do
        is here: folders, polls, stories, stickers, moderation, statistics, profile, privacy and
        hundreds more. Shows what each action takes, whether the owner's settings allow it, and
        which tool to call it with."""
        if not query.strip():
            raise ValueError("query is empty")
        ranked = []
        for points, name in index().rank(query):
            named = kit.named.get(name)
            if named:  # it checks and explains more than the plain method that fits as well
                ranked.append((points + 0.15, False, named_card(named)))
            else:
                m = catalog.methods()[name]
                ranked.append((points, bool(m.closed), raw_card(m)))
        ranked.sort(key=lambda r: (-r[0], r[1]))  # of equals, what can be called comes first
        out: dict[str, Any] = {"actions": [card for _, _, card in ranked[:limit]]}
        if not ranked:
            out["note"] = "nothing fits; try other words"
        return reply(out)

    @functools.lru_cache(maxsize=1)
    def index() -> catalog.Index:
        named = {n.name: first_sentence(n.about) for n in kit.named.values()}
        return catalog.Index({**{m.name: m.about for m in catalog.methods().values()}, **named})

    @add(READ)
    async def describe_action(
        name: Annotated[
            str, Field(description='An action from find_action, or a type named in its fields, e.g. "InputMedia"')
        ],
    ) -> CallToolResult:
        """Everything about one action: its fields, the objects they take, the level it needs.
        Given the name of a type, lists the objects that type can be."""
        named = kit.named.get(name)
        if named:
            card = {**named_card(named), "about": named.about}
            if named.tool:
                card["params"] = named.tool.parameters
            return reply(card)
        if "." not in name:
            options = catalog.describe_type(name)
            if not options:
                raise ValueError(f"there is no action or type {name!r}; look it up with find_action")
            return reply({"type": name, "one_of": options, **shorthand(name)})
        m = catalog.method(name)
        card = raw_card(m)
        if not m.closed:
            card["docs"] = f"https://core.telegram.org/method/{m.name}"
            card["types"] = {
                kind: {"one_of": catalog.describe_type(kind)[:MAX_TYPES], **shorthand(kind)}
                for kind in catalog.nested_types(m.fields)
            }
        return reply(card)

    async def call(ctx: Context, name: str, params: dict[str, Any] | None, *, reading: bool) -> CallToolResult:
        params = params or {}
        named = kit.named.get(name)
        if named is None:
            m = catalog.method(name)
            return reply(await (rawcall.read if reading else rawcall.run)(kit, m, params))
        if named.tool is None:
            denied = Denied(f"{name} {named_card(named)['why']}")
            if not named.annotations.read_only_hint:  # its own wrapper, which would note this, is off too
                kit.app.audit.refused(name, denied, params=params)
            raise denied
        if reading and not named.annotations.read_only_hint:
            raise ValueError(f"{name} changes something; call it with run_action")
        try:
            return await named.tool.run(params, ctx, convert_result=False)
        except ToolError as exc:
            exc.journaled = True  # by the tool itself
            raise ToolError(str(exc).removeprefix(f"Error executing tool {name}: ")) from exc

    @add(READ)
    async def read_action(
        ctx: Context, name: Annotated[str, Field(description="An action from find_action")], params: Params = None
    ) -> CallToolResult:
        """Call an action that only reads. Nobody notices it and nothing changes."""
        return await call(ctx, name, params, reading=True)

    async def run_action(
        ctx: Context, name: Annotated[str, Field(description="An action from find_action")], params: Params = None
    ) -> CallToolResult:
        """Call an action that may change something. The owner's access level and send list apply,
        and every change goes into the journal."""
        return await call(ctx, name, params, reading=False)

    # Not journaled as run_action: whatever it calls keeps its own lines.
    add(DESTRUCTIVE, Access.DRAFT, journal=False)(run_action)

    if cfg.show_all:
        for m in catalog.methods().values():
            if not m.closed and cfg.access >= m.level and (m.rule != "blind" or kit.app.send_list.any):
                kit.server.add_tool(as_tool(kit, m), annotations=READ if m.rule == "read" else DESTRUCTIVE)


def runner(reads: bool) -> str:
    return "read_action" if reads else "run_action"


def first_sentence(text: str) -> str:
    head, dot, _ = text.partition(". ")
    return head + ("." if dot else "")


def shorthand(kind: str) -> dict[str, str]:
    return {"or_simply": catalog.SHORTHANDS[kind]} if kind in catalog.SHORTHANDS else {}


_JSON_TYPES = {"int": int, "str": str, "bool": bool, "float": float, "bytes": str, "date": str, "InputFile": str}


def as_tool(kit: Kit, m: catalog.Method) -> Any:
    """A Telegram method as a tool of its own, for clients that load tools on demand."""

    async def body(**params: Any) -> CallToolResult:
        given = {k: v for k, v in params.items() if v is not None}
        return reply(await (rawcall.read if m.rule == "read" else rawcall.run)(kit, m, given))

    parameters = []
    for f in m.fields:
        plain = str | int if f.chat or f.kind in catalog.CHAT_KINDS else _JSON_TYPES.get(f.kind, Any)
        kind = list[plain] if f.many else plain
        kind = Annotated[kind | None if kind is not Any else Any, Field(description=f.label)]
        # Which fields may be left out is decided by rawcall, which also knows the defaults.
        parameters.append(inspect.Parameter(f.name, inspect.Parameter.KEYWORD_ONLY, default=None, annotation=kind))
    body.__name__ = "tg_" + m.name.replace(".", "_")
    body.__doc__ = m.about
    body.__signature__ = inspect.Signature(parameters, return_annotation=CallToolResult)
    wrapped = tool_errors(body)
    wrapped.__signature__ = body.__signature__
    return wrapped
