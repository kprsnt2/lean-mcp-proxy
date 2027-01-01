#!/usr/bin/env python3
"""lean-mcp-proxy: put many MCP servers behind a few small tools.

    python lean_mcp_proxy.py servers.json
    python lean_mcp_proxy.py login servers.json NAME    sign in to a server in the browser

search_tools      keyword search over tools
describe_tool     full input schema of one tool; its `name` lists every tool there is
call_tool         run it; repeated rows merged (DISTINCT), big results previewed (LIMIT)
call_readonly_tool  the same, only for tools their server marks read-only (when there are any)
load_full_result  parts of a previewed result (where, fields, path, grep, offset/limit,
                  tail), or all of it after the user says yes
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import secrets
import sys
from collections import Counter, OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from fnmatch import fnmatch
from typing import Any

import anyio
import httpx2
import mcp_types as types
from mcp import Client, StdioServerParameters
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp_types.version import is_version_at_least

from results import compact, estimate_tokens, part, shape
from search import Index
from signin import PORT, Browser, SignInNeeded, Store, provider

log = logging.getLogger("lean-mcp-proxy")

MAX_SAVED_RESULTS = 20
MRTR_VERSION = "2026-07-28"  # from this version, a server asks the user by returning InputRequiredResult


# --------------------------------------------------------------------------- upstream servers


def leave_own_environment() -> None:
    """Take the proxy's own environment off PATH.

    uvx and pipx put it first, and a server configured to run "python" must get the
    same Python as it would without the proxy.
    """
    if sys.prefix == sys.base_prefix:
        return
    own = os.path.realpath(os.path.dirname(sys.executable))
    paths = os.environ.get("PATH", "").split(os.pathsep)
    os.environ["PATH"] = os.pathsep.join(p for p in paths if os.path.realpath(p) != own)


def _expand(value: str) -> str:
    """Fill ${VAR} from the environment, so that tokens stay out of the config file."""

    def lookup(match: re.Match[str]) -> str:
        if match[1] not in os.environ:
            raise ValueError(f"environment variable {match[1]} is not set")
        return os.environ[match[1]]

    return re.sub(r"\$\{(\w+)\}", lookup, value)


def _cause(exc: BaseException) -> BaseException:
    while nested := getattr(exc, "exceptions", None):  # unwrap exception groups
        exc = nested[0]
    return exc


def _reason(exc: BaseException) -> str:
    cause = _cause(exc)
    return f"{type(cause).__name__}: {cause}"


def _oauth(spec: dict[str, Any]) -> dict[str, Any]:
    """The server's "oauth" settings, with ${VAR} filled in."""
    return {k: _expand(v) if isinstance(v, str) else v for k, v in (spec.get("oauth") or {}).items()}


def _has_own_key(spec: dict[str, Any]) -> bool:
    return any(k.lower() == "authorization" for k in spec.get("headers", {}))


def _saved_sign_in(url: str, spec: dict[str, Any]) -> httpx2.Auth | None:
    """Tokens from an earlier `login`, if this server uses them."""
    if _has_own_key(spec):
        return None
    if Store(url).signed_in():
        return provider(url, _oauth(spec))
    if "oauth" in spec:
        raise SignInNeeded("sign-in needed")
    return None


async def _wants_sign_in(url: str) -> bool:
    """Whether the server turns away a request with no key, which is how an OAuth server answers."""
    hello = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    try:
        async with httpx2.AsyncClient(timeout=10) as http:
            headers = {"Accept": "application/json, text/event-stream"}
            reply = await http.post(_expand(url), json=hello, headers=headers)
    except Exception:  # this only decides which hint to give
        return False
    return reply.status_code == 401


@asynccontextmanager
async def _open(spec: dict[str, Any], timeout: float, auth: httpx2.Auth | None = None):
    if "url" in spec:
        headers = {k: _expand(v) for k, v in spec.get("headers", {}).items()}
        url = _expand(spec["url"])
        auth = auth or _saved_sign_in(url, spec)
        async with httpx2.AsyncClient(headers=headers, auth=auth, timeout=httpx2.Timeout(30, read=300)) as http:
            transport = streamable_http_client(url, http_client=http)
            async with Client(transport, read_timeout_seconds=timeout) as client:
                yield client
    else:
        params = StdioServerParameters(
            command=spec["command"],
            args=[_expand(a) for a in spec.get("args", [])],
            env={k: _expand(v) for k, v in spec.get("env", {}).items()} or None,
            cwd=spec.get("cwd"),
        )
        async with Client(params, read_timeout_seconds=timeout) as client:
            yield client


