# Browser bridge

`ai-deck chrome` lets local agents read and operate your own Chromium-based
browser profiles (Chrome, Chromium, Brave, Edge) through a small extension. It
does **not** use the `chrome.debugger` API, so the browser never shows the
"is being debugged" banner, and your normal sign-ins stay available.

```
agent ─ ai-deck chrome serve (stdio MCP) ─ unix socket ─ native host ─ extension ─ profile
```

The browser starts one native host per profile that has the extension. Each host
listens on a private socket (mode 0600) in `$AI_DECK_HOME/chrome/run`. There is
no network port. Supported on macOS and Linux; Windows lacks the unix sockets it uses.

## Install

```sh
ai-deck chrome install                  # writes the launcher and native host manifest
ai-deck chrome --browser brave install  # another browser
ai-deck chrome setup --dry-run          # plan the MCP entry and skill for your clients
ai-deck chrome setup --backup
ai-deck chrome status                   # profiles connected right now
```

`install` writes two files and nothing else: a private launcher
`$AI_DECK_HOME/chrome/native-host` (mode 0700) and
`<browser data>/NativeMessagingHosts/dev.ai_deck.chrome.json`, which only allows
the ai-deck extension ID. It prints that ID and the extension folder. Then, once
in every profile you want agents to use:

1. Open `chrome://extensions` and turn on **Developer mode**.
2. Choose **Load unpacked** and select the printed `extension_dir`.

Browsers offer no supported silent install for an unpacked extension on an
unmanaged computer, so this step is manual. The extension ID is fixed by the
public key in its manifest; the private key was never kept. After updating
ai-deck, reload the extension on `chrome://extensions`.

`ai-deck chrome uninstall` removes the two files. Remove the extension from
each profile yourself.

## Tools

| Tool | Purpose |
| --- | --- |
| `status`, `profiles` | Connected profiles; all local profiles with name, email and whether the extension is installed |
| `tab_create`, `tab_close`, `tabs_list` | The agent's own tabs, in an unfocused window and a "ai-deck" tab group |
| `navigate`, `read_text`, `snapshot`, `screenshot` | Load and read pages; `snapshot` returns `ref` IDs and never password values |
| `click`, `type_text`, `press_key`, `scroll`, `evaluate` | Act on a page or an iframe (`frame` = part of its URL) |

Profiles are addressed by directory (`Profile 2`), email or a unique name. When
several profiles are connected and none is named, the tools refuse instead of
guessing: acting in the wrong account is worse than asking. Tab commands find
their own profile from the tab ID. On macOS and Linux a closed profile that
already has the extension is opened in the background without a window.

## Boundaries

- Clicks and key presses are synthesized inside the page (`isTrusted` is false).
  Sites that reject them, file pickers and clipboard access may not work.
- `evaluate` follows the page's content security policy and fails on strict pages.
- Page `alert`/`confirm`/`prompt` calls are declined during commands and reported
  as `dismissed_dialogs`.
- The server reads only each profile's display name and account email from the
  browser's `Local State`, and looks for the extension's own random install ID in
  its storage folder to tell profiles apart. Cookies, passwords and history files
  are never opened.
- An agent with these tools can act as you on every site you are signed in to.
  Connect only clients you trust, and keep confirmation for payments, messages,
  deletions and account changes. The packaged skill tells agents to ask first.
