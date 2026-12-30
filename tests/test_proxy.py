"""End to end: a real MCP client talks to the proxy over stdio, which talks to a real upstream server."""

import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import mcp_types as types
import pytest
from mcp import Client, StdioServerParameters

from lean_mcp_proxy import leave_own_environment

ROOT = Path(__file__).resolve().parents[1]
PREVIEW_ID = re.compile(r'result_id="(r_[0-9a-f]+)"')


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "servers.json"
    fake = {"command": sys.executable, "args": [str(ROOT / "tests" / "fake_server.py")], "exclude": ["delete_*"]}
    path.write_text(json.dumps({"mcpServers": {"fake": fake, "broken": {"command": "no-such-command-xyz"}}}))
    return path


def proxy(config, **options):
    params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "lean_mcp_proxy.py"), str(config)])
    return Client(params, read_timeout_seconds=30, **options)


def text(result):
    return result.content[0].text


def everything(result):
    """All text blocks: the data comes first, notes and the preview footer after it."""
    return "\n".join(c.text for c in result.content)


async def run(client, name, **extra):
    return await client.call_tool("call_tool", {"name": name, **extra})


@pytest.mark.anyio
async def test_the_tools_and_a_broken_server_is_skipped(config):
    async with proxy(config) as client:
        tools = (await client.list_tools()).tools
    assert [t.name for t in tools] == [
        "search_tools", "describe_tool", "call_tool", "call_readonly_tool", "load_full_result",
    ]
    assert "fake (7)" in tools[0].description and "broken" not in tools[0].description
    assert tools[3].annotations.read_only_hint and not tools[2].annotations
    assert tools[4].meta == {"anthropic/maxResultSizeChars": 500_000}


@pytest.mark.anyio
async def test_search_describe_and_exclude(config):
    async with proxy(config) as client:
        hits = text(await client.call_tool("search_tools", {"query": "database rows"}))
        described = json.loads(text(await client.call_tool("describe_tool", {"name": "big_rows"})))
        hidden = text(await client.call_tool("search_tools", {"query": "delete all data"}))
        blocked = await run(client, "fake.delete_everything")
    assert hits.startswith("fake.big_rows(count?) - ")
    assert described["name"] == "fake.big_rows" and "count" in described["input_schema"]["properties"]
    assert "delete_everything" not in hidden
    assert blocked.is_error


@pytest.mark.anyio
async def test_small_results_pass_through_and_errors_stay_errors(config):
    async with proxy(config) as client:
        hello = await run(client, "fake.greet", arguments={"who": "Prashanth"})
        failed = await run(client, "fake.explode")
    assert text(hello) == "hello Prashanth"
    assert failed.is_error


@pytest.mark.anyio
async def test_distinct_keeps_counts_and_can_be_turned_off(config):
    async with proxy(config) as client:
        merged = await run(client, "fake.repeated_errors")
        log = await run(client, "fake.retry_log")
        exact = await run(client, "fake.retry_log", distinct=False)
    rows = json.loads(text(merged))
    assert [(r["file"], r["_count"]) for r in rows] == [("a.py", 50), ("b.py", 30)]
    assert merged.structured_content is None
    assert text(log) == "start\nconnection retry  [repeated 200 times]\ndone"
    assert text(exact).count("connection retry") == 200  # exact text, nothing merged


@pytest.mark.anyio
async def test_big_result_is_limited_to_a_tenth(config):
    async with proxy(config) as client:
        preview = await run(client, "fake.big_rows")
    body = json.loads(text(preview))  # the first block is valid JSON on its own
    table = body["rows"]  # the records, with each key written once
    assert body["total"] == 1000 and table["columns"] == ["id", "name", "city"] and len(table["rows"]) == 100
    assert "first 100 of 1,000 items" in everything(preview) and "grep" in everything(preview)
    assert preview.structured_content is None  # otherwise the full data would leak past the limit


