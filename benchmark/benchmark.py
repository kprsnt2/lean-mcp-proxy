#!/usr/bin/env python3
"""Measure what the proxy saves, on real MCP servers.

    (cd benchmark && npm install)          # tokenizer
    python benchmark/benchmark.py [path-to-a-git-repo]

Token counts use the o200k_base tokenizer, so they are estimates, not Claude's exact counts.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import typing
from pathlib import Path

import anyio

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from lean_mcp_proxy import Proxy, connect, load_config  # noqa: E402
from results import compact  # noqa: E402


# The MCP SDK starts servers with a minimal environment. Pass network settings on,
# so that npx and uvx also work behind a proxy or a custom certificate.
NETWORK_VARS = (
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "UV_NATIVE_TLS", "NPM_CONFIG_USERCONFIG",
)

SQL_FILL = (
    "INSERT INTO orders WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<600) "
    "SELECT i, CASE i%3 WHEN 0 THEN 'Hyderabad' WHEN 1 THEN 'Pune' ELSE 'Chennai' END, "
    "CASE i%2 WHEN 0 THEN 'paid' ELSE 'pending' END FROM n"
)


def tokens(texts: list[str]) -> list[int]:
    done = subprocess.run(
        ["node", str(HERE / "count.js")], input=json.dumps(texts), capture_output=True, text=True, cwd=HERE, check=True
    )
    return json.loads(done.stdout)


def joined(result) -> str:
    """Every text block the model would read."""
    return "\n".join(c.text for c in result.content if c.type == "text")


def definition(tool) -> str:
    return compact({"name": tool.name, "description": tool.description, "input_schema": tool.input_schema})


def synthetic_log() -> str:
    lines = []
    for minute in range(40):
        lines.append(f"2026-12-27T10:{minute:02d}:00 INFO batch {minute} started")
        lines += [f"2026-12-27T10:{minute:02d}:{second:02d} WARN connection refused, retrying in 1s" for second in range(1, 26)]
        lines.append(f"2026-12-27T10:{minute:02d}:59 INFO batch {minute} finished")
    return "\n".join(lines)


async def main(repo: str | None) -> None:
    work = Path(os.environ.setdefault("BENCH_DIR", tempfile.mkdtemp()))
    shutil.copy(typing.__file__, work / "typing.py")
    (work / "app.log").write_text(synthetic_log())
    (work / "demo.db").unlink(missing_ok=True)
    specs = load_config(str(HERE / "servers.json"))
    network = {name: os.environ[name] for name in NETWORK_VARS if name in os.environ}
    for spec in specs.values():
        spec["env"] = {**network, **spec.get("env", {})}

    async with connect(specs, 180) as servers:
        missing = set(specs) - set(servers)
        if missing:
            raise SystemExit(f"servers failed to start: {sorted(missing)}")
        proxy = Proxy(servers, specs)

        # 1. What sits in context before the first question.
        print("## Tool definitions in context\n")
        print("| Server | Tools | Tokens |\n|---|---|---|")
        direct = 0
        for name, (_, tools) in servers.items():
            total = sum(tokens([definition(t) for t in tools]))
            direct += total
            print(f"| {name} | {len(tools)} | {total:,} |")
        instructions = proxy.server().instructions or ""
        lean = sum(tokens([definition(t) for t in proxy.tools()] + [instructions]))
        print(f"| **All, loaded directly** | **{len(proxy.catalog)}** | **{direct:,}** |")
        print(f"| **Through the proxy** | **{len(proxy.tools())}** | **{lean:,}** |\n")
        bare = Proxy(servers, specs, names_budget=0)
        without = sum(tokens([definition(t) for t in bare.tools()] + [bare.server().instructions]))
        named = bool(proxy.listed_names())
        print(f"Listing every tool name up front accounts for {lean - without:,} of those tokens.\n")

        # 2. What discovery costs, and whether it finds the right tool.
        print("## Keyword search (the fallback)\n")
        print("| Question set | Tasks | Right tool first | In top 5 | In top 8 (default) |\n|---|---|---|---|---|")
        tuning = json.loads((HERE / "queries.json").read_text())
        held = json.loads((HERE / "queries_heldout.json").read_text())
        haiku = json.loads((HERE / "haiku_heldout.json").read_text())  # one recorded run of each kind
        sets = (
            ("Tuning set, request as the query", [(task, None, want) for task, want in tuning]),
            ("Held-out set, request as the query", [(task, None, want) for task, want in held]),
            ("Held-out set, query written by Claude Haiku", [(haiku[t]["query"], haiku[t]["server"], w) for t, w in held]),
        )
        describes = [proxy.describe({"name": want[0]}).content[0].text for _, want in tuning + held]
        for label, rows in sets:
            ranks, searches = [], []
            for query, server, expected in rows:
                hits = proxy.index.search(query, 8, server)
                ranks.append(next((i + 1 for i, hit in enumerate(hits) if hit in expected), 99))
                searches.append(proxy.search({"query": query, "server": server}).content[0].text)
            top = [f"{sum(r <= k for r in ranks) / len(ranks):.0%}" for k in (1, 5, 8)]
            print(f"| {label} | {len(rows)} | {top[0]} | {top[1]} | {top[2]} |")
        right = sum(haiku[task]["pick"] in want for task, want in held)
        print(f"\nClaude Haiku picking from the name list (held-out set): {right} of {len(held)} right.")
        search_avg = sum(tokens(searches)) / len(searches)  # of the last set: what a model would really send
        describe_avg = sum(tokens(describes)) / len(describes)
        listings = tokens([proxy.search({"server": s}).content[0].text for s in proxy.servers])
        print(f"\nAverage tokens: one search {search_avg:,.0f}, one describe {describe_avg:,.0f}, "
              f"listing one server's tool names {sum(listings) / len(listings):,.0f}.")
        print("\n| Context for tools | Tokens | Saved |\n|---|---|---|")
        for label, n in (("1 new tool", 1), ("5 new tools", 5), ("10 new tools", 10)):
            cost = lean + n * (describe_avg if named else search_avg + describe_avg)
            how = "describe" if named else "search + describe"
            print(f"| {label} ({how} each) | {cost:,.0f} | {1 - cost / direct:.0%} |")

        # 3. Large and repetitive results from real tool calls.
        sqlite = servers["sqlite"][0]
        await sqlite.call_tool("write_query", {"query": "CREATE TABLE orders(id INTEGER, city TEXT, status TEXT)"})
        await sqlite.call_tool("write_query", {"query": SQL_FILL})
        cases = [
            ("SQL: 600 rows", "sqlite.read_query", {"query": "SELECT * FROM orders"}),
            ("SQL: 600 rows, only 6 distinct", "sqlite.read_query", {"query": "SELECT city, status FROM orders"}),
            ("Source file (typing.py)", "filesystem.read_text_file", {"path": str(work / "typing.py")}),
            ("Log with retry spam (synthetic)", "filesystem.read_text_file", {"path": str(work / "app.log")}),
        ]
        if repo:
            cases.insert(2, ("git log, 200 commits", "git.git_log", {"repo_path": repo, "max_count": 200}))
        print("\n## Tool results\n")
        print("| Case | Without proxy | With proxy | Saved | What happened |\n|---|---|---|---|---|")
        for label, name, arguments in cases:
            entry = proxy.catalog[name]
            raw = await entry.client.call_tool(entry.tool.name, arguments)
            lean_result = await proxy.call({"name": name, "arguments": arguments})
            if raw.is_error or lean_result.is_error:
                raise SystemExit(f"{label}: {joined(raw)[:200]}")
            text = joined(lean_result)
            before, after = tokens([joined(raw), text])
            how = []
            if "times in between are not shown" in text:
                how.append("distinct (in-between times dropped)")
            elif "[repeated " in text or "[DISTINCT" in text:
                how.append("distinct (nothing lost)")
            if "[PREVIEW: " in text:
                how.append("preview: " + text.split("[PREVIEW: ")[1].split(".")[0])
            print(f"| {label} | {before:,} | {after:,} | {1 - after / before:.0%} | {', '.join(how)} |")


if __name__ == "__main__":
    anyio.run(main, sys.argv[1] if len(sys.argv) > 1 else None)
