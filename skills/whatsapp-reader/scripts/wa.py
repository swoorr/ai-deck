#!/usr/bin/env python3
"""Read-only CLI for the local WhatsApp Desktop (macOS) message database.

Source: ~/Library/Group Containers/group.net.whatsapp.WhatsApp.shared/ChatStorage.sqlite
(override the folder with WA_CONTAINER). The database is opened with ``mode=ro`` and
``PRAGMA query_only``: this script never writes, never uses the network and never sends
messages. Python standard library only.

Exit codes: 0 ok, 1 error, 2 chat not found / ambiguous / bad argument, 3 no permission.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path

DEFAULT_CONTAINER = Path.home() / "Library/Group Containers/group.net.whatsapp.WhatsApp.shared"
APPLE_EPOCH = 978307200  # 2001-01-01 00:00 UTC, Core Data reference date

SESSION_TYPES = {0: "person", 1: "group", 2: "broadcast", 3: "status", 4: "community", 5: "channel"}
HIDDEN_SESSION_TYPES = (2, 3)  # broadcast lists and status updates are not chats
MSG_TYPES = {
    0: None, 1: "photo", 2: "video", 3: "voice message", 4: "contact card", 5: "location",
    6: "system", 7: None, 8: "document", 10: "call/system", 11: "gif", 15: "sticker",
    42: "view-once photo", 43: "view-once voice", 54: "video note", 66: "poll",
}
# Technical records (reactions, edits, encryption notices...) hidden by default when empty.
NOISE_TYPES = (6, 10, 14, 59)
ME = "Me"

# Environment passed through when re-running inside a privileged tmux server.
PASS_ENV = ("WA_CONTAINER", "WA_NO_MINIMIZE")

_tmpdirs: list[str] = []


def container() -> Path:
    return Path(os.environ.get("WA_CONTAINER") or DEFAULT_CONTAINER).expanduser()


def chat_db() -> Path:
    return container() / "ChatStorage.sqlite"


def contacts_db() -> Path:
    return container() / "ContactsV2.sqlite"


def die(msg: str, code: int = 1):
    cleanup()
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


class LookupFailed(Exception):
    """A chat reference matched nothing or more than one chat."""

    def __init__(self, ref: str, candidates: list[dict]):
        self.ref, self.candidates = ref, candidates
        what = "matched several chats" if candidates else "matched no chat"
        super().__init__(f"{ref!r} {what}")


def print_lookup_failure(e: LookupFailed) -> None:
    if not e.candidates:
        print(f"error: chat not found: {e.ref!r}. Search first with `wa.py chats -q ...`.", file=sys.stderr)
        return
    print(f"{e.ref!r} matched more than one chat; use an id or the exact name:", file=sys.stderr)
    for c in e.candidates[:15]:
        print(f"  {c['id']:>6}  {c['type']:<9} {c['name']}  ({c['last']})", file=sys.stderr)


def connect_ro(path: Path) -> sqlite3.Connection:
    """Open a SQLite file strictly read-only."""
    if not path.exists():
        die(f"database not found: {path} (is WhatsApp Desktop installed and signed in?)")
    try:
        con = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5)
        con.execute("PRAGMA query_only=on")
        con.execute("select 1 from sqlite_master limit 1").fetchone()
        return con
    except sqlite3.Error as e:
        if "authoriz" in str(e) or "permission" in str(e).lower():
            die(f"cannot read {path}: {e}. The app running this needs Full Disk Access.", 3)
        # WAL index (-shm) missing or locked: read a private temporary copy, deleted on exit.
        tmp = tempfile.mkdtemp(prefix="wa-ro-")
        _tmpdirs.append(tmp)
        for suffix in ("", "-wal", "-shm"):
            src = Path(str(path) + suffix)
            if src.exists():
                shutil.copy2(src, Path(tmp) / (path.name + suffix))
        con = sqlite3.connect(f"{(Path(tmp) / path.name).as_uri()}?mode=ro", uri=True)
        con.execute("PRAGMA query_only=on")
        return con


def cleanup():
    while _tmpdirs:
        shutil.rmtree(_tmpdirs.pop(), ignore_errors=True)


def to_dt(v) -> datetime | None:
    if v is None:
        return None
    try:
        return datetime.fromtimestamp(v + APPLE_EPOCH)
    except (ValueError, OverflowError, OSError):
        return None  # corrupt or far-future timestamp (e.g. status chat)


def to_apple(dt: datetime) -> float:
    return dt.timestamp() - APPLE_EPOCH


def fmt_dt(v) -> str | None:
    d = to_dt(v)
    return d.strftime("%Y-%m-%d %H:%M") if d else None


def parse_when(s: str | None) -> float | None:
    """'2026-11-01', '2026-11-01 14:00', '01.11.2026', '3d', '12h', '30m', '2w', 'today', 'yesterday'.

    Raises ValueError for anything else. Times are local."""
    if not s:
        return None
    s = s.strip().lower()
    now = datetime.now()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if s in ("today", "bugün", "bugun"):
        return to_apple(midnight)
    if s in ("yesterday", "dün", "dun"):
        return to_apple(midnight - timedelta(days=1))
    unit = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}.get(s[-1:])
    if unit and s[:-1].isdigit():
        return to_apple(now - timedelta(**{unit: int(s[:-1])}))
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d", "%d.%m.%Y %H:%M", "%d.%m.%Y"):
        try:
            return to_apple(datetime.strptime(s, fmt))
        except ValueError:
            pass
    raise ValueError(f"cannot parse date {s!r} (e.g. 2026-11-01, '2026-11-01 14:00', 3d, 12h, today)")


def fold(s: str | None) -> str:
    """Case-, accent- and dotted/dotless-i-insensitive form for matching ('IŞIK' == 'isik')."""
    if not s:
        return ""
    s = s.replace("İ", "i").replace("I", "i").replace("ı", "i").casefold()
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c))


class WA:
    def __init__(self, db_path: Path | None = None, contacts_path: Path | None = None):
        self.db_path = Path(db_path) if db_path else chat_db()
        self.base = self.db_path.parent
        self.contacts_path = Path(contacts_path) if contacts_path else self.base / "ContactsV2.sqlite"
        self.con = connect_ro(self.db_path)
        self.con.row_factory = sqlite3.Row
        self.con.create_function("wa_fold", 1, fold, deterministic=True)
        self.names: dict[str, str] = {}
        self._load_names()

    def close(self):
        self.con.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _load_names(self):
        # Priority (low -> high): profile push name < group member name < address book name.
        for r in self.con.execute("select ZJID, ZPUSHNAME from ZWAPROFILEPUSHNAME where ZPUSHNAME <> ''"):
            self.names[r[0]] = "~" + r[1]
        for r in self.con.execute(
            "select ZMEMBERJID, coalesce(nullif(ZCONTACTNAME,''), ZFIRSTNAME) from ZWAGROUPMEMBER "
            "where coalesce(nullif(ZCONTACTNAME,''), ZFIRSTNAME) is not null"
        ):
            self.names[r[0]] = r[1]
        for jid, lid, full in self._address_book():
            if full:
                for j in (jid, lid):
                    if j:
                        self.names[j] = full
        for r in self.con.execute(
            "select ZCONTACTJID, ZPARTNERNAME from ZWACHATSESSION where ZSESSIONTYPE=0 and ZPARTNERNAME <> ''"
        ):
            self.names.setdefault(r[0], r[1])

    def _address_book(self) -> list[tuple]:
        if not self.contacts_path.exists():
            return []
        try:
            c = connect_ro(self.contacts_path)
            try:
                return c.execute(
                    "select ZWHATSAPPID, ZLID, coalesce(nullif(ZFULLNAME,''), nullif(ZBUSINESSNAME,''), ZGIVENNAME) "
                    "from ZWAADDRESSBOOKCONTACT"
                ).fetchall()
            finally:
                c.close()
        except (sqlite3.Error, SystemExit):
            return []

    def phone_of(self, jid: str | None) -> str | None:
        """Phone number (digits) for a person JID, resolving @lid JIDs via the address book."""
        if not jid:
            return None
        if jid.endswith("@s.whatsapp.net"):
            n = jid.split("@")[0]
            return n if n.isdigit() else None
        if jid.endswith("@lid"):
            for wid, lid, _ in self._address_book():
                if lid == jid and wid and wid.endswith("@s.whatsapp.net"):
                    n = wid.split("@")[0]
                    return n if n.isdigit() else None
        return None

    def name_of(self, jid: str | None) -> str | None:
        if not jid:
            return None
        return self.names.get(jid) or jid.split("@")[0]

    # ---------- chats ----------
    def chats(self, query=None, unread=False, kind=None, archived=None, limit=30, include_hidden=False):
        sql = """select Z_PK id, ZCONTACTJID jid, ZPARTNERNAME name, ZSESSIONTYPE type, ZUNREADCOUNT unread,
                        ZARCHIVED archived, ZLASTMESSAGEDATE sortdate, ZLASTMESSAGETEXT last_text,
                        (select max(ZMESSAGEDATE) from ZWAMESSAGE where Z_PK = s.ZLASTMESSAGE) last
                 from ZWACHATSESSION s where coalesce(ZREMOVED,0)=0 and coalesce(ZHIDDEN,0)=0"""
        args: list = []
        if not include_hidden:
            sql += f" and ZSESSIONTYPE not in {HIDDEN_SESSION_TYPES}"
        if unread:
            sql += " and ZUNREADCOUNT > 0"
        if kind is not None:
            sql += " and ZSESSIONTYPE=?"
            args.append(kind)
        if archived is not None:
            sql += " and coalesce(ZARCHIVED,0)=?"
            args.append(int(archived))
        sql += " order by ZLASTMESSAGEDATE desc"
        rows = [self._chat_row(r) for r in self.con.execute(sql, args)]
        if query:
            q = fold(query)
            digits = query.lstrip("+").replace(" ", "")
            rows = [r for r in rows if q in fold(r["name"]) or (digits.isdigit() and digits in (r["jid"] or ""))]
        return rows[:limit] if limit else rows

    def _chat_row(self, r):
        name = r["name"] or self.name_of(r["jid"])
        horizon = to_apple(datetime.now())
        # Pinned chats get a far-future ZLASTMESSAGEDATE so they sort first.
        pinned = bool(r["sortdate"] and r["sortdate"] > horizon + 86400 * 365)
        last = r["last"]
        if last is None and r["sortdate"] and r["sortdate"] < horizon + 86400:
            last = r["sortdate"]
        return {
            "id": r["id"], "name": name, "jid": r["jid"],
            "type": SESSION_TYPES.get(r["type"], str(r["type"])),
            "unread": max(r["unread"] or 0, 0), "archived": bool(r["archived"]), "pinned": pinned,
            "last": fmt_dt(last) if last is not None else None,
            "last_text": (r["last_text"] or "")[:120],
        }

    def resolve_chat(self, ref: str) -> dict:
        """Chat by id, exact JID, exact name, or a unique name/number fragment. Raises LookupFailed."""
        cands = self.chats(include_hidden=True, limit=0)
        if ref.isdigit():
            hit = [c for c in cands if c["id"] == int(ref)]
            if hit:
                return hit[0]
        exact = [c for c in cands if c["jid"] == ref or fold(c["name"]) == fold(ref)]
        if len(exact) == 1:
            return exact[0]
        digits = ref.lstrip("+").replace(" ", "")
        part = exact or [c for c in cands
                         if fold(ref) in fold(c["name"]) or (digits.isdigit() and digits in (c["jid"] or ""))]
        if len(part) == 1:
            return part[0]
        raise LookupFailed(ref, part)

    # ---------- messages ----------
    def messages(self, chat_id=None, since=None, until=None, text=None, limit=50,
                 from_me=None, show_all=False, media=False, order="desc"):
        sql = """select m.Z_PK id, m.ZCHATSESSION chat, m.ZISFROMME from_me, m.ZMESSAGEDATE date,
                        m.ZMESSAGETYPE type, m.ZTEXT text, m.ZFROMJID from_jid, m.ZPUSHNAME push,
                        m.ZSTARRED starred, gm.ZMEMBERJID member_jid,
                        coalesce(nullif(gm.ZCONTACTNAME,''), gm.ZFIRSTNAME) member_name,
                        i.ZTITLE title, i.ZMEDIALOCALPATH path, i.ZMOVIEDURATION dur, i.ZVCARDNAME vcard,
                        i.ZLATITUDE lat, i.ZLONGITUDE lon,
                        s.ZPARTNERNAME chat_name, s.ZCONTACTJID chat_jid, s.ZSESSIONTYPE chat_type,
                        p.ZTEXT reply_text
                 from ZWAMESSAGE m
                 join ZWACHATSESSION s on s.Z_PK = m.ZCHATSESSION
                 left join ZWAGROUPMEMBER gm on gm.Z_PK = m.ZGROUPMEMBER
                 left join ZWAMEDIAITEM i on i.Z_PK = m.ZMEDIAITEM
                 left join ZWAMESSAGE p on p.Z_PK = m.ZPARENTMESSAGE
                 where 1=1"""
        args: list = []
        if chat_id is not None:
            sql += " and m.ZCHATSESSION=?"
            args.append(chat_id)
        else:
            sql += f" and s.ZSESSIONTYPE not in {HIDDEN_SESSION_TYPES} and coalesce(s.ZREMOVED,0)=0"
        if since is not None:
            sql += " and m.ZMESSAGEDATE >= ?"
            args.append(since)
        if until is not None:
            sql += " and m.ZMESSAGEDATE < ?"
            args.append(until)
        if from_me is not None:
            sql += " and m.ZISFROMME=?"
            args.append(int(from_me))
        if text:
            sql += " and instr(wa_fold(coalesce(m.ZTEXT,'') || ' ' || coalesce(i.ZTITLE,'')), ?) > 0"
            args.append(fold(text))
        if not show_all:
            sql += f""" and not (m.ZMESSAGETYPE in {NOISE_TYPES}
                                 and coalesce(m.ZTEXT,'')='' and coalesce(i.ZTITLE,'')='')"""
        sql += " order by m.ZMESSAGEDATE desc, m.Z_PK desc"
        if limit:
            sql += " limit ?"
            args.append(limit)
        rows = [self._msg_row(r, media) for r in self.con.execute(sql, args)]
        if order == "asc":
            rows.reverse()
        return rows

    def _msg_row(self, r, media=False):
        if r["from_me"]:
            sender = ME
        elif r["chat_type"] in (1, 4):
            sender = (self.names.get(r["member_jid"]) or r["member_name"] or r["push"]
                      or self.name_of(r["member_jid"] or r["from_jid"]))
        else:
            sender = r["chat_name"] or self.name_of(r["chat_jid"])
        label = MSG_TYPES.get(r["type"], f"type {r['type']}")
        body = (r["text"] or "").strip()
        extra = []
        if label:
            if r["type"] in (2, 3, 43, 54) and r["dur"]:
                label += f" {int(r['dur'])}s"
            if r["type"] == 4 and r["vcard"]:
                label += f": {r['vcard']}"
            if r["type"] == 5 and r["lat"]:
                label += f": {r['lat']:.5f},{r['lon']:.5f}"
            extra.append(f"[{label}]")
        if r["title"] and r["title"] not in body:
            extra.append(r["title"].strip())
        out = {
            "id": r["id"], "chat_id": r["chat"],
            "chat": r["chat_name"] or self.name_of(r["chat_jid"]),
            "date": fmt_dt(r["date"]),
            "from_me": bool(r["from_me"]), "sender": sender,
            "text": " ".join(extra + ([body] if body else [])),
        }
        if r["reply_text"]:
            out["reply_to"] = r["reply_text"][:80]
        if r["starred"]:
            out["starred"] = True
        if media and r["path"]:
            root = (self.base / "Message").resolve()
            p = (root / r["path"]).resolve()
            if not p.is_relative_to(root):
                out["media"] = "(invalid path)"
            else:
                out["media"] = str(p) if p.exists() else f"(not downloaded) {r['path']}"
        return out

    def unread(self, per_chat: int = 50) -> list[dict]:
        out = []
        for ch in self.chats(unread=True, limit=0):
            msgs = self.messages(ch["id"], limit=min(ch["unread"], per_chat), from_me=False, order="asc")
            out.append({**ch, "messages": msgs})
        return out

    def info(self) -> dict:
        """Database status only; never message content."""
        q = lambda s: self.con.execute(s).fetchone()[0]  # noqa: E731
        return {
            "db": str(self.db_path),
            "messages": q("select count(*) from ZWAMESSAGE"),
            "chats": q("select count(*) from ZWACHATSESSION where coalesce(ZREMOVED,0)=0"),
            "unread_chats": q("select count(*) from ZWACHATSESSION where ZUNREADCOUNT>0 "
                              f"and ZSESSIONTYPE not in {HIDDEN_SESSION_TYPES}"),
            "last_message": fmt_dt(q("select max(ZMESSAGEDATE) from ZWAMESSAGE")),
            "known_names": len(self.names),
        }


# ---------- output ----------
def emit(rows, as_json, fmt):
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
        return
    for r in rows:
        print(fmt(r))
    if not rows:
        print("(no results)")


def fmt_chat(c):
    flags = ((f" ({c['unread']} unread)" if c["unread"] else "") + (" [archived]" if c["archived"] else "")
             + (" [pinned]" if c["pinned"] else ""))
    return f"{c['id']:>6}  {c['last'] or '-':<16}  {c['type']:<9} {c['name']}{flags}"


def fmt_msg_factory(with_chat):
    def f(m):
        head = f"{m['date']}  " + (f"[{m['chat']}] " if with_chat else "")
        reply = f" ↪«{m['reply_to']}»" if m.get("reply_to") else ""
        media = f"  <{m['media']}>" if m.get("media") else ""
        text = m["text"].replace("\n", "\n    ")
        return f"{head}{m['sender']}:{reply} {text}{media}"
    return f


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="wa.py", description="Query local WhatsApp Desktop messages (read-only)")
    ap.add_argument("--json", action="store_true", help="JSON output (put before the subcommand)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("chats", help="list chats by last message")
    c.add_argument("-q", "--query", help="filter by name or number fragment")
    c.add_argument("--unread", action="store_true", help="only chats with unread messages")
    kind = c.add_mutually_exclusive_group()
    kind.add_argument("--groups", action="store_true", help="only groups")
    kind.add_argument("--people", action="store_true", help="only one-to-one chats")
    c.add_argument("--archived", action="store_true", help="only archived chats")
    c.add_argument("-n", "--limit", type=int, default=30, help="0 = no limit")

    def msg_opts(p, default_limit=50):
        p.add_argument("--since", help="start: 2026-11-01, '2026-11-01 14:00', 01.11.2026, 3d, 12h, today, yesterday")
        p.add_argument("--until", help="end (exclusive), same formats")
        p.add_argument("-n", "--limit", type=int, default=default_limit, help="0 = no limit")
        who = p.add_mutually_exclusive_group()
        who.add_argument("--from-me", action="store_true", help="only messages I sent")
        who.add_argument("--from-them", action="store_true", help="only messages from others")
        p.add_argument("--all", action="store_true", help="include empty technical records (reactions, system)")
        p.add_argument("--media", action="store_true", help="add local media file paths")

    r = sub.add_parser("read", help="messages of one chat (oldest first)")
    r.add_argument("chat", help="chat id, JID, or name fragment")
    msg_opts(r)

    s = sub.add_parser("search", help="search message text and media titles")
    s.add_argument("text")
    s.add_argument("--chat", help="only in this chat")
    msg_opts(s, 30)

    rc = sub.add_parser("recent", help="latest messages across all chats")
    rc.add_argument("--hours", type=float, default=24)
    msg_opts(rc, 100)

    sub.add_parser("unread", help="unread chats and their unread messages")
    sub.add_parser("info", help="database status (no message content)")
    return ap


def main(argv: list[str] | None = None) -> int:
    a = build_parser().parse_args(argv)
    wa = WA()
    try:
        if a.cmd == "chats":
            kind = 1 if a.groups else 0 if a.people else None
            emit(wa.chats(a.query, a.unread, kind, True if a.archived else None, a.limit), a.json, fmt_chat)
            return 0
        if a.cmd == "info":
            print(json.dumps(wa.info(), ensure_ascii=False, indent=1))
            return 0
        if a.cmd == "unread":
            out = wa.unread()
            if a.json:
                emit(out, True, None)
                return 0
            if not out:
                print("(no unread messages)")
            for ch in out:
                print(f"\n## {ch['name']} — {ch['unread']} unread (id {ch['id']})")
                for m in ch["messages"]:
                    print("  " + fmt_msg_factory(False)(m))
            return 0

        from_me = True if a.from_me else False if a.from_them else None
        try:
            since, until = parse_when(a.since), parse_when(a.until)
        except ValueError as e:
            die(str(e), 2)
        try:
            if a.cmd == "read":
                ch = wa.resolve_chat(a.chat)
                if not a.json:
                    print(f"# {ch['name']} ({ch['type']}, id {ch['id']})")
                emit(wa.messages(ch["id"], since, until, None, a.limit, from_me, a.all, a.media, "asc"),
                     a.json, fmt_msg_factory(False))
            elif a.cmd == "search":
                cid = wa.resolve_chat(a.chat)["id"] if a.chat else None
                emit(wa.messages(cid, since, until, a.text, a.limit, from_me, a.all, a.media),
                     a.json, fmt_msg_factory(cid is None))
            elif a.cmd == "recent":
                since = since if since is not None else to_apple(datetime.now() - timedelta(hours=a.hours))
                emit(wa.messages(None, since, until, None, a.limit, from_me, a.all, a.media, "asc"),
                     a.json, fmt_msg_factory(True))
        except LookupFailed as e:
            print_lookup_failure(e)
            return 2
        return 0
    finally:
        wa.close()
        cleanup()


# ---------- macOS permission helpers ----------
def wait_for(cond, timeout: float, step: float = 0.25):
    end = time.time() + timeout
    while time.time() < end:
        r = cond()
        if r:
            return r
        time.sleep(step)
    return None


def can_read(path: Path, timeout: float = 5.0) -> bool:
    """Try to read one byte in a child process. Without Full Disk Access, macOS (TCC) can
    block the open silently; a timeout or error means 'not readable from this client'."""
    try:
        r = subprocess.run([sys.executable, "-c", "import sys; open(sys.argv[1], 'rb').read(1)", str(path)],
                           capture_output=True, timeout=timeout)
        return r.returncode == 0
    except subprocess.TimeoutExpired:
        return False


def run_in_tmux(script: Path, argv: list[str], timeout: float) -> tuple[int, str] | None:
    """Optional fallback: re-run ``script argv`` inside a tmux server that already holds the
    needed macOS permissions (Full Disk Access / Accessibility).

    Enabled only when WA_TMUX_SOCKET names that server (``tmux -L <name>``). If it is not
    running and WA_TMUX_LAUNCHD_LABEL is set, the launchd job is kick-started once.
    Returns (exit code, combined output), (124, partial output) on timeout, or None if the
    fallback is not configured or not available."""
    name = os.environ.get("WA_TMUX_SOCKET")
    if not name or not shutil.which("tmux"):
        return None
    sock = ["tmux", "-L", name]

    def alive() -> bool:
        try:
            return subprocess.run(sock + ["has-session"], capture_output=True, timeout=5).returncode == 0
        except subprocess.TimeoutExpired:
            return False

    if not alive():
        label = os.environ.get("WA_TMUX_LAUNCHD_LABEL")
        if not label:
            return None
        try:
            subprocess.run(["launchctl", "kickstart", f"gui/{os.getuid()}/{label}"],
                           capture_output=True, timeout=10)
        except subprocess.TimeoutExpired:
            return None
        if not wait_for(alive, 5, 0.2):
            return None
    tmp = Path(tempfile.mkdtemp(prefix="wa-tmux-"))
    out, rc = tmp / "out", tmp / "rc"
    env = ["env", "WA_IN_TMUX=1"] + [f"{k}={os.environ[k]}" for k in PASS_ENV if k in os.environ]
    cmd = shlex.join(env + [sys.executable, str(script), *argv])
    session = f"wa-{os.getpid()}-{int(time.time())}"
    try:
        try:
            started = subprocess.run(
                sock + ["new-session", "-d", "-s", session,
                        f"{cmd} > {shlex.quote(str(out))} 2>&1; echo $? > {shlex.quote(str(rc))}"],
                capture_output=True, timeout=10).returncode == 0
        except subprocess.TimeoutExpired:
            started = False
        if not started:
            return None
        if not wait_for(lambda: rc.exists() and rc.read_text().strip(), timeout, 0.3):
            subprocess.run(sock + ["kill-session", "-t", session], capture_output=True, timeout=5)
            return 124, out.read_text() if out.exists() else ""
        return int(rc.read_text().strip()), out.read_text()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def entry() -> None:
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # clean exit with `| head`
    db = chat_db()
    if os.environ.get("WA_IN_TMUX") != "1" and db.exists() and not can_read(db):
        res = run_in_tmux(Path(__file__).resolve(), sys.argv[1:], timeout=90)
        if res is None:
            die("the WhatsApp database is not readable from this app (macOS permission prompt or no "
                "Full Disk Access). Grant Full Disk Access to the terminal/agent app, or set "
                "WA_TMUX_SOCKET to a tmux server that has it.", 3)
        code, text = res
        sys.stdout.write(text)
        if code == 124:
            die("read inside tmux timed out after 90 s.", 3)
        sys.exit(code)
    sys.exit(main())


if __name__ == "__main__":
    entry()
