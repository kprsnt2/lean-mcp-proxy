# lean-mcp-proxy

Put many MCP servers behind a few small tools. The model sees every tool's name, loads a tool's full definition only when it needs it, and reads large or repetitive results in a much shorter form. It can filter, sort and total a large result without loading it.

```
MCP client  <──>  lean-mcp-proxy  <──>  filesystem, git, GitHub, Notion, ...
(sees 5 tools)    names · DISTINCT · tables · LIMIT · totals
```

## Use it with the MCP servers you already have

There is nothing to host and no code to paste into a chat. The proxy runs on your computer and your app starts it, like any local MCP server. You need [uv](https://docs.astral.sh/uv/getting-started/installation/).

**1. Move your servers into a file.** Create `servers.json` with the `mcpServers` block from your app's config, unchanged:

```json
{
  "mcpServers": {
    "filesystem": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "/Users/you/projects"]},
    "github": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"], "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": "..."}}
  }
}
```

**2. In your app, replace those entries with the proxy.**

Claude Desktop (Settings → Developer → Edit Config):

```json
{
  "mcpServers": {
    "lean": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/kprsnt2/lean-mcp-proxy", "lean-mcp-proxy", "/Users/you/servers.json"]
    }
  }
}
```

Claude Code:

```bash
claude mcp add lean -- uvx --from git+https://github.com/kprsnt2/lean-mcp-proxy lean-mcp-proxy /path/to/servers.json
```

ChatGPT desktop app and Codex, which share one config (the app also has Settings → MCP servers → Add server):

```bash
codex mcp add lean -- uvx --from git+https://github.com/kprsnt2/lean-mcp-proxy lean-mcp-proxy /path/to/servers.json
```

Codex, which runs MCP for the Codex CLI and shares settings with the ChatGPT desktop app, already loads tools on demand, so expect little saving there. See [Test the token savings in ChatGPT](docs/chatgpt-test.md).

Cursor, VS Code and other apps that run local MCP servers take the same command and arguments.

**3. Restart the app** (quit it fully), then ask for something one of your servers can do. The first start is slower while packages download.

If it doesn't start:

- A desktop app can't find `uvx`: use its full path, from `which uvx` (macOS, Linux) or `where uvx` (Windows).
- One server is missing: it failed to start. The reason is in the app's MCP log.
- Use absolute paths.

`servers.json` may hold tokens, so keep it private. The command above installs from `main`; to stay on a version you have read, add the commit: `git+https://github.com/kprsnt2/lean-mcp-proxy@<commit>`.

### What works

| Your setup | Works? |
|---|---|
| Local servers (`command`) | Yes |
| Remote servers that take a token in a header (`url`, `headers`) | Yes |
| Remote servers that sign you in through the browser (OAuth) | Yes, after a one-time `login` (below) |
| Older SSE servers | No |
| Connectors added inside claude.ai or ChatGPT | No, they aren't in a file the proxy can read |
| claude.ai (web, mobile) | No. It only reaches servers on the internet, and the proxy runs locally |
| ChatGPT on the web | Only through OpenAI's [Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels), which needs a Platform account and API key. Not tested |

### Servers that need a password or a sign-in

**API key, token or password:** put it in a header. `${NAME}` is filled from the environment, so the secret stays out of the file.

```json
"reports": {"url": "https://reports.example.com/mcp", "headers": {"Authorization": "Bearer ${REPORTS_TOKEN}"}}
```

For a user name and password (HTTP Basic), use `"Basic ${REPORTS_BASIC}"`, where the variable holds `user:password` in base64. A local server reads its own from `env`.

**Sign-in in the browser (OAuth):** add the server with its `url`, then sign in once from a terminal.

```bash
uvx --from git+https://github.com/kprsnt2/lean-mcp-proxy lean-mcp-proxy login /path/to/servers.json office
```

Your browser opens. Sign in as usual, then restart your app. The tokens are saved in `~/.lean-mcp-proxy/` (on macOS and Linux only you can read the files) and renewed from there. The model never sees them. Run `login` again to change accounts, and delete that folder to sign out.

**If the sign-in service won't register new apps** (common with office accounts, for example Microsoft Entra ID), ask your IT team for a client ID that allows `http://localhost:33418/callback` as its redirect address:

```json
"office": {"url": "https://mcp.example.com/mcp", "oauth": {"client_id": "...", "scope": "..."}}
```

`client_secret` (use `${VAR}`) and `port` can be set there too.

This is tested against a stand-in sign-in service, not a real company's. For an office account, check that your company allows a tool like this to hold the sign-in. Client certificates and cookie logins are not supported.

### Should it be hosted?

Not for Claude Desktop, Claude Code, the ChatGPT desktop app or Codex: run it locally. claude.ai would need a hosted server, and the proxy can't be one yet, because it has no HTTP mode and no sign-in. A hosted copy would hold your servers' tokens, so anyone who reached it could use your accounts. If that is added later, it should be one private copy per person.

## Results

Token counts use the `o200k_base` tokenizer, so they are estimates for other models.

### 11 real MCP servers, 162 tools

**Tool definitions**

| What is in context | Tokens | Saved |
|---|---|---|
| All 162 tools loaded directly | 40,435 | |
| The proxy's 5 tools, including all 162 names | 1,528 | 96% |
| After reading 1 tool's definition | 1,764 | 96% |
| After reading 5 | 2,710 | 93% |
| After reading 10 | 3,893 | 90% |

**Tool results**

| Case | Direct | Proxy | Saved | How |
|---|---|---|---|---|
| SQL, 600 rows | 11,402 | 609 | 95% | first 10% of rows as a table, with totals over all rows |
| SQL, 600 rows with 6 distinct values | 7,802 | 100 | 99% | DISTINCT, nothing lost |
| `git log`, 200 commits | 15,913 | 1,739 | 89% | first and last 5% of lines |
| 133 KB Python source file | 30,899 | 1,880 | 94% | first and last lines, up to the preview limit |
| Log with retry spam (synthetic) | 24,439 | 450 | 98% | DISTINCT ignoring timestamps, then first and last 5% |

A preview saves tokens only if it is enough. Reading more costs what you read on top of the preview, and filtering keeps that small: on the 600 rows above, counting them by city and status takes 73 tokens, and the ids of the pending Pune orders (the first 50 of 100 matches) take 262.

**Smaller with nothing cut:** rows sent as a table went from 572 to 272 tokens for 30 rows and from 1,902 to 832 for 100. Both were then small enough to send whole.

### A very large server: Microsoft 365

[`@softeria/ms-365-mcp-server`](https://www.npmjs.com/package/@softeria/ms-365-mcp-server) 0.208.1, tool definitions only (reading real results needs a sign-in):

| Server setting | Tools | Direct | Through the proxy |
|---|---|---|---|
| `--preset mail` | 55 | 64,423 | 956 |
| default | 203 | 247,059 | 2,067 |
| `--org-mode` | 392 | 514,248 | 3,608 |

With the names in front of it, Claude Haiku picked the right tool for all of 24 test requests, at 55 tools and at 392. The requests were written after seeing the names, and each size was run once. This server also has a `--discovery` mode of its own, which is smaller still up front (928 tokens) if it is the only server you use.

### The kprsnt.in MCP servers

Two servers with 22 tools, run locally from the site's repository:

- Tool definitions: 2,563 → 766 tokens.
- 21 read-only calls: 34,597 → 12,550 tokens (64% less). The five large results were previewed, for example `get_hiring_evidence` 6,319 → 718 and `get_my_resume` 4,188 → 487. Four more got smaller with nothing cut, for example `get_ai_eco_telemetry` 1,634 → 1,148. The other 12 passed through unchanged.

### Finding the right tool

47 requests in everyday words, such as "get rid of the old temp file", against the 162 tools:

| | All tools loaded directly | Proxy, search only (`--names-budget 0`) | Proxy, names listed (default) |
|---|---|---|---|
| Tool definitions in context | 40,435 tokens | 623 tokens | 1,528 tokens |
| Added for each new tool used | nothing | about 370 tokens (search + definition) | about 240 tokens (definition) |
| Right tool on the first try | not measured | 42 of 47 (89%) | 46 of 47 (98%) |
| Right tool among the 8 search results | | 47 of 47 (100%) | |

Both proxy columns are single runs of Claude Haiku. With search only, it saw the search tool's description, wrote one search per request and could narrow it to one server. With names listed, it saw the names and picked one. Keyword search does much worse when given a request word for word (40% first, 70% in the top 8), so the model's choice of words matters.

Listing the names buys a better first pick and costs about 900 tokens up front. It works out cheaper only in sessions that use seven or more different tools. The requests were not used to tune anything, but the author of the code wrote them. This measures picking a tool, not finishing a task.

## The tools

| Tool | What it does |
|---|---|
| `search_tools` | Keyword search (BM25), as a fallback. With only `server`, lists that server's tool names. |
| `describe_tool` | Input schema and annotations of one tool. Its `name` field is an `enum` of every tool. |
| `call_tool` | Runs a tool, then shrinks the result: DISTINCT, tables, LIMIT. |
| `call_readonly_tool` | The same, only for tools their server marks read-only. Listed when there are any. |
| `load_full_result` | Reads more of a previewed result: filtered rows, totals, a part of it, or all of it once you agree. |

**Names up front:** the names are listed while they fit in `--names-budget` (default 8,000 tokens, room for about a thousand tools). Past that, or with `--names-budget 0`, the model finds tools by keyword search.

**DISTINCT** merges identical rows, list items or text blocks and keeps a count. In plain text only back-to-back repeated lines are merged, so code and logs keep their order. Lines that differ only in a leading timestamp (`2026-12-28T10:00:00 ...`) are merged too: the first line, the count and the last time are kept, the times in between are not. It is skipped when it would save little. Pass `distinct: false` to get exact text.

**Tables** shrink JSON without cutting anything. Three or more records with the same keys are sent as `{"columns": [...], "rows": [[...]]}`, so each key is written once. Indented JSON also loses its extra spaces when the server sends the same data in structured form. Both are done only if the text gets at least a fifth smaller. A JSON file you read can be shown as a table too, so ask for `distinct: false` before editing one: it turns both off.

**LIMIT** applies when a result is still over about 2,000 tokens, and gives the model a `result_id`:

- Lists of rows: the first 10%, then totals over **all** rows (sums of number fields, counts of repeating values).
- Plain text: the first and last 5% of lines, because errors are usually at the end.
- Other JSON: long strings and lists are cut short and marked with `…`, and it stays valid JSON.

A preview also has a maximum of about 2,000 tokens, so a very large result shows less than those shares. The proxy only estimates tokens: dense text full of quotes and numbers can come to about 3,000.

The data comes in the first text block. What was merged or cut is said in a second one.

**Reading more:** `load_full_result` reads the saved copy, so the tool doesn't run again.

- JSON: `where` picks rows (`city=Pune`, `total>100`, `date>=2026-01-01`, `name~^a`; all must hold), `fields` keeps only those fields, and `path` starts from a nested value such as `data.results`.
- Text: `grep` takes a regular expression.
- Totals: `group_by` and `stats` (`count`, `sum:x`, `avg:x`, `min:x`, `max:x`, `distinct:x`) work like SQL's `GROUP BY`. The proxy does the arithmetic, not the model.
- Order: `sort` takes a column, with `-` for largest first. So `group_by: ["city"]`, `stats: ["sum:total"]`, `sort: "-total"`, `limit: 5` is the top five cities.
- Any of these: `offset` and `limit` (50 rows unless you say otherwise), or `tail`.

A misspelled field name returns the real field names, so it can't be mistaken for "no matches". Parts are free up to about 2,000 tokens per result. Beyond that, and for the whole result, you are asked first.

These are a few fixed operations, not `jq` or a code sandbox. `jq` programs can read environment variables, where your tokens may be, and can loop forever.

**Confirmation:** if the client supports MCP elicitation, the proxy asks you directly. If it doesn't, the model is told to ask and to send `user_confirmed: true`. In that case the proxy has to trust the model.

## Configuration

`servers.json` uses the usual `mcpServers` shape.

- Local servers: `command`, `args`, `env`, `cwd`
- HTTP servers: `url`, `headers`
- `exclude`: tool name patterns to hide, such as `["delete_*"]`
- `${VAR}` in `args`, `env`, `url` and `headers` is read from the proxy's environment, so tokens can stay out of the file (set them under `env` in the app's entry for the proxy)

Local servers get a minimal environment. List anything else they need under `env`.

Options, after the file name: `--threshold 2000` (tokens before previewing), `--ratio 0.1` (share shown), `--max-preview 2000` (most tokens in a preview), `--names-budget 8000` (see above), `--timeout 120` (seconds).

## Before you rely on it

- **Permissions get coarser.** Your app sees `call_tool` and `call_readonly_tool`, not the tools behind them. Auto-approving `call_readonly_tool` trusts each server's own `readOnlyHint`. Auto-approving `call_tool` covers every tool behind it, including destructive ones, so hide those with `exclude`.
- **Upstream transfer is unchanged.** Servers still send the full result to the proxy. The saving is in what the app and model receive.
- **A preview is partial data.** Use the tool's own filters where it has them.
- **Token limits are estimates.** The proxy weighs characters by kind, which is rougher for non-Latin scripts.
- **Some apps already load tools on demand** (Claude Code and Codex do by default). There the definition savings matter much less, and shorter results are the main gain.

Other tool-search proxies exist. This one aims to be small and readable, with result shrinking built in.

## Limitations

- Tools only: no resources, prompts, sampling, or questions from upstream servers
- The tool list is read once at startup
- Images and embedded resources pass through unchanged
- The fallback search is keyword-based, with a small synonym list and no embeddings
- Totals cover only what the tool returned. If a server sends 100 rows of 10,000, they are totals of those 100
- Results of two tools can't be joined
- The last 20 previewed results are kept in memory
- Python-style rows (`[{'id': 1}, ...]`) over 1 MB are treated as text, to avoid using a lot of memory

## Development

```bash
git clone https://github.com/kprsnt2/lean-mcp-proxy
cd lean-mcp-proxy
pip install -r requirements.txt pytest
python -m pytest
python lean_mcp_proxy.py servers.example.json   # after editing it

# benchmark: needs Node 24+ and uv; downloads the servers on first run
(cd benchmark && npm install)
python benchmark/benchmark.py /path/to/a/git/repo
```

The benchmark script reproduces the numbers for the 162 tools. It scores the recorded Haiku answers in `benchmark/haiku_heldout.json` but does not call a model.

Tested with Python 3.13 and MCP Python SDK 2.3.0. The `git log` row used the `modelcontextprotocol/python-sdk` repository at commit `528341b`.

## License

[MIT](LICENSE)