@pytest.mark.anyio
@pytest.mark.parametrize("mode,version", [("legacy", "2025-11-25"), ("auto", "2026-07-28")])
@pytest.mark.parametrize("action", ["accept", "decline", "cancel"])
async def test_the_person_is_asked_before_loading_everything(config, mode, version, action):
    asked = []

    async def on_elicit(context, params):
        asked.append(params.message)
        return types.ElicitResult(action=action, content={} if action == "accept" else None)

    async with proxy(config, mode=mode, elicitation_callback=on_elicit) as client:
        assert client.session.protocol_version == version
        preview = await run(client, "fake.big_rows")
        result_id = PREVIEW_ID.search(everything(preview)).group(1)
        # The model claiming the user agreed is not enough when the client can ask the user.
        full = await client.call_tool("load_full_result", {"result_id": result_id, "user_confirmed": True})

    assert len(asked) == 1 and "fake.big_rows" in asked[0]
    if action == "accept":
        assert len(json.loads(text(full))["rows"]) == 1000
    else:
        assert "did not approve" in text(full)


@pytest.mark.anyio
async def test_without_elicitation_the_model_must_confirm(config):
    async with proxy(config) as client:
        preview = await run(client, "fake.big_rows")
        result_id = PREVIEW_ID.search(everything(preview)).group(1)
        refused = await client.call_tool("load_full_result", {"result_id": result_id})
        full = await client.call_tool("load_full_result", {"result_id": result_id, "user_confirmed": True})
        unknown = await client.call_tool("load_full_result", {"result_id": "r_nope", "user_confirmed": True})
    assert text(refused).startswith("Not loaded")
    assert len(json.loads(text(full))["rows"]) == 1000
    assert unknown.is_error


@pytest.mark.anyio
async def test_a_server_can_be_listed_by_name(config):
    async with proxy(config) as client:
        listed = text(await client.call_tool("search_tools", {"server": "fake"}))
        nothing = await client.call_tool("search_tools", {})
        unknown = await client.call_tool("search_tools", {"server": "nope"})
    assert listed.startswith("Tools of fake (call as fake.<name>): greet, big_rows")
    assert "delete_everything" not in listed
    assert nothing.is_error and unknown.is_error


@pytest.mark.anyio
async def test_http_server_and_token_from_the_environment(tmp_path, monkeypatch):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = subprocess.Popen([sys.executable, str(ROOT / "tests" / "fake_server.py"), str(port)])
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                time.sleep(0.1)
        url = f"http://127.0.0.1:{port}/mcp"
        path = tmp_path / "servers.json"
        path.write_text(json.dumps({"mcpServers": {
            "web": {"url": url, "headers": {"Authorization": "Bearer ${TEST_TOKEN}"}},
            "unset": {"url": url, "headers": {"Authorization": "Bearer ${NOT_SET_ANYWHERE}"}},
        }}))
        # The SDK gives the proxy a minimal environment, so pass the variable explicitly.
        params = StdioServerParameters(
            command=sys.executable, args=[str(ROOT / "lean_mcp_proxy.py"), str(path)], env={"TEST_TOKEN": "t"}
        )
        async with Client(params, read_timeout_seconds=30) as client:
            tools = (await client.list_tools()).tools
            hello = await run(client, "web.greet")
        assert "web (8)" in tools[0].description and "unset" not in tools[0].description
        assert text(hello) == "hello world"
    finally:
        server.terminate()
        server.wait(timeout=10)


@pytest.mark.anyio
async def test_all_tool_names_are_listed_up_front_unless_over_budget(config):
    async with proxy(config) as client:
        listed = (await client.list_tools()).tools[1].input_schema["properties"]["name"]["enum"]
    params = StdioServerParameters(
        command=sys.executable, args=[str(ROOT / "lean_mcp_proxy.py"), str(config), "--names-budget", "0"]
    )
    async with Client(params, read_timeout_seconds=30) as client:
        search_only = (await client.list_tools()).tools
    assert {"fake.greet", "fake.big_rows", "fake.retry_log", "fake.explode"} <= set(listed)
    assert "fake.delete_everything" not in listed
    assert search_only[1].input_schema["properties"]["name"] == {"type": "string"}
    assert "list all its tool names" in search_only[0].description


@pytest.mark.anyio
async def test_read_only_tools_have_their_own_way_in(config):
    async with proxy(config) as client:
        described = json.loads(text(await client.call_tool("describe_tool", {"name": "fake.app_log"})))
        other = json.loads(text(await client.call_tool("describe_tool", {"name": "fake.greet"})))
        allowed = await client.call_tool("call_readonly_tool", {"name": "fake.app_log"})
        refused = await client.call_tool("call_readonly_tool", {"name": "fake.greet"})
    assert described["annotations"] == {"readOnlyHint": True} and "annotations" not in other
    assert PREVIEW_ID.search(everything(allowed))
    assert refused.is_error and "not marked read-only" in text(refused)


