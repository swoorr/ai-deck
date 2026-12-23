<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/cover-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/images/cover-light.png">
  <img src="docs/images/cover-light.png" alt="ai-deck — Switch agents. Keep context." width="100%">
</picture>

**Shared, local memory for Claude Code, Codex, Cursor and OpenCode.**

Which port does the preview use? Yesterday you checked the project settings
in Claude Code and verified that it runs on port `4100`. Today Codex can
find that answer along with your evidence. When the verification expires, ai-deck hides the
note from normal search and keeps its history.

[Türkçe](README.tr.md) · [Install](#ask-your-agent-to-install-it) · [Demo](#try-it-in-a-throwaway-store) · [Chat import](#learn-from-the-last-90-days) · [MIT](LICENSE)

## Ask your agent to install it

Paste this request into your coding agent.

```text
Clone https://github.com/swoorr/ai-deck and install it by following its AGENTS.md.
Preview the plan, apply it, verify the connections and report anything blocked.
Do not import my chat history.
```

Importing the last 90 days of chats requires separate permission. To allow it, replace the
last line with "Use a local model to import my last 90 days of chats from this app only."

## Connect your agents in one command

Requires Python 3.11+. The core command-line tool uses the standard library.
Install the [MCP](https://modelcontextprotocol.io/) extra to connect agents.

```sh
git clone https://github.com/swoorr/ai-deck.git && cd ai-deck
python3 -m venv .venv
. .venv/bin/activate
python -m pip install '.[mcp]'
ai-deck setup --learn --dry-run    # inspect the plan
ai-deck setup --learn --backup     # apply it and read agent_instructions
```

The installer registers ai-deck with detected clients, copies the
[portable skill](skills/ai-deck/SKILL.md) where supported, and unifies global
client instruction files (`CLAUDE.md`, `AGENTS.md`) into one shared `RULES.md`
via symlinks (merging and backing up existing rules first). To limit setup to
one client, put its name after `setup` in both commands, e.g. `setup codex`.
Restart the client to load the entry. [Client settings and permissions](docs/agents.md)

- Omit `--learn` for a read-only MCP connection.
- Replace it with `--allow-proposals --skip-secrets` for project-only proposals.
- Add `--project /path/to/project` to pin the connection to one workspace.
- Add `--no-rules` to keep separate client instruction files. Use `ai-deck rules status` or `ai-deck rules sync --backup` to verify or re-link later.

## Try it in a throwaway store

Run this from the checkout. It never touches your real memory.

```sh
(
  AI_DECK_HOME="$(mktemp -d)" || exit 1
  export AI_DECK_HOME
  python3 -m ai_deck propose examples/preview.json --project /work/orchard
  python3 -m ai_deck search "preview url" --project /work/orchard   # [] until reviewed
  python3 -m ai_deck verify orchard-preview --expect 1 --days 30 \
    --evidence "Demo only. The sample in examples/preview.json specifies port 4100."
  python3 -m ai_deck search "preview url" --project /work/orchard   # orchard-preview
)
```

The first search returns `[]`. The second finds `orchard-preview` with port
`4100`. This example uses a temporary store. In a shared store, agents can
find project records in that folder and its subfolders. Global records
apply across projects.

## Verification and expiry

| State | What agents see with `--learn` | How it gets there |
| --- | --- | --- |
| Candidate | Labelled as an unverified hint | New proposal, edit or harvested draft |
| Verified by an agent | Visible for 30 days | An agent used it in a later session and recorded what it observed |
| Verified by a person | Visible for 90 days by default | You ran `ai-deck verify` with evidence |
| Stale | Hidden | It proved wrong, was retired or its lifetime ran out |

One agent learns something, the next one sees it as a hint, checks it and confirms it.
An agent cannot confirm its own proposal in the same session or change a record you
verified. Without `--learn`, agents see verified records only.

A verification records what was observed. ai-deck does not run the procedure or
check a live system. Confirm the target and get permission each time. The terminal search
shows verified records. Add `--all` to review the rest, and use
`ai-deck stale ID --expect N --reason ...` to retire a note.

## Learn from the last 90 days

With permission, the installing agent adds `--harvest-client` to both setup commands for
the app you are using. It uses one of `claude`, `codex`, `cursor` or `opencode`. It reads dated user
messages from the past 90 days. Durable decisions, rules and preferences become
candidates for review.

- **Local route (default)** uses Qwen3.5 9B or Qwen3 8B if one is already installed in
  Ollama. It never downloads a model or switches providers.
- **Existing agent** — `--harvest-engine agent` asks the current AI app to process
  filtered batches with medium reasoning and Fast mode if supported. Your app may send
  those messages to its provider, so this needs your separate permission.

There is no background scan. Run `ai-deck harvest --client auto` to catch up
without processing the same messages again. For notes or transcripts, preview
drafts with `ai-deck harvest PATH --dry-run --skip-secrets`. See the
[import procedure](docs/runbooks/agent-setup.md#import-recent-chat-history) for its limits.

## Optional tools

- [Semantic search](docs/design.md#optional-semantic-index) can use a local Ollama embedding model. Word search still works without it.
- **MCP hub** — If a client has five or more enabled direct MCP servers, setup gives the agent a
  `migrate_to_hub` task. The [Hub](docs/hub.md) shares those connections between clients
  with one OAuth login per server. The agent checks each connection before switching
  and needs separate permission to disable direct entries. [Migration guide](docs/runbooks/agent-setup.md#carry-out-each-hub-task)
- **Browser** — Run `ai-deck chrome install`, load the extension once per profile with
  **Load unpacked**, then `ai-deck chrome setup`. Agents use an unfocused window of the
  profile you name, without the debugger banner. See the [browser bridge](docs/chrome.md).

## Privacy and license

Records are plaintext JSON in `~/.local/share/ai-deck`. Set `AI_DECK_HOME` to
keep separate stores. Avoid storing credentials. Learning mode and chat import
filter likely secrets. Use `--skip-secrets` for manual proposals. Filters can
miss sensitive data. The `read_memory` tool returns the entire record to
the agent, which may share it with its model provider.
Read [credentials and file security](docs/design.md#credentials-and-file-security)
before connecting clients with access to private data.

Licensed under [MIT](LICENSE).

## Documentation

- [Agent installation procedure](docs/runbooks/agent-setup.md) and [agent guide](docs/agents.md)
- [Storage and trust](docs/design.md) · [MCP hub](docs/hub.md) · [Browser bridge](docs/chrome.md)
- Run tests with `python3 -m unittest discover -s tests -v`
- [Türkçe README](README.tr.md)
