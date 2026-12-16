# MCP hub

Most people end up configuring the same MCP servers in several clients: a
filesystem server in Claude Code, the same one in Codex, an issue tracker with its
own OAuth login in each. The hub keeps one list of upstream servers and one login
per server, and gives every client the same thin entry for each.

```
client ─┐
client ─┼─ ai-deck hub serve NAME (stdio) ─┬─ local command (stdio)
client ─┘                                   └─ remote endpoint (Streamable HTTP, optional OAuth)
```

Each client starts its own small proxy process. The proxy opens the upstream
when the client connects and forwards tools, resources, resource templates and
prompts. There is no background daemon and no listening port, except a loopback
callback during `hub login`. It needs the MCP extra (`pip install 'ai-deck[mcp]'`).

## Installation tasks

`ai-deck setup` returns an `agent_instructions` list. The installing agent
receives a task for each client whose file in the selected scope has
at least five enabled direct MCP entries. The count excludes `ai-deck`,
`ai-deck-chrome` and `hub-*`. These counts reflect configuration. Setup
itself never connects to upstreams. A dry run emits `plan_hub_migration`.
For `report_blocker`, report the error and leave connections untouched.

After a successful apply, carry out each [migration task](runbooks/agent-setup.md#carry-out-each-hub-task).
Keeping both entries can expose duplicate tools. The Hub
shares configuration and authentication. It still registers each upstream
separately, so moving them alone does not guarantee a smaller context.

## Configure

Use [the example](../examples/hub-servers.json) as a schema for `$AI_DECK_HOME/hub/servers.json`
(default `~/.local/share/ai-deck/hub/servers.json`), or pass `--config PATH`
before the hub action. Then `chmod 600` it.

| Key | Applies to | Meaning |
| --- | --- | --- |
| `command`, `args`, `env`, `cwd` | local | The process to start over stdio |
| `url` | remote | An `https://` MCP endpoint; `http://` only for loopback |
| `headers` | remote | Extra request headers, such as a static token |
| `oauth`, `scope` | remote | Sign in with the MCP authorization flow |
| `timeout` | both | Seconds for connecting and each call, 1–600 (default 60) |
| `description` | both | Shown by `hub list` and sent to clients as instructions |

Server names use lowercase letters, digits and hyphens. Unknown keys are errors.
Write `${NAME}` in any command, argument, environment value, header, `cwd` or
`url` to read an environment variable when the proxy starts, so the file does
not have to hold tokens. A missing variable stops that upstream with an error
that names the variable, never its value.

## Use

```sh
ai-deck hub list                    # names, kinds, which env/header keys are set; no values
ai-deck hub check                   # connect to every upstream and list its tools
ai-deck hub login issues            # one-time OAuth sign-in, shared by all clients
ai-deck hub setup --dry-run         # plan hub-NAME entries for every client found
ai-deck hub setup --backup          # write them
ai-deck hub setup codex --server issues
ai-deck hub logout issues           # delete the saved tokens
```

`hub setup` uses the same planner as `ai-deck setup`: it computes every change
first, writes nothing on a conflict or an unreadable file, keeps other settings
and adds one `hub-NAME` entry per server, so existing entries with the plain name
are never touched. Restart clients afterwards.

## Boundaries

- OAuth tokens and the dynamic client registration live in
  `$AI_DECK_HOME/hub/oauth/NAME.json`, **plaintext** with mode 0600 in a 0700
  folder. Every proxy re-reads the file, so a refresh made by one client is seen
  by the others. Two clients refreshing at the very same moment can still race;
  run `hub login` again if a server rejects the saved token.
- `hub login` opens a loopback callback on `127.0.0.1` (default port 33418,
  `--port` to change) and prints the sign-in address; `--no-browser` skips
  opening it. Background proxies never start a login; they report that one is needed.
- Errors are reduced to the exception type or a hub message. Response bodies,
  headers and tokens are not echoed.
- An upstream that cannot start does not break the client: the proxy lists no
  tools and answers calls with an error that says which upstream is unavailable.
- Every tool result an upstream returns reaches the client and its model
  provider. Only add servers you would connect to each client directly.