@pytest.mark.anyio
async def test_small_parts_are_free_but_paging_through_everything_needs_approval(config):
    async with proxy(config) as client:
        preview = await run(client, "fake.app_log")
        assert "ERROR" not in everything(preview)  # it is in the middle
        result_id = PREVIEW_ID.search(everything(preview)).group(1)

        async def load(**args):
            return text(await client.call_tool("load_full_result", {"result_id": result_id, **args}))

        found = await load(grep="error")
        pages = [await load(offset=offset, limit=50) for offset in range(0, 600, 50)]
        approved = await load(offset=550, limit=50, user_confirmed=True)
        too_much = await load(limit=600)
    assert "400: 2026-01-01T10:06:40 ERROR disk full" in found
    allowed = [page for page in pages if not page.startswith("Not loaded")]
    assert 1 <= len(allowed) < 6 and pages[-1].startswith("Not loaded")
    assert sum(map(len, [found, *allowed])) <= 2000 * 4
    assert "599: " in approved and too_much.startswith("Not loaded")


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_the_person_is_asked_before_a_large_part(config, mode):
    asked = []

    async def on_elicit(context, params):
        asked.append(params.message)
        return types.ElicitResult(action="accept", content={})

    async with proxy(config, mode=mode, elicitation_callback=on_elicit) as client:
        preview = await run(client, "fake.app_log")
        result_id = PREVIEW_ID.search(everything(preview)).group(1)
        small = await client.call_tool("load_full_result", {"result_id": result_id, "tail": 2})
        assert not asked
        large = await client.call_tool("load_full_result", {"result_id": result_id, "limit": 600})
    assert "599: " in text(small) and "599: " in text(large)
    assert len(asked) == 1 and "this part of the result of fake.app_log" in asked[0]


def test_a_server_that_says_python_does_not_get_the_proxys_own(monkeypatch):
    own, other = os.path.abspath("tool-env"), os.path.abspath("elsewhere")
    monkeypatch.setattr(sys, "prefix", own)
    monkeypatch.setattr(sys, "executable", os.path.join(own, "bin", "python"))
    monkeypatch.setenv("PATH", os.pathsep.join([os.path.join(own, "bin"), other]))
    leave_own_environment()
    assert os.environ["PATH"] == other


@pytest.mark.anyio
async def test_saved_rows_can_be_filtered_like_a_query(config):
    async with proxy(config) as client:
        preview = await run(client, "fake.big_rows")
        result_id = PREVIEW_ID.search(everything(preview)).group(1)

        async def load(**args):
            return await client.call_tool("load_full_result", {"result_id": result_id, **args})

        found = await load(where=["id>=998"], fields=["name"])
        wrong = await load(where=["nmae=user1"])
    assert text(found) == "[2 of 2 matching rows]\n998: user998\n999: user999"
    assert wrong.is_error and "Fields: id, name, city" in text(wrong)


@pytest.mark.anyio
async def test_saved_rows_can_be_grouped_and_totalled(config):
    async with proxy(config) as client:
        result = await client.call_tool("call_tool", {"name": "fake.big_rows", "arguments": {"count": 1000}})
        footer = everything(result)
        assert "Over all 1,000 rows" in footer and "group_by/stats" in footer
        result_id = PREVIEW_ID.search(footer)[1]
        args = {"result_id": result_id, "group_by": ["city"], "stats": ["count", "max:id"]}
        totals = text(await client.call_tool("load_full_result", args))
        assert '"columns":["city","count","max:id"]' in totals and "1000" in totals


@pytest.mark.anyio
async def test_indentation_is_dropped_only_when_the_server_gives_the_data_too(config):
    async with proxy(config) as client:
        result = await client.call_tool("call_tool", {"name": "fake.settings"})
        assert text(result).startswith('{"k0":0,"k1":1,') and result.structured_content is None
        exact = await client.call_tool("call_tool", {"name": "fake.settings", "distinct": False})
        assert text(exact).startswith('{\n  "k0": 0,') and exact.structured_content["k99"] == 99