async def _all_tools(client: Client) -> list[types.Tool]:
    tools: list[types.Tool] = []
    cursor = None
    while True:
        page = await client.list_tools(cursor=cursor)
        tools.extend(page.tools)
        cursor = page.next_cursor
        if not cursor:
            return tools


@asynccontextmanager
async def connect(specs: dict[str, dict[str, Any]], timeout: float, unsigned: list[str] | None = None):
    """Start every server in parallel. A server that fails is logged and skipped.

    The names of those that failed for want of a sign-in are added to `unsigned`.
    """
    connected: dict[str, tuple[Client, list[types.Tool]]] = {}
    stop = anyio.Event()

    async def hold(name: str, spec: dict[str, Any], ready: anyio.Event) -> None:
        try:
            async with _open(spec, timeout) as client:
                connected[name] = (client, await _all_tools(client))
                ready.set()
                await stop.wait()
        except Exception as exc:
            connected.pop(name, None)
            log.warning("server %r unavailable: %s", name, _reason(exc))
            if "url" in spec and not _has_own_key(spec):
                if isinstance(_cause(exc), SignInNeeded) or await _wants_sign_in(spec["url"]):
                    log.warning("server %r needs a sign-in: lean-mcp-proxy login <config> %s", name, name)
                    if unsigned is not None:
                        unsigned.append(name)
        finally:
            ready.set()

    async with anyio.create_task_group() as group:
        waiting = []
        for name, spec in specs.items():
            ready = anyio.Event()
            waiting.append(ready)
            group.start_soon(hold, name, spec, ready)
        for ready in waiting:
            await ready.wait()
        try:
            yield {name: connected[name] for name in specs if name in connected}
        finally:
            stop.set()


# --------------------------------------------------------------------------- the proxy


@dataclass
class Entry:
    client: Client
    tool: types.Tool


@dataclass
class Saved:
    name: str
    content: list[Any]
    body: str  # the text of it, for reading parts
    is_error: bool
    tokens: int
    used: int = 0  # tokens of parts already read without asking the user


def _text(message: str, *, error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=message)], is_error=error)


