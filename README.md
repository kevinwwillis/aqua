# aqua: Agent Questions & User Answers

An inbox for the questions your coding agents ask you. An agent sends a question together with everything you need
to answer it: findings, tables, links, plots. You read it on a full page, in the browser or on a tablet, pick an
option or type your own answer, and the agent picks up the answer and carries on.

It replaces the one-line question at the end of a chat. Several agents can ask at once; their questions wait in one
list, and each stays open until you answer it, even when the agent's chat has moved on.

![The aqua inbox on a tablet: the context of a question on top, the answer choices below](docs/screenshot-question.png)

*A made-up example question.*

- **Server**: a small FastAPI app with SQLite storage. One process, one data folder.
- **Agents ask** through an MCP server with `ask_user`, `check_answer` and `withdraw_question` tools. A
  command-line tool (standard-library Python) reads or withdraws a question by its id.
- **The page** renders Markdown with interactive unified/split diff views (` ```diff ` / ` ```patch `), inline
  questions, verdicts, rankings, and images; works with touch; and installs as a home-screen web app on an iPad or phone.

## Install

Requires Python 3.10 or newer and [uv](https://docs.astral.sh/uv/).

```bash
uv tool install "aqua[server,mcp] @ git+https://github.com/kevinwwillis/aqua"
```

This installs `aqua-server`, `aqua-mcp` (the MCP server agents ask through), `aqua` (CLI to read or withdraw a
question), and native background-delivery helpers (`aqua-claude-hook`, `aqua-antigravity-relay`,
`aqua-antigravity-hook`, and `aqua-gateway-relay`).

## Run the server

```bash
AQUA_DATA=~/aqua-data aqua-server
```

Then open <http://127.0.0.1:18451>. Questions and uploaded images are stored in `AQUA_DATA`.

| Variable | Default | Meaning |
|---|---|---|
| `AQUA_DATA` | `data` (in the current folder) | Folder for the database and uploaded media |
| `AQUA_HOST` | `127.0.0.1` | Address to listen on |
| `AQUA_PORT` | `18451` | Port |
| `AQUA_TOKEN` | unset | Access token; see [Security](#security) |
| `AQUA_ALLOWED_HOSTS` | local names (any name when a token is set) | Comma-separated host names the server answers to |

## Ask from an agent

Agents ask with the MCP tool `ask_user(title, questions, context_file)` or `ask_user(title, questions, context)`:

- `title`: a few words; it is the line shown in the inbox list.
- `context_file`: the absolute path of a Markdown document read before answering. While the question waits, edits to
  the document update it in the inbox (after 3 seconds without further edits), marked "Updated" with the changed
  paragraphs highlighted; an answer in progress is kept. The answer records which version was on screen.
- `context`: the same Markdown passed as text, for short questions. Local files either one links
  (`![plot](plot.png)`) are uploaded: PNG, JPEG, GIF, WebP, MP4, WebM and PDF, up to 50 MB each. SVG is refused (an
  SVG can carry scripts).
- `questions`: up to 8, each `{"header": "...", "question": "...?", "options": [{"label": "...", "description":
  "..."}], "multiSelect": false}`; `kind` `verdict` or `rank` with an `items` list asks for a verdict on each item or
  an order. The person answering can always type their own answer and add a note.

The call returns at once with the question id. Where the client supports native delivery, a background worker
sends a short message into the asking conversation, `Answer: Aqua notification [aqua:<id>]`, and the agent reads
the answer with `check_answer(question_id)`. Without native delivery, `check_answer` or `aqua answer <id>` (exit
code 3 while it is still waiting; `--wait` to wait) fetch it, and `withdraw_question` or `aqua withdraw <id>` take a question back.

Tell your agents to use it, for example in `CLAUDE.md` or `AGENTS.md`: "Ask me every question through aqua's
`ask_user` tool, with everything I need to answer in its context."

### Agent settings

The CLI and the MCP server read `~/.config/aqua/config.json`; a non-empty environment variable wins over it.

```json
{"url": "http://127.0.0.1:18451", "user_name": "Ada", "token": ""}
```

| Setting | Variable | Meaning |
|---|---|---|
| `url` | `AQUA_URL` | The server's address |
| `user_name` | `AQUA_USER_NAME` | What agents call you ("Ada answered question ..."). Also adds an `ask_ada` MCP tool. |
| `token` | `AQUA_TOKEN` | The server's access token, if it has one |
| `consumer_id` | `AQUA_CONSUMER_ID` | Persistent machine/installation id for background answer delivery |
| `native_client` | `AQUA_NATIVE_CLIENT` | Delivery adapter: `claude-code`, `codex` (auto-routes CLI, desktop app, or gateway), `opencode`, or `antigravity` |
| | `AQUA_SESSION_NAME` | Override the asking session's name shown in the inbox |

### MCP & native background delivery

**Claude Code** (`AQUA_NATIVE_CLIENT=claude-code` + `aqua-claude-hook` on `PreToolUse`/`SessionStart`):

```bash
claude mcp add --scope user aqua -e AQUA_NATIVE_CLIENT=claude-code -- aqua-mcp
```

**Codex** (`~/.codex/config.toml` — one entry auto-routes standalone Codex CLI `0.177.4+` via `codex queue --resume`,
the OpenAI Desktop app via `codex-app-tools`, and gateway-hosted Codex via `aqua-gateway-relay` + `notify.sock`, while
reading thread titles and working directories from `$CODEX_HOME/state_*.sqlite`):

```toml
[mcp_servers.aqua]
command = "aqua-mcp"
env = { AQUA_NATIVE_CLIENT = "codex" }
env_vars = [
  "IO_GATEWAY_NOTIFY_SOCKET",
  "IO_GATEWAY_CHANNEL",
  "IO_GATEWAY_SESSION_TITLE",
  "CODEX_HOME",
  "CODEX_APP_TOOLS_PIPE_PATH",
  "CODEX_MCP_NODE_PATH",
  "CODEX_APP_TOOLS_CALLER_HOST_ID",
  "CODEX_APP_RUNTIME_CLI_PATH",
]
```

**OpenCode** (`AQUA_NATIVE_CLIENT=opencode`): delivers directly via OpenCode's local SDK (`opencode_service_file` +
`node_path`), or through a local chat gateway (`chat_gateway_socket` + `chat_gateway_client`, or `chat_gateway_url`
with optional `chat_gateway_token_file`).

**Google Antigravity** (`AQUA_NATIVE_CLIENT=antigravity`, Linux): uses `aqua-antigravity-relay` (desktop sidecar or
CLI command) plus `aqua-antigravity-hook`, or `aqua-gateway-relay` over `IO_GATEWAY_NOTIFY_SOCKET` for gateway-hosted
`agy acp` workers.

## Use it from a tablet or phone

Serve it over a private network such as [Tailscale](https://tailscale.com) so other devices can reach it, for example
`tailscale serve --bg --https=8460 http://127.0.0.1:18451`. Add that name to the server's allowed hosts
(`AQUA_ALLOWED_HOSTS=my-machine.example.ts.net,127.0.0.1,localhost`) and point every agent's `url` at that address. On
an iPad, open the page in Safari and use Share > Add to Home Screen.

## Security

Without `AQUA_TOKEN`, anyone who can reach the server can read every question and answer them. Keep it on
`127.0.0.1` or a private network. If others can reach it, set `AQUA_TOKEN` to a long random string: agents send it
from their settings, and each browser opens the page once at `<address>/#token=<the token>`. The part after `#`
is not part of the page request, so it stays out of server and proxy logs; the page sends the token once in the body
of a login request, gets a cookie, and removes it from the address. Use HTTPS so the token is not sent in the clear.

The server only answers to the host names in `AQUA_ALLOWED_HOSTS` (by default the local names, or any name once a
token is set), so a website cannot reach a server on your machine by pointing its own domain at `127.0.0.1`.

What else to know:

- **What an ask sends.** Besides the question and context, each ask sends the agent's project folder path, the
  machine's hostname, the session name and, under Claude Code, its session id. They are stored with the question and
  shown in the inbox. Keep that in mind before pointing agents at a server someone else runs.
- **Images in the context.** Local images are uploaded to the server. Images linked from other sites (`![x](https://...)`)
  load from those sites when the question is opened, which tells them the reader's IP address and when it was read.
- **The page renders agent-written Markdown** through a sanitizer (DOMPurify); scripts and raw HTML event handlers
  are removed.

## Development

```bash
uv run --extra server --extra mcp pytest -q
AQUA_DATA=/tmp/aqua uv run --extra server aqua-server
```

## License

MIT, see [LICENSE](LICENSE). Bundled libraries and fonts keep their own licenses; see
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
