# Connecting agents

Agents use ai-deck as verified runbook memory: before acting on a machine or
workspace they look up the procedure a human checked, read its evidence, guards
and expiry, and confirm the live target themselves. It is not a place to store
conversations.

Use a dedicated virtual environment with the MCP extra from the [installation guide](../README.md#connect-your-agents-in-one-command).
The server uses the official [Python SDK](https://github.com/modelcontextprotocol/python-sdk)
over standard input and output. The client starts a local process. There is no listening network port.

## One-command setup

When installing for a user, follow the [agent procedure](runbooks/agent-setup.md).
Process the applied report's `agent_instructions` yourself.

```sh
ai-deck setup --learn --dry-run         # plan for every client found
ai-deck setup --learn --backup          # apply it, copying each changed file first
ai-deck setup codex cursor --learn --backup  # only these clients
ai-deck setup --learn --backup --scope project --project /work/orchard
```

Each client gets a `ai-deck` server entry that starts the current executable with
`--home <memory> serve`. In user scope the entry is not tied to one folder: the
server asks the client for its open workspace (MCP roots) on every call and falls
back to the directory the client started it in, so one registration shows the
right project records everywhere. Pass `--project` to pin a user entry to one
workspace. In project scope the entry is pinned to the current directory (or
`--project`). Use `--executable` to point clients at another installation,
`--no-skill` to skip copying the skill and `--skip-secrets` to have the server
reject proposals that look like credentials.

| Client | User scope | Project scope | Skill (user / project) | Shared rules (user) |
| --- | --- | --- | --- | --- |
| `claude` (Claude Code) | `~/.claude.json` → `mcpServers` | `.mcp.json` | `~/.claude/skills` / `.claude/skills` | `~/.claude/CLAUDE.md` → `RULES.md` |
| `codex` (Codex CLI) | `~/.codex/config.toml` → `[mcp_servers.ai-deck]` | `.codex/config.toml` | `~/.codex/skills` / `.agents/skills` | `~/.codex/AGENTS.md` → `RULES.md` |
| `cursor` | `~/.cursor/mcp.json` → `mcpServers` | `.cursor/mcp.json` | Not installed | Not supported (SQLite user rules) |
| `opencode` | `~/.config/opencode/opencode.json` → `mcp` | `opencode.json` | `~/.config/opencode/skills` / `.opencode/skills` | `~/.config/opencode/AGENTS.md` → `RULES.md` |

`CLAUDE_CONFIG_DIR`, `CODEX_HOME` and `XDG_CONFIG_HOME` move the user-scope files
as the clients do. Without client names, setup configures the clients whose user
folders exist. Restart a client after setup so it reads the new entry.

Safety rules:

- The whole plan is computed first. If any file is unreadable, uses comments
  (`opencode.jsonc`, JSON with trailing commas) or holds a different `ai-deck`
  entry, nothing is written. `--force` replaces only ai-deck's own entry or skill.
- JSON files keep their keys and indentation. TOML files keep their text; the
  table is appended or swapped in place. Every result is parsed and compared with
  the original outside the `ai-deck` entry before an atomic replace.
- A symlinked settings file is updated at its target. File permissions are kept,
  and new user settings files are private (0600).

## Manual configuration

Use the equivalent of the following server entry in clients that accept an
`mcpServers` object. Replace the example paths with absolute paths.
Each client can start a separate process with the same home.

```json
{
  "mcpServers": {
    "ai-deck": {
      "command": "/opt/ai-deck/.venv/bin/ai-deck",
      "args": ["--home", "/data/memory", "serve"]
    }
  }
}
```

For clients with TOML server entries, the equivalent configuration is:

```toml
[mcp_servers.ai-deck]
command = "/opt/ai-deck/.venv/bin/ai-deck"
args = ["--home", "/data/memory", "serve"]
```

The server finds the active workspace in this order:

1. The client's roots (`roots/list`), when the client supports them. Several roots
   are allowed; a record is visible if its scope contains any of them.
2. `--project /work/orchard`, if given.
3. The directory the client started the server in. Some hosts start servers from
   an unrelated directory, so add `--project` for clients without roots support.

Add `--ignore-roots` to always use `--project`. The project must exist when the
server starts.

| Tool | Behavior |
| --- | --- |
| `search_memory(query, limit)` | Up to five summaries by default, each with its `status`. Verified records add `verified_by` (`person` or `agent`). With `--learn`, candidates appear with a `note` that calls them unverified hints. An empty query gives workspace context. |
| `read_memory(record_id)` | Full current procedure, review triggers, evidence and guards within scope, with the same labels. |
| `propose_memory(...)` | `--allow-proposals` or `--learn`. Creates a candidate in the first workspace. |
| `propose_global_memory(...)` | `--learn` only. Creates a candidate that every project in this store sees as an unverified hint. |
| `review_memory(record_id, revision, outcome, observation)` | `--learn` only. `confirmed` verifies a record for 30 days with the observation as evidence. `wrong` retires it. |

## Shared rules file (`RULES.md`)

In user scope, `ai-deck setup` automatically unifies the global instruction
files of supported clients (`claude`, `codex`, `opencode`) into one private
`<memory>/RULES.md` file (mode `0600`) and replaces each client's file with a
symlink to it. Any existing rules are merged losslessly first, and `--backup`
saves every replaced file before linking. Use `--no-rules` to leave client
instruction files separate. Project scope never modifies global rules.

Check link status or re-link a newly installed client at any time:

```sh
ai-deck rules status
ai-deck rules sync --dry-run
ai-deck rules sync --backup
```

## Learning during a task

The server sends instructions when an MCP client connects, including clients
without skill support. The [portable skill](../skills/ai-deck/SKILL.md) reinforces
them. There is no hook that sees every conversation or guarantees the agent
runs a final step.

The agent should look up relevant knowledge first, then consider what it would
need to rediscover after a lasting correction or decision and at the end of a task.
Keep project operations in an authorized project runbook or a workspace candidate.
Reserve global candidates for decisions that apply across projects. After a
successful proposal the agent should report the ID, scope and reason, and say
that the record is not verified yet, in one line. In read-only mode, keep the existing permissions and
never claim that a lesson was saved.

For an existing installation, preserve its permissions, flags, scope and
memory home. When authorized to replace a learning-enabled Codex entry,
preview the replacement before applying it.

```sh
ai-deck setup codex --learn --force --dry-run
ai-deck setup codex --learn --force --backup
```

Review the plan before applying it. `--force` replaces the ai-deck entry and
any differing copy of its skill, including local edits. Restart the client.
For manual registration, append `--learn` to the server's `serve` arguments.
Both proposal tools and `review_memory` in this mode reject likely credentials.

### How a lesson becomes trusted

1. An agent proposes what it learned. The record is a candidate.
2. Later sessions find it, labelled as an unverified hint, and check it against
   the live target before relying on it.
3. If it held, that agent calls `review_memory` with `confirmed` and what it ran and
   observed. If it failed, `wrong` retires the record so nobody follows it again.
4. After 30 days the confirmation expires and the record leaves search.

The server enforces three limits. A session cannot confirm its own proposal.
Agents cannot confirm, retire or edit a record a person verified. Candidates that
contain likely credentials, for example from `harvest PATH`, never appear as hints.
It cannot tell whether an agent really ran the check it reports, so
`verified_by: agent` means less than `person`. Use the CLI to review global records
that matter, or omit `--learn` to show agents verified records only.

## Harvest existing notes

**From files you already have.** `ai-deck harvest PATH...` reads the notes,
runbooks or transcripts you name, once, and drafts candidates:

- Markdown or text: step lists under a heading become procedures; list items with
  "never", "do not", "approval" or Turkish equivalents become guards. Standalone
  sentences with rule words ("always", "from now on", "her zaman", "asla",
  "bundan sonra", "-malı/-meli") become rules. Code blocks are ignored.
- JSONL transcripts: Claude Code (`~/.claude/projects/*/*.jsonl`), Codex
  (`~/.codex/sessions/**/*.jsonl`) and generic `role`/`content` lines. Only your own
  messages are read unless you add `--include-assistant`. Tool output, subagent
  prompts, injected instruction files and `<tag>…</tag>` blocks are skipped.
- A rule restated in several places is ranked first and reports how often it was seen.
- Drafts containing likely credentials are kept and marked `contains_secret`;
  add `--skip-secrets` to drop them. Drafts that look like an email address or a
  phone number are always dropped and only counted.
- Notes merge only when title, summary, steps, guards and review trigger match.
  A note that repeats a procedure with a different condition becomes its own draft.
- `--dry-run` prints the drafts. Without it they are saved as candidates in the
  chosen scope (`--project`, default the current directory, or `--global`). Existing
  IDs are reported as `exists` and never revised. `--limit` caps the number of drafts.

For automatic collection from a single app during setup, follow the
[90-day import procedure](runbooks/agent-setup.md#import-recent-chat-history).
Ordinary memory lookups never start a chat scan. There is no scheduled job
or background service.

## Reviewing records yourself

Your verification replaces an agent's and agents can no longer change the record.
From a terminal in the same workspace and memory home:

1. Find candidates with `ai-deck search --all` and inspect one with `ai-deck show <id>`.
2. Edit the draft if needed (`ai-deck propose edited.json --expect 1`), then check
   the steps, safety boundaries and current conditions independently.
3. Use `ai-deck verify <id> --expect <revision> --evidence "<observation>" --days 30`
   only if the evidence supports it. Otherwise leave it pending or mark it stale.

## Shared MCP connections and the browser bridge

- [MCP hub](hub.md): define upstream MCP servers (local commands or remote
  endpoints with OAuth) once and register them with every client using
  `ai-deck hub setup`. One login per server serves all clients.
- [Browser bridge](chrome.md): `ai-deck chrome install` and `ai-deck chrome setup`
  let agents read and operate your own browser profiles without the debugger API.

## Boundaries

No MCP tool can overwrite or execute a record, or change one a person verified. A client
that also has unrestricted shell access can reach the CLI separately. To isolate
untrusted clients, use different accounts and stores. An agent provider may
receive its tool results even when the server runs locally.