def _tighten(text: str, data: Any) -> str | None:
    """The same JSON without its indentation, when the server itself says that `text` is `data`.

    Only then: a file that happens to hold JSON has to stay as written, so that it can be edited.
    """
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if parsed != data:
        return None
    tight = compact(parsed)
    return tight if len(text) - len(tight) >= max(200, len(text) // 5) else None


def _summary(name: str, tool: types.Tool) -> str:
    """One line: name(required, optional?) - first sentence."""
    props = list(tool.input_schema.get("properties", {}))
    required = set(tool.input_schema.get("required", []))
    ordered = sorted(props, key=lambda p: p not in required)
    args = [p if p in required else f"{p}?" for p in ordered[:6]]
    if len(ordered) > 6:
        args.append("...")
    first = (tool.description or "").strip().split("\n")[0].split(". ")[0]
    if len(first) > 110:
        first = first[:107] + "..."
    return f"{name}({', '.join(args)}) - {first}"


class Proxy:
    def __init__(
        self,
        servers: dict[str, tuple[Client, list[types.Tool]]],
        specs: dict[str, dict[str, Any]],
        *,
        threshold: int = 2000,
        ratio: float = 0.1,
        max_preview: int = 2000,
        names_budget: int = 8000,
        sign_in_note: str = "",
    ):
        self.sign_in_note = sign_in_note  # what to tell the user about servers that want a sign-in
        self.names_budget = names_budget
        self.threshold = threshold
        self.ratio = ratio
        self.max_preview = max_preview
        self.saved: OrderedDict[str, Saved] = OrderedDict()
        self.catalog: dict[str, Entry] = {}
        meta: dict[str, tuple[str, str, list[str]]] = {}
        for server, (client, tools) in servers.items():
            excluded = specs[server].get("exclude", [])
            for tool in tools:
                if any(fnmatch(tool.name, pattern) for pattern in excluded):
                    continue
                name = f"{server}.{tool.name}"
                self.catalog[name] = Entry(client, tool)
                meta[name] = (server, tool.description or "", list(tool.input_schema.get("properties", {})))
        self.index = Index(meta)
        self.servers = Counter(name for name, _, _ in meta.values())

    def listed_names(self) -> list[str]:
        """Every tool name, or [] if listing them would cost more than the budget.

        A model matches "get rid of that file" to delete_file far better than keyword search does.
        """
        names = list(self.catalog)
        return names if estimate_tokens(compact(names)) <= self.names_budget else []

    def is_read_only(self, name: str) -> bool:
        annotations = self.catalog[name].tool.annotations
        return bool(annotations and annotations.read_only_hint)

    # -- the tool definitions: everything the model sees up front

    def tools(self) -> list[types.Tool]:
        connected = ", ".join(f"{s} ({n})" for s, n in self.servers.items()) or "none"
        read_only = types.ToolAnnotations(read_only_hint=True)

        def obj(required: list[str], **props: dict[str, Any]) -> dict[str, Any]:
            return {"type": "object", "properties": props, "required": required}

        string = {"type": "string"}
        integer = {"type": "integer"}
        run = obj(["name"], name=string, arguments={"type": "object"}, distinct={"type": "boolean"})
        names = self.listed_names()
        if names:
            find = "Keyword search over tool descriptions, if the names in describe_tool don't settle it."
            about = "Full description and input schema of one tool. `name` lists every available tool."
            name = {"type": "string", "enum": names}
        else:
            find = "Find tools by keywords, e.g. 'create pull request'. Pass only `server` to list all its tool names."
            about = "Full description and input schema of one tool."
            name = string
        tools = [
            types.Tool(
                name="search_tools",
                description=f"{find} Servers: {connected}.{self.sign_in_note}",
                input_schema=obj([], query=string, server=string, limit=integer),
                annotations=read_only,
            ),
            types.Tool(
                name="describe_tool",
                description=about,
                input_schema=obj(["name"], name=name),
                annotations=read_only,
            ),
            types.Tool(
                name="call_tool",
                description=(
                    "Run a tool, named server.tool. Prefer the tool's own limit/filter arguments. "
                    "Repeated rows are merged and JSON records sent as columns+rows (distinct=false for "
                    "exact text); large results return a preview."
                ),
                input_schema=run,
            ),
        ]
        # A tool of its own, so that a client can auto-approve reads and still ask before writes.
        if any(map(self.is_read_only, self.catalog)):
            tools.append(
                types.Tool(
                    name="call_readonly_tool",
                    description="Like call_tool, only for tools whose describe_tool annotations have readOnlyHint.",
                    input_schema=run,
                    annotations=read_only,
                )
            )
        tools.append(
            types.Tool(
                name="load_full_result",
                description=(
                    "Read more of a previewed result. JSON: filter rows with where, keep some fields, sort, "
                    "total them with group_by/stats, or start from a nested path. Text: grep (regex). "
                    "Page with offset/limit or tail. "
                    "Pass only result_id for all of it, after asking the user."
                ),
                input_schema=obj(
                    ["result_id"],
                    result_id=string,
                    grep=string,
                    path=string,
                    where={"type": "array", "items": string, "description": "e.g. status=failed, total>100, name~^a"},
                    fields={"type": "array", "items": string},
                    group_by={"type": "array", "items": string},
                    stats={"type": "array", "items": string, "description": "count, sum:x, avg:x, min:x, max:x, distinct:x"},
                    sort={"type": "string", "description": "a column; -name for largest first"},
                    offset=integer,
                    limit=integer,
                    tail=integer,
                    user_confirmed={"type": "boolean", "description": "true only after the user said yes"},
                ),
                annotations=read_only,
                # Client hint (not shown to the model): let Claude Code take a large confirmed result inline.
                _meta={"anthropic/maxResultSizeChars": 500_000},
            )
        )
        return tools

    # -- handlers

    def resolve(self, name: str) -> str | None:
        if name in self.catalog:
            return name
        matches = [n for n, e in self.catalog.items() if e.tool.name == name]
        return matches[0] if len(matches) == 1 else None

    async def on_list_tools(self, ctx: Any, params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=self.tools())

    async def on_call_tool(self, ctx: Any, params: types.CallToolRequestParams):
        args = params.arguments or {}
        if params.name == "search_tools":
            return self.search(args)
        if params.name == "describe_tool":
            return self.describe(args)
        if params.name in ("call_tool", "call_readonly_tool"):
            return await self.call(args, read_only=params.name == "call_readonly_tool")
        if params.name == "load_full_result":
            return await self.load(ctx, params, args)
        return _text(f"Unknown tool {params.name!r}.", error=True)

    def search(self, args: dict[str, Any]) -> types.CallToolResult:
        query = str(args.get("query") or "").strip()
        server = args.get("server") or None
        if server is not None and server not in self.servers:
            return _text(f"Unknown server. Servers: {', '.join(self.servers)}.", error=True)
        if not query:
            if server is None:
                return _text("Pass a query, or a server to list its tools.", error=True)
            names = ", ".join(n.removeprefix(f"{server}.") for n in self.catalog if n.startswith(f"{server}."))
            return _text(f"Tools of {server} (call as {server}.<name>): {names}")
        limit = args.get("limit")
        limit = min(max(limit, 1), 20) if isinstance(limit, int) else 8
        hits = self.index.search(query, limit, server)
        if not hits:
            return _text("No matching tools. Try other words, or pass only `server` to list its tools.")
        return _text("\n".join(_summary(n, self.catalog[n].tool) for n in hits))

    def describe(self, args: dict[str, Any]) -> types.CallToolResult:
        name = self.resolve(str(args.get("name", "")))
        if name is None:
            return _text("Unknown tool. Use search_tools to get the exact name." + self.sign_in_note, error=True)
        tool = self.catalog[name].tool
        about = {"name": name, "description": tool.description, "input_schema": tool.input_schema}
        if tool.annotations:  # as the server sent them: readOnlyHint, destructiveHint, ...
            about["annotations"] = tool.annotations.model_dump(by_alias=True, exclude_none=True)
        return _text(compact(about))

    async def call(self, args: dict[str, Any], *, read_only: bool = False) -> types.CallToolResult:
        name = self.resolve(str(args.get("name", "")))
        if name is None:
            return _text("Unknown tool. Use search_tools to get the exact name." + self.sign_in_note, error=True)
        if read_only and not self.is_read_only(name):
            return _text(f"{name} is not marked read-only. Run it with call_tool.", error=True)
        entry = self.catalog[name]
        try:
            result = await entry.client.call_tool(entry.tool.name, args.get("arguments") or {})
        except Exception as exc:  # protocol or transport failure upstream
            return _text(f"{name} failed: {exc}", error=True)

        texts = [c.text for c in result.content if isinstance(c, types.TextContent)]
        others = [c for c in result.content if not isinstance(c, types.TextContent)]
        if result.structured_content is not None:
            structured = compact(result.structured_content)
            if len(structured) > 2 * sum(map(len, texts)):  # the data is only in structured_content
                texts = [structured]

        dedupe = args.get("distinct") is not False  # false asks for exactly what the server wrote
        tight = None
        if dedupe and len(texts) == 1 and result.structured_content is not None:
            tight = _tighten(texts[0], result.structured_content)
            texts = [tight] if tight else texts

        shaped = shape(
            texts, dedupe=dedupe, threshold=self.threshold, ratio=self.ratio, max_preview=self.max_preview
        )
        if shaped is None and tight:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=tight), *others], is_error=result.is_error
            )
        if shaped is None:  # small and not repetitive: pass through unchanged
            return types.CallToolResult(
                content=result.content,
                structured_content=result.structured_content,
                is_error=result.is_error,
            )

        # Notes go in a block of their own, so that the first block is the data and nothing else.
        remarks = [note for note in (shaped.note, shaped.summary) if note]
        if shaped.is_preview:
            result_id = f"r_{secrets.token_hex(4)}"
            full = [types.TextContent(type="text", text=t) for t in (shaped.body, shaped.body_note) if t] + others
            tokens = estimate_tokens(shaped.body)
            self.saved[result_id] = Saved(name, full, shaped.source, bool(result.is_error), tokens)
            while len(self.saved) > MAX_SAVED_RESULTS:
                self.saved.popitem(last=False)
            remarks.append(
                f"[PREVIEW: {shaped.extent}. "
                f'Full result (~{tokens:,} tokens) saved as result_id="{result_id}". '
                "This is partial data, so don't conclude anything is absent. "
                "To see more, call load_full_result with where/fields, group_by/stats (totals), sort, grep, "
                "offset/limit or tail for just that part; "
                "ask the user before loading all of it.]"
            )
        # structured_content is dropped on purpose: it would carry the full data past the limit.
        content = [types.TextContent(type="text", text=t) for t in (shaped.text, "\n".join(remarks)) if t]
        return types.CallToolResult(content=[*content, *others], is_error=result.is_error)

    async def load(self, ctx: Any, params: types.CallToolRequestParams, args: dict[str, Any]):
        saved = self.saved.get(str(args.get("result_id", "")))
        if saved is None:
            return _text("Unknown or expired result_id. Run the tool again.", error=True)

        choices = ("grep", "path", "where", "fields", "group_by", "stats", "sort", "offset", "limit", "tail")
        wanted = {k: args[k] for k in choices if args.get(k) not in (None, "", [], {})}
        if not wanted:
            what = f"the full result of {saved.name} (~{saved.tokens:,} tokens)"
            refusal = await self.ask(ctx, params, args, what)
            return refusal or types.CallToolResult(content=saved.content, is_error=saved.is_error)

        try:
            numbers = {k: max(int(wanted[k]), 0) for k in ("offset", "limit", "tail") if k in wanted}
        except (TypeError, ValueError):
            return _text("offset, limit and tail must be whole numbers.", error=True)
        if numbers.get("limit") == 0:
            del numbers["limit"]
        try:
            text = part(
                saved.body,
                grep=str(wanted.get("grep", "")),
                path=str(wanted.get("path", "")),
                where=wanted.get("where", ()),
                fields=wanted.get("fields", ()),
                group_by=wanted.get("group_by", ()),
                stats=wanted.get("stats", ()),
                sort=str(wanted.get("sort", "")),
                **numbers,
            )
        except (ValueError, TypeError) as exc:  # a condition or name the model should correct
            return _text(str(exc), error=True)
        tokens = estimate_tokens(text)
        # Parts add up: small looks are free, but paging through everything is not.
        if saved.used + tokens <= self.threshold:
            saved.used += tokens
        else:
            what = f"this part of the result of {saved.name} (~{tokens:,} tokens)"
            refusal = await self.ask(ctx, params, args, what)
            if refusal:
                return refusal
        return _text(text, error=saved.is_error)

    async def ask(self, ctx: Any, params: types.CallToolRequestParams, args: dict[str, Any], what: str):
        """None once the user has agreed to load `what`, otherwise what to answer instead."""
        capabilities = ctx.session.client_capabilities
        elicitation = capabilities.elicitation if capabilities else None
        if elicitation is None or (elicitation.form is None and elicitation.url is not None):
            if args.get("user_confirmed") is True:
                return None
            return _text(
                f"Not loaded. Ask the user whether to load {what}. "
                "Call again with user_confirmed=true only if they say yes."
            )
        # The client can ask the person directly, so the model's say-so is not used.
        message = f"Load {what} into the model's context?"
        schema: dict[str, Any] = {"type": "object", "properties": {}}
        if is_version_at_least(ctx.protocol_version, MRTR_VERSION):
            answer = (params.input_responses or {}).get("confirm")
            if answer is None:
                question = types.ElicitRequest(
                    params=types.ElicitRequestFormParams(message=message, requested_schema=schema)
                )
                return types.InputRequiredResult(input_requests={"confirm": question})
        else:
            answer = await ctx.session.elicit_form(message, schema, related_request_id=ctx.request_id)
        if answer.action != "accept":
            return _text("The user did not approve loading it. Work with what you already have.")
        return None

    def server(self) -> Server:
        servers = ", ".join(self.servers) or "none"
        # Clients that defer tool definitions show only this text and the tool names at first.
        how = (
            "describe_tool's `name` lists every tool: pick one, check its arguments there, then run it with call_tool."
            if self.listed_names()
            else "Use search_tools, then call_tool (describe_tool if arguments are unclear)."
        )
        if any(map(self.is_read_only, self.catalog)):
            how += " Tools whose annotations have readOnlyHint can be run with call_readonly_tool."
        return Server(
            "lean-mcp-proxy",
            version="0.3.1",
            instructions=f"Gives access to the tools of these servers: {servers}. {how}{self.sign_in_note}",
            on_list_tools=self.on_list_tools,
            on_call_tool=self.on_call_tool,
        )


