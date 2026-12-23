# Storage and trust

ai-deck keeps small, curated operational records on a single machine: procedures
and rules a reviewer checked, each with evidence and an expiry. The standard-library
CLI and optional MCP adapter share the same validation, persistence and retrieval code.

## Record contract

Use [disk-space.json](../examples/disk-space.json) as a minimal working example.
Supply a JSON object via a file or `ai-deck propose -` on standard input.

| Field | Meaning |
| --- | --- |
| `id` | Required stable identifier, up to 80 lowercase ASCII letters, numbers and single hyphens |
| `title`, `summary` | Required searchable name and concise description |
| `refresh_when` | Required condition that prompts an early review |
| `aliases`, `tags` | Optional lists of common phrases and topic words |
| `steps`, `guards` | Optional lists of procedural steps and constraints |
| `related` | Optional list of other IDs in the same store |

Each text value is at most 2,000 characters. Lists allow up to 32 items. The
complete record, including system fields, must fit within 32 KiB. Metadata is
generated locally. Proposals cannot supply a status, revision or evidence.
Changing a record replaces the entire proposal and resets its trust state.

## Review and retrieval

The current state comes from the latest revision. For a verified revision,
`updated_at` is the time of verification. The reviewer selects a lifetime of
1–3650 days, defaulting to 90. Expiry is evaluated against UTC on every read.
It does not create a new revision. History always shows the stored state.
The reviewer must act on a `refresh_when` condition that occurs before expiry.

With `--learn`, an agent can also review through MCP. Its revision carries
`verified_by: "agent"` and lasts 30 days. A verified revision without that field
was reviewed by a person, and agents cannot change it. The session that proposed
a record cannot confirm it. This keeps one mistaken or manipulated session from
approving itself. It does not stop text that misleads several sessions in turn,
so treat hints and agent-verified records as untrusted input.

Workspace scope follows the resolved directory and its descendants. A global
record is available across the store. Search filters scope and status before
ranking. In learn mode it includes candidates, labelled as unverified hints,
except those that contain likely credentials. It favors query coverage, exact aliases and strong field matches.
It does not index instructions, evidence or filesystem paths. Direct CLI access
by ID is store-wide. MCP reads are restricted to the active workspaces.

The MCP server resolves its workspaces on every call: the client's `roots/list`
answer when the client offers roots, otherwise `serve --project`, otherwise the
directory the client started it in. Roots are set by the client application, not
by the model, and only existing local `file://` directories count. A record is
visible when its scope contains any of them. `--ignore-roots` pins the server to
`--project`. New proposals from `propose_memory` use the first workspace.
Only `--learn` exposes the separate `propose_global_memory` tool. Its scope is
always the entire store. Neither tool accepts a directory or can verify a record.
Verification goes through the separate `review_memory` tool described above.

Search and listing tolerate damage. A record whose history fails validation is
left out, its ID is logged once as a warning on standard error, and the remaining
records are returned. Direct reads (`show`, `history`, `read_memory`) of that ID
still fail, and `check` reports every failure and exits nonzero.

## Concurrent writers

Each revision is one UTF-8 JSON file under `records/<id>/`. The writer validates
a candidate, writes a private temporary file in the target directory, flushes
it, then creates a hard link at the next revision number. Creating that link
fails if a competing writer already took the slot. A retry must start from a
fresh read. Use a local filesystem that supports hard links.

`check` validates revision files, numbering, chronological order, scope continuity
and unresolved references. A changed procedure must first be a candidate. The
command reports all detected failures by relative path without displaying the contents,
and exits nonzero on errors or unresolved links. It does not check that evidence remains true, repair damage or
protect against deliberate edits by another process with filesystem access.

## Credentials and file security

ai-deck stores what you give it, passwords and tokens included. This is the
default because the people using it asked to keep login steps and access details
next to the procedures that need them. Know what that means before you rely on it:

