"""Register the MCP server and portable skill with local agent clients.

Every change is planned before anything is written. If any target has an
unreadable file or a different existing ai-deck entry, nothing is written
unless the caller forces replacement of ai-deck's own entry. Other settings
in a client file are never modified, and each write is checked by parsing the
result and comparing everything outside the ai-deck entry.
"""

import copy
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import tomllib
from dataclasses import dataclass, replace
from datetime import datetime
from importlib import resources
from pathlib import Path

from . import rules as rules_mod

NAME = "ai-deck"
PACKAGE = "ai_deck"
CLIENTS = ("claude", "codex", "cursor", "opencode")
SCOPES = ("user", "project")
WRITES = {"create", "update", "replace"}
BLOCKING = {"conflict", "error"}
OPENCODE_SCHEMA = "https://opencode.ai/config.json"
HUB_THRESHOLD = 5
OWN_ENTRIES = {NAME, "ai-deck-chrome"}


@dataclass(frozen=True)
class Target:
    client: str
    config: Path
    keys: tuple[str, str]
    skills: Path | None


@dataclass
class Change:
    client: str
    kind: str
    path: Path
    action: str
    detail: str = ""
    content: bytes | None = None
    backup: Path | None = None
    entry: str = NAME
    direct_count: int = 0

    def report(self) -> dict:
        item = {"client": self.client, "kind": self.kind, "path": str(self.path), "action": self.action}
        if self.entry != NAME:
            item["entry"] = self.entry
        if self.detail:
            item["detail"] = self.detail
        if self.backup:
            item["backup"] = str(self.backup)
        return item


def targets(scope: str, home: Path, project: Path, env: dict) -> dict[str, Target]:
    """Client file locations. `home` is the user's home directory."""
    if scope == "project":
        return {
            "claude": Target("claude", project / ".mcp.json", ("mcpServers", NAME),
                             project / ".claude" / "skills"),
            "codex": Target("codex", project / ".codex" / "config.toml", ("mcp_servers", NAME),
                            project / ".agents" / "skills"),
            "cursor": Target("cursor", project / ".cursor" / "mcp.json", ("mcpServers", NAME), None),
            "opencode": Target("opencode", project / "opencode.json", ("mcp", NAME),
                               project / ".opencode" / "skills"),
        }
    claude = Path(env["CLAUDE_CONFIG_DIR"]) if env.get("CLAUDE_CONFIG_DIR") else None
    codex = Path(env.get("CODEX_HOME") or home / ".codex")
    opencode = Path(env.get("XDG_CONFIG_HOME") or home / ".config") / "opencode"
    return {
        "claude": Target("claude", (claude or home) / ".claude.json", ("mcpServers", NAME),
                         (claude or home / ".claude") / "skills"),
        "codex": Target("codex", codex / "config.toml", ("mcp_servers", NAME), codex / "skills"),
        "cursor": Target("cursor", home / ".cursor" / "mcp.json", ("mcpServers", NAME), None),
        "opencode": Target("opencode", opencode / "opencode.json", ("mcp", NAME), opencode / "skills"),
    }


def detect(home: Path, env: dict) -> list[str]:
    """Clients with an existing user configuration directory."""
    found = {
        "claude": [home / ".claude", home / ".claude.json"]
        + ([Path(env["CLAUDE_CONFIG_DIR"])] if env.get("CLAUDE_CONFIG_DIR") else []),
        "codex": [Path(env.get("CODEX_HOME") or home / ".codex")],
        "cursor": [home / ".cursor"],
        "opencode": [Path(env.get("XDG_CONFIG_HOME") or home / ".config") / "opencode"],
    }
    return [name for name in CLIENTS if any(path.exists() for path in found[name])]


def default_executable() -> list[str]:
    script = Path(sys.executable).parent / ("ai-deck.exe" if os.name == "nt" else NAME)
    if script.is_file():
        return [str(script)]
    return [sys.executable, "-m", PACKAGE]


def server_command(executable: list[str], memory: Path, project: Path | None, *,
                   semantic: bool = False, proposals: bool = False,
                   skip_secrets: bool = False, learn: bool = False) -> list[str]:
    """Without a project, the server follows the client's roots, then its working directory."""
    command = [*executable, "--home", str(memory), "serve"]
    if project is not None:
        command += ["--project", str(project)]
    if semantic:
        command.append("--semantic")
    if proposals:
        command.append("--allow-proposals")
    if skip_secrets:
        command.append("--skip-secrets")
    if learn:
        command.append("--learn")
    return command


