# Test the token savings in ChatGPT

**Expect little or no saving here.** Codex runs MCP servers for the Codex CLI and shares its settings with the ChatGPT desktop app. It already does most of what this proxy does: it loads tool definitions only when needed, and it cuts long results (at about 10,000 tokens by default).

## What we measured

Codex CLI 0.180.0, 11 MCP servers (162 tools), one question that reads a 172 KB file. A stand-in model replayed fixed tool calls, so no OpenAI account was used. A real model may use more or fewer tokens.

| Input tokens for the question | Servers added directly | Through the proxy |
|---|---|---|
| Default model (`gpt-6.3-astra`, which calls tools from code) | 56,908 | 60,303 (6% more) |
| `gpt-5.5` | 53,932 | 42,800 (21% less) |
| Default model with `tool_output_token_limit = 2000`, no proxy | 42,008 | not needed |

- The first request was the same size with no servers, 162 tools, or the proxy (within 70 tokens).
- With the default model the proxy takes one extra step, but leaves a smaller conversation (19k tokens against 32k), so it gets ahead from the next message. The one-line limit beats it on both counts.
- The big savings in the [README](../README.md#results) are for apps and agents that send every tool definition and every full result to the model.

## Save tokens without the proxy

Put this at the top of `~/.codex/config.toml` (Windows: `%USERPROFILE%\.codex\config.toml`), above any `[...]` section:

```toml
tool_output_token_limit = 2000
```

Long results are then cut shorter. The model can ask again with narrower arguments, and when it calls tools from code, its code still sees the whole result.

## Run the test yourself

You need a ChatGPT account ([OpenAI says](https://help.openai.com/en/articles/11369540) Codex is in every plan, including Free), [Node.js](https://nodejs.org) and [uv](https://docs.astral.sh/uv/getting-started/installation/). The example uses the public `kprsnt.in` MCP server; swap in your own.

**1. Install and sign in**

```bash
npm install -g @openai/codex
codex login
```

**2. Test A, the server added directly.** Save a copy of your `config.toml`, remove other `[mcp_servers...]` sections for the test, and add:

```toml
[mcp_servers.kprsnt]
url = "https://kprsnt.in/api/mcp"
required = true
```

From an empty folder, run:

```bash
codex exec --json --skip-git-repo-check "Using only the MCP tools, list the projects on kprsnt.in and the owner's top 5 skills."
```

The last line starts with `{"type":"turn.completed"`. Write down its `input_tokens`.

**3. Test B, through the proxy.** Create `servers.json`:

```json
{"mcpServers": {"kprsnt": {"url": "https://kprsnt.in/api/mcp"}}}
```

In `config.toml`, replace the `[mcp_servers.kprsnt]` section with this one, using the full path to your file (forward slashes on Windows):

```toml
[mcp_servers.lean]
command = "uvx"
args = ["--from", "git+https://github.com/kprsnt2/lean-mcp-proxy", "lean-mcp-proxy", "/Users/you/servers.json"]
required = true
startup_timeout_sec = 120
```

Run the same command again.

**4. Compare.** Run each test three times and compare the middle numbers, because a model does not take the same steps every time. Use the same model for both (`-m` picks one).

Good to know:

- Tools their server marks read-only run without asking. Tools that change things are refused by `codex exec`.
- If a read-only question is refused, the server has not marked its tools. Add `default_tools_approval_mode = "approve"` to that section only if you trust the server and ask it nothing that changes data.
- We have not tested the desktop app itself. It reads the same `config.toml`.

## ChatGPT on the web

chatgpt.com cannot read `config.toml`. It needs an internet address, or OpenAI's [Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels), which can run a local command such as this proxy but needs an OpenAI Platform account and API key. We have not tested it.