# --------------------------------------------------------------------------- entry point


def load_config(path: str) -> dict[str, dict[str, Any]]:
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    specs = data.get("mcpServers", data)  # same shape as Claude Desktop / .mcp.json
    if not specs or not all(isinstance(s, dict) and ("command" in s or "url" in s) for s in specs.values()):
        raise SystemExit(f"{path}: expected {{'mcpServers': {{name: {{command|url ...}}}}}}")
    return specs


def _sign_in_note(config: str, names: list[str]) -> str:
    if not names:
        return ""
    source = "uvx --from git+https://github.com/kprsnt2/lean-mcp-proxy lean-mcp-proxy"
    command = f'{source} login "{os.path.abspath(config)}"'
    return f" Not signed in: {', '.join(sorted(names))}. Ask the user to run `{command} NAME` in a terminal, then restart."


async def serve(options: argparse.Namespace) -> None:
    specs = load_config(options.config)
    unsigned: list[str] = []
    async with connect(specs, options.timeout, unsigned) as servers:
        proxy = Proxy(
            servers,
            specs,
            threshold=options.threshold,
            ratio=options.ratio,
            max_preview=options.max_preview,
            names_budget=options.names_budget,
            sign_in_note=_sign_in_note(options.config, unsigned),
        )
        log.info("%d tools from %d of %d servers", len(proxy.catalog), len(servers), len(specs))
        server = proxy.server()
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())