def entry(client: str, command: list[str]) -> dict:
    executable, *args = command
    match client:
        case "claude":
            return {"type": "stdio", "command": executable, "args": args, "env": {}}
        case "opencode":
            return {"type": "local", "command": list(command), "enabled": True}
        case _:
            return {"command": executable, "args": args}


def skill_source(name: str = NAME) -> bytes:
    """The packaged skill text. `ai-deck` is the memory skill; others live in subfolders."""
    assets = resources.files(PACKAGE).joinpath("assets")
    return (assets.joinpath("SKILL.md") if name == NAME else assets.joinpath(name, "SKILL.md")).read_bytes()


def _read(path: Path) -> str | None:
    if not path.exists():
        return None
    if not path.is_file():
        raise ValueError("Expected a regular file")
    return path.read_text(encoding="utf-8")


def _without(data: dict, keys: tuple[str, str]) -> dict:
    rest = copy.deepcopy(data)
    parent = rest.get(keys[0])
    if isinstance(parent, dict):
        parent.pop(keys[1], None)
        if not parent:
            rest.pop(keys[0])
    return rest


def _indent(text: str) -> str | int:
    match = re.search(r"\n([ \t]+)\S", text)
    if not match:
        return 2
    return "\t" if match.group(1).startswith("\t") else len(match.group(1))


def _current(data: object, keys: tuple[str, str]) -> object:
    if not isinstance(data, dict):
        raise ValueError("The top level must be an object")
    parent = data.get(keys[0], {})
    if not isinstance(parent, dict):
        raise ValueError(f"'{keys[0]}' must be an object")
    return parent.get(keys[1])


def _render_json(text: str | None, keys: tuple[str, str], value: dict, client: str) -> tuple[object, str, dict]:
    data = json.loads(text) if text and text.strip() else {}
    current = _current(data, keys)
    if text is None and client == "opencode":
        data = {"$schema": OPENCODE_SCHEMA}
    updated = copy.deepcopy(data)
    updated.setdefault(keys[0], {})[keys[1]] = value
    rendered = json.dumps(updated, indent=_indent(text or ""), ensure_ascii=False) + "\n"
    parsed = json.loads(rendered)
    if _without(parsed, keys) != _without(data, keys) or _current(parsed, keys) != value:
        raise ValueError("Could not merge without changing other settings")
    return current, rendered, data.get(keys[0], {})


def _toml_string(value: str) -> str:
    return json.dumps(value)


def _toml_block(keys: tuple[str, str], value: dict) -> str:
    args = ", ".join(_toml_string(arg) for arg in value["args"])
    return (f"[{keys[0]}.{keys[1]}]\n"
            f"command = {_toml_string(value['command'])}\n"
            f"args = [{args}]\n")


def _replace_toml_table(text: str, keys: tuple[str, str], block: str) -> str:
    """Swap the `[mcp_servers.ai-deck]` table, including its subtables, in place."""
    name = rf"\s*{re.escape(keys[0])}\s*\.\s*\"?{re.escape(keys[1])}\"?\s*"
    header = re.compile(rf"^\s*\[{name}\]\s*(?:#.*)?$")
    child = re.compile(rf"^\s*\[{name}\.")
    lines = text.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if header.match(line)), None)
    if start is None:
        raise ValueError("The existing entry is not a plain table. Edit it by hand.")
    end = start + 1
    while end < len(lines):
        line = lines[end]
        if re.match(r"^\s*\[", line) and not child.match(line):
            break
        end += 1
    # Keep blank lines and comments that introduce the next table.
    while end - 1 > start and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")):
        end -= 1
    return "".join(lines[:start]) + block + "".join(lines[end:])


def _render_toml(text: str | None, keys: tuple[str, str], value: dict) -> tuple[object, str, dict]:
    data = tomllib.loads(text or "")
    current = _current(data, keys)
    block = _toml_block(keys, value)
    if current is None:
        prefix = text or ""
        if prefix and not prefix.endswith("\n"):
            prefix += "\n"
        rendered = prefix + ("\n" if prefix.strip() else "") + block
    else:
        rendered = _replace_toml_table(text or "", keys, block)
    try:
        parsed = tomllib.loads(rendered)
    except tomllib.TOMLDecodeError:
        raise ValueError("Could not add a table to this file. Edit it by hand.") from None
    if _without(parsed, keys) != _without(data, keys) or _current(parsed, keys) != value:
        raise ValueError("Could not merge without changing other settings")
    return current, rendered, data.get(keys[0], {})


