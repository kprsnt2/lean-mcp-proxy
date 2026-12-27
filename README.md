# lean-mcp-proxy

Put many MCP servers behind four small tools. The model sees every tool's name, loads a tool's full definition only when it needs it, and reads large or repetitive results in a much shorter form.

```
MCP client  <──>  lean-mcp-proxy  <──>  filesystem, git, GitHub, Notion, ...
(sees 4 tools)    names · DISTINCT · LIMIT
```

## Results

Measured on 11 real MCP servers with 162 tools. Token counts use the `o200k_base` tokenizer, so they are estimates for other models.

**Tool definitions**

| What is in context | Tokens | Saved |
|---|---|---|
| All 162 tools loaded directly | 40,435 | |
| The proxy's 4 tools, including all 162 names | 1,248 | 97% |
| After reading 1 tool's definition | 1,466 | 96% |
| After reading 5 | 2,340 | 94% |
| After reading 10 | 3,431 | 92% |

**Tool results**

| Case | Direct | Proxy | Saved | How |
|---|---|---|---|---|
| SQL, 600 rows | 11,402 | 844 | 93% | preview of first 10% |
| SQL, 600 rows with 6 distinct values | 7,802 | 100 | 99% | DISTINCT, nothing lost |
| `git log`, 200 commits | 15,913 | 1,698 | 89% | preview of first 10% |
| 133 KB Python source file | 30,899 | 2,869 | 91% | preview of first 10% |
| Log with retry spam (synthetic) | 12,439 | 2,159 | 83% | DISTINCT, nothing lost |

A preview saves tokens only if it is enough. Loading the full result afterwards costs the preview plus the full result.

**Finding the right tool**, on 47 requests in everyday words such as "get rid of the old temp file":

| | All tools loaded directly | Proxy, search only (`--names-budget 0`) | Proxy, names listed (default) |
|---|---|---|---|
| Tool definitions in context | 40,435 tokens | 343 tokens | 1,248 tokens |
| Added for each new tool used | nothing | about 350 tokens (search + definition) | about 220 tokens (definition) |
| Right tool on the first try | not measured | 42 of 47 (89%) | 46 of 47 (98%) |
| Right tool among the 8 search results | | 47 of 47 (100%) | |

Both proxy columns are single runs of Claude Haiku. With search only, it saw the search tool's description, wrote one search per request and could narrow it to one server. With names listed, it saw the names and picked one. Keyword search does much worse when given a request word for word (40% first, 70% in the top 8), so the model's choice of words matters.

Listing the names buys a better first pick and costs about 900 tokens up front. It works out cheaper only in sessions that use seven or more different tools.

The requests were not used to tune anything, but the author of the code wrote them. This measures picking a tool, not finishing a task.

## The four tools

| Tool | What it does |
|---|---|
| `search_tools` | Keyword search (BM25), as a fallback. With only `server`, lists that server's tool names. |
| `describe_tool` | Full input schema of one tool. Its `name` field is an `enum` of every tool. |
| `call_tool` | Runs a tool, then applies DISTINCT and LIMIT to the result. |
| `load_full_result` | Returns a previewed result in full, after the user agrees. |

**Names up front:** the names are listed while they fit in `--names-budget` (default 3,000 tokens, estimated at 4 characters per token, which is room for a few hundred tools). Past that, or with `--names-budget 0`, the definitions drop to about 350 tokens and the model finds tools by keyword search instead.

**DISTINCT** merges identical rows, list items or text blocks and keeps a count. In plain text only back-to-back repeated lines are merged, so code and logs keep their order. It is skipped when it would save little. Pass `distinct: false` to get exact text.

**LIMIT** applies when a result is still over about 2,000 tokens. The model gets the first 10% (whole rows where possible) and a `result_id`.

**Confirmation:** if the client supports MCP elicitation, the proxy asks the user directly. If it doesn't, the model is told to ask and to send `user_confirmed: true`. In that case the proxy has to trust the model.

## Quick start

```bash
git clone https://github.com/kprsnt2/lean-mcp-proxy
cd lean-mcp-proxy
pip install -r requirements.txt
cp servers.example.json servers.json      # then edit it
```

Add the proxy to your client instead of the individual servers:

```json
{"mcpServers": {"lean": {"command": "python", "args": ["/path/lean_mcp_proxy.py", "/path/servers.json"]}}}
```

For Claude Code: `claude mcp add lean -- python /path/lean_mcp_proxy.py /path/servers.json`

The first start can be slow while `npx` or `uvx` download packages.

### Configuration

`servers.json` uses the usual `mcpServers` shape.

- Local servers: `command`, `args`, `env`, `cwd`
- HTTP servers: `url`, `headers`
- `exclude`: tool name patterns to hide, such as `["delete_*"]`
- `${VAR}` in `args`, `env`, `url` and `headers` is read from the environment, so tokens stay out of the file

Local servers get a minimal environment. List anything else they need under `env`.

Options: `--threshold 2000` (tokens before previewing), `--ratio 0.1` (share shown), `--names-budget 3000` (see above), `--timeout 120` (seconds).

## Before you rely on it

- **Permissions get coarser.** Your client sees one `call_tool`, so "always allow" covers every tool behind it, including destructive ones. Hide those with `exclude`.
- **Upstream transfer is unchanged.** Servers still send the full result to the proxy. The saving is in what the client and model receive.
- **A preview is partial data.** Use the tool's own filters where it has them.
- **Some clients already load tools on demand** (Claude Code does by default). There the definition savings matter much less.

Other tool-search proxies exist. This one aims to be small and readable, with result shrinking built in.

## Limitations

- Tools only: no resources, prompts, sampling, or questions from upstream servers
- The tool list is read once at startup
- Images and embedded resources pass through unchanged
- The fallback search is keyword-based, with a small synonym list and no embeddings
- The last 20 previewed results are kept in memory

## Tests and benchmark

```bash
pip install pytest && python -m pytest

# benchmark: needs Node 24+ and uv; downloads the servers on first run
(cd benchmark && npm install)
python benchmark/benchmark.py /path/to/a/git/repo
```

The script reproduces the token and search numbers. It scores the recorded Haiku answers in `benchmark/haiku_heldout.json` but does not call a model.

Tested with Python 3.13 and MCP Python SDK 2.3.0. The `git log` row used the `modelcontextprotocol/python-sdk` repository at commit `528341b`.

## License

[MIT](LICENSE)