async def sign_in(name: str, spec: dict[str, Any]) -> str:
    """Sign in to one server in the browser and save the tokens. Returns what happened, in words."""
    url = _expand(spec["url"])
    options = _oauth(spec)
    port = int(options.get("port") or PORT)
    try:
        browser = Browser(port)
    except OSError as exc:
        raise SystemExit(f"Port {port} is busy ({exc}). Set another in this server's \"oauth\": {{\"port\": ...}}")
    try:
        auth = provider(url, options, browser)
        auth.store.forget()  # a login starts fresh, so that it can change accounts
        async with _open(spec, 600, auth=auth) as client:
            tools = await _all_tools(client)
    finally:
        browser.close()
    if not auth.store.signed_in():
        return f"{name} did not ask for a sign-in. It has {len(tools)} tools."
    return f"Signed in. {name} has {len(tools)} tools. Restart your app."


def login(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="lean-mcp-proxy login", description="Sign in to one server in the browser")
    parser.add_argument("config", help="JSON file with mcpServers")
    parser.add_argument("server", help="the name of a server with a url in that file")
    options = parser.parse_args(argv)
    spec = load_config(options.config).get(options.server)
    if spec is None or "url" not in spec:
        raise SystemExit(f"{options.server}: not a server with a url in {options.config}")
    if _has_own_key(spec):
        raise SystemExit(f"{options.server}: it has an Authorization header, so it needs no sign-in")
    try:
        print(anyio.run(sign_in, options.server, spec))
    except Exception as exc:
        raise SystemExit(f"Sign-in failed. {_reason(exc)}") from None


def main() -> None:
    logging.getLogger("mcp.client.auth").setLevel(logging.CRITICAL)  # failures are reported here instead
    if sys.argv[1:2] == ["login"]:
        return login(sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("config", help="JSON file with mcpServers")
    parser.add_argument("--threshold", type=int, default=2000, help="preview results larger than this many tokens")
    parser.add_argument("--ratio", type=float, default=0.1, help="share of rows shown in a preview")
    parser.add_argument("--max-preview", type=int, default=2000, help="most tokens of data in a preview")
    parser.add_argument(
        "--names-budget", type=int, default=8000, help="list all tool names up front if they fit in this many tokens"
    )
    parser.add_argument("--timeout", type=float, default=120, help="seconds to wait for an upstream server")
    options = parser.parse_args()
    if not 0 < options.ratio <= 1:
        parser.error("--ratio must be between 0 and 1")
    if options.max_preview < 200:
        parser.error("--max-preview must be at least 200")
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(name)s: %(message)s")
    log.setLevel(logging.INFO)  # stdout belongs to the protocol
    if __name__ != "__main__":  # started by the installed command: uvx, pipx or pip
        leave_own_environment()
    anyio.run(serve, options)


if __name__ == "__main__":
    main()