def plan_config(target: Target, value: dict, force: bool, pending: str | None = None) -> Change:
    """Plan one entry. `pending` is this file's content as already changed by an earlier entry."""
    path = target.config
    change = Change(target.client, "mcp", path, "error", entry=target.keys[1])
    try:
        if target.client == "opencode" and not path.exists() and path.with_suffix(".jsonc").exists():
            raise ValueError("opencode.jsonc may contain comments. Add the entry by hand.")
        text = pending if pending is not None else _read(path)
        if target.client == "codex":
            current, rendered, existing = _render_toml(text, target.keys, value)
        else:
            current, rendered, existing = _render_json(text, target.keys, value, target.client)
        if change.entry == NAME:
            change.direct_count = _direct_servers(existing)
    except (OSError, UnicodeError, ValueError, tomllib.TOMLDecodeError) as error:
        detail = "Invalid TOML" if isinstance(error, tomllib.TOMLDecodeError) else str(error)
        if isinstance(error, json.JSONDecodeError):
            detail = "Invalid JSON. Comments and trailing commas are not supported."
        change.detail = detail
        return change
    if current == value:
        change.action = "unchanged"
    elif current is not None and not force:
        change.action = "conflict"
        change.detail = f"A different {target.keys[1]} entry exists. Use --force to replace it."
    else:
        change.action = "create" if text is None else ("replace" if current is not None else "update")
        change.content = rendered.encode()
    return change


def plan_skill(target: Target, force: bool, name: str = NAME) -> Change | None:
    if target.skills is None:
        return None
    path = target.skills / name / "SKILL.md"
    source = skill_source(name)
    change = Change(target.client, "skill", path, "error", entry=name)
    try:
        existing = path.read_bytes() if path.exists() else None
    except OSError:
        change.detail = "Unreadable skill file"
        return change
    if existing == source:
        change.action = "unchanged"
    elif existing is not None and path.is_symlink():
        change.detail = "The installed skill is a link. Update its source instead."
    elif existing is not None and not force:
        change.action = "conflict"
        change.detail = "A different skill file exists. Use --force to replace it."
    else:
        change.action = "create" if existing is None else "replace"
        change.content = source
    return change