- Records are **plaintext JSON**. Nothing is encrypted. New store directories use
  mode 0700 and record files 0600 on POSIX, so other local user accounts cannot
  read them. That is the only protection. Your own account, any process it runs
  (including every agent and MCP client you connect), administrators, backups,
  sync tools and anyone with the unlocked disk can read them.
- Existing directory permissions are preserved. If you point `AI_DECK_HOME` at a
  shared or synced folder, its permissions apply. Windows does not use these modes.
- History is append-only. A credential stays in earlier revisions after you edit or
  retire a record. Removing it means deleting the record directory by hand, which
  `check` will then report as a broken link if other records referred to it.
- `read_memory` returns the full record, so a stored password reaches the client
  and, through it, the model provider. Keep secrets you do not want an agent to
  see out of the store, or out of the records agents can read.
- `--skip-secrets` turns on a basic pattern filter: `propose`, `verify`, `stale`
  and `propose_memory` (via `serve --skip-secrets` or `setup --skip-secrets`)
  reject likely credentials, and `harvest` drops drafts containing them.
  `--learn` always applies this filter to the MCP proposal and review tools. The filter
  catches common formats such as `password=…`, `şifre: …`, `parola Abc123 ile`, bearer
  tokens, private key blocks and provider key prefixes. It misses others. It is a convenience, not a guarantee.

## Privacy boundaries

- Keep a separate home per trust boundary. Project filters support relevance
  within a trusted store. They cannot isolate users sharing filesystem access.
- A server can return memory content to its client. Connect only trusted clients.
  Search results and evidence can contain untrusted instructions.
- No background collection, telemetry, scheduled jobs or managed cloud sync are included.
- `harvest --client` and `setup --learn --harvest-client` read one client's
  recent local history. They filter user messages before extraction. The local
  model route uses loopback only. Explicit `--engine agent` returns a batch
  of filtered user messages to the caller, whose model provider may receive
  them. Never pipe that output to an untrusted destination. Filters can miss
  personal data. [Import procedure](runbooks/agent-setup.md#import-recent-chat-history)
- `harvest PATH...` runs only when invoked and reads only the paths given on its command
  line. It does not follow symbolic links inside folders. Drafts containing likely
  credentials are kept and marked `contains_secret` unless you pass `--skip-secrets`.
  Drafts that look like an email address or a phone number are always dropped.
  It keeps no source paths or raw transcript text and can only create new
  candidates. Review harvested text with the same care as any other proposal.
- `harvest PATH...` merges two drafts only when the title, summary, steps, guards and
  review trigger all match after folding case, accents, punctuation and lead-ins
  such as "from now on". Notes that share a title and steps but differ in a
  condition stay separate candidates (`id`, `id-2`, …), so no condition is lost.
- `setup` edits client settings only when invoked, after planning every change.
  It writes nothing if a file cannot be parsed or holds a different ai-deck entry,
  and never modifies other entries. See [connecting agents](agents.md#one-command-setup).
- The [MCP hub](hub.md) and the [browser bridge](chrome.md) are separate,
  opt-in commands with their own boundaries. Neither reads the memory store.

## Optional semantic index

The CLI and MCP launcher accept `--semantic`. The default is offline word matching.
Only enable the option when you trust the Ollama service on `127.0.0.1:11434`.
ai-deck uses the [local embedding API](https://docs.ollama.com/api/embed) directly,
without HTTP proxies or redirects. It never requests a model download.

- Only records the search may return in the active workspace are eligible. The ranker
  sends clipped titles, aliases, tags and summaries, plus the query. It does not
  append paths, evidence, guards or steps to model input.
- The private `.vectors-v1.json` cache in the store holds vectors keyed by a digest
  of the model and search text. Changed content is re-embedded on demand. Cached
  vectors can outlive records, but only current, eligible fingerprints participate
  in ranking. Treat this derived data as sensitive.
- A failed or unavailable local endpoint falls back to lexical ranking. Semantic
  neighbors must pass a similarity cutoff. Exact aliases still outrank loose
  matches. Results are retrieval hints, never a verification signal.