def _write(change: Change, stamp: str, backup: bool, private: bool) -> None:
    path = change.path.resolve() if change.path.is_symlink() else change.path
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = 0o600 if private else 0o644
    if path.exists():
        mode = path.stat().st_mode & 0o777
        if backup:
            change.backup = path.with_name(f"{path.name}.ai-deck-{stamp}.bak")
            shutil.copy2(path, change.backup)
    handle = tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False)
    try:
        with handle:
            handle.write(change.content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(handle.name, mode)
        os.replace(handle.name, path)
    except BaseException:
        Path(handle.name).unlink(missing_ok=True)
        raise


def _check_request(clients: list[str], scope: str, project: Path) -> Path:
    if scope not in SCOPES:
        raise ValueError("Scope must be user or project")
    unknown = sorted(set(clients) - set(CLIENTS))
    if unknown:
        raise ValueError(f"Unknown client: {', '.join(unknown)}")
    if not clients:
        raise ValueError("No supported client found. Name one of: " + ", ".join(CLIENTS))
    project = project.expanduser().resolve()
    if not project.is_dir():
        raise ValueError("Project must be an existing directory")
    return project


def setup(clients: list[str], *, scope: str, memory: Path, project: Path, user_home: Path,
          env: dict, executable: list[str], semantic: bool = False, proposals: bool = False,
          skill: bool = True, rules: bool = True, dry_run: bool = False, force: bool = False,
          backup: bool = False, pin_project: bool | None = None,
          skip_secrets: bool = False, learn: bool = False) -> dict:
    """Register ai-deck. A user-scope entry follows each client's workspace unless pinned.

    In user scope, supported client instruction files are also unified into `<memory>/RULES.md`
    via symlinks unless `rules=False`.
    """
    project = _check_request(clients, scope, project)
    if pin_project is None:
        pin_project = scope == "project"
    command = server_command(executable, memory, project if pin_project else None,
                             semantic=semantic, proposals=proposals, skip_secrets=skip_secrets,
                             learn=learn)
    rules_plan = (rules_mod.plan(clients, memory=memory, user_home=user_home, env=env)
                  if scope == "user" and rules else None)
    result = register(clients, {NAME: command}, scope=scope, project=project, user_home=user_home,
                      env=env, skill=skill, dry_run=dry_run, force=force, backup=backup,
                      rules_plan=rules_plan)
    if result["ok"]:
        result["learning"] = learning_status(learn, proposals, env)
    return result


def learning_status(learn: bool, proposals: bool, env: dict) -> dict:
    """Describe the permissions of the proposed server command, including in dry runs."""
    turkish = _turkish(env)
    if learn:
        message = ("Ajanlar proje ve ortak hafıza için aday kaydedebilir. Adaylar, sonraki bir "
                   "oturumda doğrulanana kadar doğrulanmamış ipucu olarak görünür."
                   if turkish else
                   "Agents can submit project and machine-wide candidates. They appear as unverified "
                   "hints until a later session or a person confirms them.")
        return {"enabled": True, "mode": "project_and_global_candidates", "message": message}
    if proposals:
        message = ("Ajanlar yalnızca proje için aday kaydedebilir."
                   if turkish else "Agents can submit project candidates only.")
        return {"enabled": True, "mode": "project_candidates", "message": message}
    message = ("Öğrenme kapalı. Ajanlar hafızayı yalnızca okuyabilir."
               if turkish else "Learning is off. Agents can only read memory.")
    return {"enabled": False, "mode": "read_only", "message": message}


def _direct_servers(servers: dict) -> int:
    """Count direct registrations in the same snapshot used for the setup plan."""
    count = 0
    for name, item in servers.items():
        if name in OWN_ENTRIES or name.startswith("hub-") or not isinstance(item, dict):
            continue
        if item.get("disabled") is True or item.get("enabled") is False:
            continue
        command, url = item.get("command"), item.get("url")
        if isinstance(command, list) and command:
            command = command[0]
        if any(isinstance(value, str) and value.strip() for value in (command, url)):
            count += 1
    return count


def _turkish(env: dict) -> bool:
    for key in ("LC_ALL", "LC_MESSAGES", "LANG"):
        if env.get(key):
            return env[key].lower().startswith("tr")
    return False


def hub_agent_instructions(changes: list[Change], env: dict, *, scope: str, dry_run: bool,
                           ok: bool) -> list[dict]:
    """Direct the installing agent to move many direct MCP servers to the ai-deck Hub.

    Reports only counts, never server names, commands or secrets.
    """
    turkish = _turkish(env)
    scope_tr = "proje" if scope == "project" else "kullanıcı"
    found = []
    for change in changes:
        client, count = change.client, change.direct_count
        if count < HUB_THRESHOLD:
            continue
        if not ok:
            action = "report_blocker"
            message = (f"Kurulum engellendi. {client} içindeki {count} doğrudan MCP sunucusunu taşıma, "
                       "hiçbir dosyaya yazma ve bağlantı kurma. Raporlanan çakışma ya da hatayı "
                       "sonuç olarak bildir."
                       if turkish else
                       f"Setup is blocked. Do not move the {count} direct MCP servers in {client}, "
                       "write any file or connect anything. Report the listed conflict or error as "
                       "the result.")
        elif dry_run:
            action = "plan_hub_migration"
            message = (f"Bu yalnızca bir plan. {client} içinde {count} doğrudan MCP sunucusu var. "
                       f"Bunları {scope_tr} kapsamında aynı ai-deck veri klasörüyle ai-deck Hub'a taşıma "
                       "planını çıkar ve bildir. Hiçbir dosyaya yazma, bağlanma ve taşıma yapma."
                       if turkish else
                       f"This is a plan only. {client} has {count} direct MCP servers. Work out and "
                       f"report the plan to move them to the ai-deck Hub in {scope} scope with the "
                       "same ai-deck home. Do not write files, connect or move anything.")
        else:
            action = "migrate_to_hub"
            setup = f"ai-deck hub setup {client} --server NAME"
            cwd = ""
            if scope == "project":
                setup += " --scope project"
                cwd = ("Komutları hedef proje klasöründe çalıştır. " if turkish else
                       "Run commands from the target project directory. ")
            message = (f"{client} içinde {count} doğrudan MCP sunucusu var. Taşımaya yetkili olduğun "
                       f"uygun bağlantıları {scope_tr} kapsamında ve aynı ai-deck veri klasörüyle ai-deck Hub'a taşı. "
                       f"{cwd}Önce ayarları yedekle. Mevcut kayıtları koruyarak hub/servers.json dosyasını güncelle. "
                       "Güvendiğin her sunucu için ai-deck hub check NAME komutunu çalıştır. "
                       f"Başarılıysa {setup} --dry-run ile planı denetle. "
                       f"Çakışma yoksa {setup} --backup ile uygula. "
                       "Yeni bağlantıyı doğrulamadan eski girdiye dokunma. Eski girdiyi yalnızca ayrıca "
                       "yetki verildiyse kapat. Başarısız ya da uyumsuz sunucuları yerinde bırak. "
                       "Sırları ve sunucu ayrıntılarını yazdırma. Sonucu sunucu sayılarıyla bildir."
                       if turkish else
                       f"{client} has {count} direct MCP servers. Move eligible, authorized connections to "
                       f"ai-deck Hub in {scope} scope with the same ai-deck home. {cwd}Back up the affected "
                       "files first. Merge into hub/servers.json preserving existing entries. "
                       "Run ai-deck hub check NAME for each trusted server. "
                       f"On success run {setup} --dry-run. If the plan succeeds, apply it with "
                       f"{setup} --backup. Do not touch the old entry until the new connection "
                       "is verified. Disable the old entry only if separately authorized. Leave "
                       "failed or incompatible servers in place. Do not print secrets or server "
                       "details. Report the result with server counts.")
        found.append({"action": action, "client": client, "count": count,
                      "message": message})
    return found


def register(clients: list[str], servers: dict[str, list[str]], *, scope: str, project: Path,
             user_home: Path, env: dict, skill: bool | str = True, dry_run: bool = False,
             force: bool = False, backup: bool = False,
             rules_plan: rules_mod.RulesPlan | None = None) -> dict:
    """Plan and apply MCP entries named in `servers` (entry name -> command) for each client.

    `skill` is True for the memory skill, a skill name for another packaged skill, or False.
    """
    project = _check_request(clients, scope, project)
    for name in servers:
        if not re.fullmatch(r"[a-z0-9]+(?:[-_][a-z0-9]+)*", name) or len(name) > 64:
            raise ValueError(f"Invalid server entry name: {name}")
    available = targets(scope, user_home, project, env)
    changes = []
    for client in dict.fromkeys(clients):
        target = available[client]
        pending, last = None, None
        for name, command in servers.items():
            named = replace(target, keys=(target.keys[0], name))
            change = plan_config(named, entry(client, command), force, pending)
            if change.content is not None:
                # Entries in one file build on each other; only the final text is written.
                if last is not None:
                    last.content = None
                pending, last = change.content.decode(), change
            changes.append(change)
        name = NAME if skill is True else skill
        if name and (planned := plan_skill(target, force, name)):
            changes.append(planned)
    rules_blocked = rules_plan is not None and rules_plan.blocked
    blocked = any(change.action in BLOCKING for change in changes) or rules_blocked
    applied = not dry_run and not blocked
    if applied:
        stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        for change in changes:
            if change.action in WRITES and change.content is not None:
                _write(change, stamp, backup, private=scope == "user" and change.kind == "mcp")
        if rules_plan is not None:
            rules_mod.apply(rules_plan, stamp=stamp, backup=backup)
    warnings = []
    if not importlib.util.find_spec("mcp"):
        warnings.append("The MCP extra is missing here. Install it with pip install 'ai-deck[mcp]'.")
    if blocked:
        warnings.append("Nothing was written. Resolve the conflicts or errors listed above.")
    reported_changes = [change.report() for change in changes]
    if rules_plan is not None and rules_plan.changes:
        reported_changes.extend(change.report() for change in rules_plan.changes)
    result = {
        "scope": scope, "dry_run": dry_run, "applied": applied, "ok": not blocked,
        "changes": reported_changes, "warnings": warnings,
    }
    if rules_plan is not None and rules_plan.clients:
        result["rules"] = rules_plan.summary()
    if list(servers) == [NAME]:
        result["server"] = servers[NAME]
        instructions = hub_agent_instructions(
            changes, env, scope=scope, dry_run=dry_run, ok=not blocked)
        if rules_plan is not None:
            instructions.extend(rules_mod.agent_instructions(
                rules_plan, env, dry_run=dry_run, ok=not blocked))
        result["agent_instructions"] = instructions
    else:
        result["servers"] = servers
    return result
