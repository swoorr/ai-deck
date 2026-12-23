#!/usr/bin/env python3
"""Send a WhatsApp message or file through the official WhatsApp Desktop app (macOS).

No extra linked device, no third-party library: the chat is resolved from the local
database, opened in the app, the composer text is verified through the Accessibility API,
Return is pressed, and the new outgoing message is confirmed in the local database.
If any verification fails, Return is not pressed.

Default is a dry run (preview only). Nothing is sent without --yes.
Permissions: Full Disk Access (read the database) and Accessibility (keys, composer).

Exit codes: 0 sent / preview, 2 bad argument or target, 3 no Accessibility permission,
4 chat or composer could not be verified (nothing sent), 5 Return pressed but the message
was not seen in the local database (check WhatsApp; do NOT resend), 6 identical text was
already sent to this chat in the last 24 h (nothing sent).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import wa  # noqa: E402

APP = "WhatsApp"
BUNDLE_ID = "net.whatsapp.WhatsApp"
SENDABLE = {"person", "group"}
MAX_TEXT = 65536
DUPLICATE_WINDOW_HOURS = 24
EXIT_USAGE, EXIT_NO_AX, EXIT_UNVERIFIED, EXIT_UNCONFIRMED, EXIT_DUPLICATE = 2, 3, 4, 5, 6


def die(msg: str, code: int = 1):
    wa.cleanup()
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def norm(s: str | None) -> str:
    return unicodedata.normalize("NFC", (s or "")).replace("\r\n", "\n").replace("\r", "\n") \
        .replace(" ", "\n").strip()


def applescript_str(s: str) -> str:
    """Quote a Python string as an AppleScript string literal."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def parse_phone(ref: str) -> str | None:
    """'+1 555 010 0000' -> '15550100000'. None if ref is not phone-shaped (no leading '+').
    Raises ValueError for a '+' reference that is not a valid E.164 number."""
    if not ref.startswith("+"):
        return None
    digits = "".join(ch for ch in ref[1:] if ch not in " -().")
    if not digits.isdigit() or not 7 <= len(digits) <= 15:
        raise ValueError(f"invalid phone number {ref!r}; use international format like +15550100000")
    return digits


# ---------- target resolution (read-only) ----------
def target(ref: str, w: wa.WA | None = None) -> dict:
    own = w is None
    w = w or wa.WA()
    try:
        try:
            phone = parse_phone(ref)
        except ValueError as e:
            die(str(e), EXIT_USAGE)
        if phone:
            jid = f"{phone}@s.whatsapp.net"
            hit = [c for c in w.chats(limit=0) if c["jid"] == jid]
            ch = hit[0] if hit else {"id": None, "name": ref, "jid": jid, "type": "person"}
        else:
            try:
                ch = w.resolve_chat(ref)
            except wa.LookupFailed as e:
                wa.print_lookup_failure(e)
                wa.cleanup()
                sys.exit(EXIT_USAGE)
        if ch["type"] not in SENDABLE:
            die(f"{ch['name']!r} is a {ch['type']}; only people and groups can receive messages.", EXIT_USAGE)
        phone = w.phone_of(ch["jid"]) if ch["type"] == "person" else None
        return {**ch, "phone": phone, "route": "url" if phone else "search"}
    finally:
        if own:
            w.close()


def duplicate_of(chat_id, text: str | None, hours: float = DUPLICATE_WINDOW_HOURS) -> int | None:
    """Id of a message I already sent to this chat with the same text in the last `hours`."""
    if chat_id is None or not text:
        return None
    since = wa.to_apple(datetime.now() - timedelta(hours=hours))
    want = norm(text)
    with wa.WA() as w:
        rows = w.con.execute(
            "select Z_PK, ZTEXT from ZWAMESSAGE where ZCHATSESSION=? and ZISFROMME=1 and ZMESSAGEDATE>=? "
            "order by Z_PK desc", (chat_id, since)).fetchall()
    for pk, t in rows:
        if norm(t) == want:
            return pk
    return None


def sent_in_db(chat_id, since: float, text: str | None, is_file: bool):
    """After sending: look for the new outgoing message in the local database."""
    if chat_id is None:
        return None
    with wa.WA() as w:
        rows = w.con.execute(
            "select Z_PK, ZTEXT, ZMESSAGETYPE from ZWAMESSAGE where ZCHATSESSION=? and ZISFROMME=1 "
            "and ZMESSAGEDATE>=? order by Z_PK desc limit 20", (chat_id, since)).fetchall()
    for pk, t, typ in rows:
        if is_file and typ not in (0, 7):
            return pk
        if text is not None and norm(t) == norm(text):
            return pk
    return None


# ---------- macOS UI helpers (only used with --yes / --open-only) ----------
def osa(script: str, lang: str = "AppleScript", timeout: float = 15) -> str:
    try:
        p = subprocess.run(["osascript", "-l", lang, "-e", script], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        die("osascript timed out", EXIT_UNVERIFIED)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip())
    return p.stdout.strip()


def ax_trusted() -> bool:
    # Some hosts hang on this check; treat a timeout as "not trusted" so the tmux fallback can run.
    try:
        p = subprocess.run(["osascript", "-l", "JavaScript", "-e",
                            "ObjC.import('ApplicationServices'); $.AXIsProcessTrusted()"],
                           capture_output=True, text=True, timeout=8)
    except subprocess.TimeoutExpired:
        return False
    return p.returncode == 0 and p.stdout.strip() == "true"


def minimize_whatsapp() -> None:
    """Minimize WhatsApp after a send attempt. Disable with WA_NO_MINIMIZE=1."""
    if os.environ.get("WA_NO_MINIMIZE") == "1":
        return
    script = (f'tell application "System Events"\nif exists process "{APP}" then\ntell process "{APP}"\n'
              'repeat with w in windows\ntry\nset value of attribute "AXMinimized" of w to true\nend try\n'
              'end repeat\nend tell\nend if\nend tell')
    try:
        subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=8)
    except Exception:
        pass


def frontmost() -> str:
    return osa('tell application "System Events" to get name of first process whose frontmost is true')


def focused_value() -> str | None:
    """Text of the focused element in WhatsApp (the composer). None if unreadable."""
    js = f"""
    const p = Application('System Events').processes['{APP}'];
    let v = null;
    try {{ const el = p.attributes['AXFocusedUIElement'].value(); v = el.attributes['AXValue'].value(); }} catch (e) {{}}
    v === null || v === undefined ? '<<none>>' : String(v)
    """
    try:
        out = osa(js, "JavaScript")
    except RuntimeError:
        return None
    return None if out == "<<none>>" else out


def window_texts() -> str:
    """Visible static texts of the front window (slow fallback for title verification)."""
    js = f"""
    const w = Application('System Events').processes['{APP}'].windows[0];
    const out = [];
    try {{ out.push(w.name()); }} catch (e) {{}}
    try {{ w.entireContents().forEach(e => {{ try {{ if (e.role() === 'AXStaticText' || e.role() === 'AXHeading') {{ const v = e.value() || e.name(); if (v) out.push(String(v)); }} }} catch (x) {{}} }}); }} catch (e) {{}}
    out.join('\\n')
    """
    try:
        return osa(js, "JavaScript", timeout=25)
    except RuntimeError:
        return ""


_AX_PRELUDE = r"""
ObjC.import('ApplicationServices'); ObjC.import('AppKit');
ObjC.bindFunction('AXUIElementCopyAttributeValue', ['int', ['id', 'id', 'id*']]);
ObjC.bindFunction('AXUIElementPerformAction', ['int', ['id', 'id']]);
ObjC.bindFunction('AXUIElementCreateApplication', ['id', ['int']]);
function findById(ident, onFound) {
  const apps = $.NSRunningApplication.runningApplicationsWithBundleIdentifier('__BUNDLE__');
  if (apps.count === 0) return '';
  const root = $.AXUIElementCreateApplication(apps.objectAtIndex(0).processIdentifier);
  const get = (el, a) => { const r = Ref(); return $.AXUIElementCopyAttributeValue(el, $(a), r) === 0 ? r[0] : null; };
  const str = v => { try { return (v && v.isKindOfClass($.NSString)) ? v.js : null; } catch (e) { return null; } };
  const win = get(root, 'AXFocusedWindow') || get(root, 'AXMainWindow');
  if (!win) return '';
  const q = [[win, 0]]; let n = 0; const t0 = Date.now();
  while (q.length && n < 5000 && Date.now() - t0 < 6000) {
    const [el, d] = q.shift(); n++;
    if (str(get(el, 'AXIdentifier')) === ident) return onFound(el, get, str);
    if (d > 30) continue;
    const kids = get(el, 'AXChildren');
    if (kids) for (let i = 0; i < kids.count; i++) q.push([kids.objectAtIndex(i), d + 1]);
  }
  return '';
}
""".replace("__BUNDLE__", BUNDLE_ID)

HEADER_JS = _AX_PRELUDE + r"""
function run() {
  return findById('NavigationBar_HeaderViewButton', (el, get, str) => JSON.stringify({
    name: str(get(el, 'AXDescription')) || str(get(el, 'AXTitle')) || '', value: str(get(el, 'AXValue')) || '' }));
}
"""

# Setting AXFocused reports success but WhatsApp does not move focus; AXPress does.
FOCUS_COMPOSER_JS = _AX_PRELUDE + r"""
function run() {
  return findById('ChatBar_ComposerTextView',
    el => $.AXUIElementPerformAction(el, $('AXPress')) === 0 ? 'ok' : 'pressfail') || 'notfound';
}
"""

_BIDI = dict.fromkeys(map(ord, "‎‏‪‫‬‭‮⁦⁧⁨⁩"))


def clean(s: str | None) -> str:
    return unicodedata.normalize("NFC", (s or "")).translate(_BIDI).strip()


def chat_header() -> dict | None:
    """Open chat's header button {name, value}, read directly via Accessibility (~0.1 s)."""
    try:
        out = osa(HEADER_JS, "JavaScript", timeout=12)
    except RuntimeError:
        return None
    if not out:
        return None
    try:
        d = json.loads(out)
    except ValueError:
        return None
    return {"name": clean(d.get("name")), "value": clean(d.get("value"))}


def chat_is_open(name: str) -> bool:
    """True only if the open chat's title equals `name` exactly. The header is drawn a few
    seconds after opening, so poll for up to 6 s before falling back to a window scan."""
    want = clean(name)
    if wa.wait_for(lambda: (lambda h: h is not None and h["name"] == want)(chat_header()), 6, 0.3):
        return True
    h = chat_header()
    if h is not None:
        return h["name"] == want
    return want in clean(window_texts())


def key(code: int):
    """Layout-independent keys only: 36 Return, 125 Down arrow."""
    osa(f'tell application "System Events" to tell process "{APP}" to key code {code}')


def shortcut(char: str):
    """Cmd+<char>, resolved through the current keyboard layout (safe on AZERTY etc.)."""
    osa(f'tell application "System Events" to tell process "{APP}" to keystroke {applescript_str(char)} '
        'using command down')


def activate():
    osa(f'tell application "{APP}" to activate')


def clip_get() -> bytes:
    return subprocess.run(["pbpaste"], capture_output=True, timeout=5).stdout


def clip_set_text(s: str):
    subprocess.run(["pbcopy"], input=s.encode(), check=True, timeout=5)


def clip_set_file(p: Path):
    osa(f"set the clipboard to (POSIX file {applescript_str(str(p))})")


def open_url(phone: str, text: str | None):
    url = f"whatsapp://send?phone={phone}" + (f"&text={quote(text, safe='')}" if text else "")
    subprocess.run(["open", url], check=True, timeout=10)
    if not wa.wait_for(lambda: frontmost() == APP, 8):
        activate()


def open_search(name: str):
    """Open a chat through the app's own search and verify its title.
    The first result row can be a section header, so try 1-4 Down presses, verifying each time.
    Opening a wrong chat is harmless: nothing is typed unless the title matches exactly."""
    activate()
    wa.wait_for(lambda: frontmost() == APP, 5)
    for downs in (1, 2, 3, 4):
        shortcut("f")
        time.sleep(0.4)
        clip_set_text(name)
        shortcut("a")
        shortcut("v")
        time.sleep(1.2)
        for _ in range(downs):
            key(125)
            time.sleep(0.2)
        key(36)
        time.sleep(1.0)
        if chat_is_open(name):
            return


def focus_composer() -> bool:
    try:
        return osa(FOCUS_COMPOSER_JS, "JavaScript", timeout=12) == "ok"
    except RuntimeError:
        return False


ATTACH_DOCUMENT_JS = r"""
ObjC.import('ApplicationServices'); ObjC.import('AppKit');
ObjC.bindFunction('AXUIElementCopyAttributeValue', ['int', ['id', 'id', 'id*']]);
ObjC.bindFunction('AXUIElementPerformAction', ['int', ['id', 'id']]);
ObjC.bindFunction('AXUIElementCreateApplication', ['id', ['int']]);
function run() {
  const apps = $.NSRunningApplication.runningApplicationsWithBundleIdentifier('net.whatsapp.WhatsApp');
  if (apps.count === 0) return 'noapp';
  const root = $.AXUIElementCreateApplication(apps.objectAtIndex(0).processIdentifier);
  const get = (el, a) => { const r = Ref(); return $.AXUIElementCopyAttributeValue(el, $(a), r) === 0 ? r[0] : null; };
  const str = v => { try { return (v && v.isKindOfClass($.NSString)) ? v.js : null; } catch (e) { return null; } };
  const wins = get(root, 'AXWindows');
  const win = get(root, 'AXFocusedWindow') || get(root, 'AXMainWindow') || (wins && wins.count > 0 ? wins.objectAtIndex(0) : null);
  if (!win) return 'nowin';
  const q = [[win, 0]]; let n = 0; let pressed = false;
  while (q.length && n < 3000) {
    const [el, d] = q.shift(); n++;
    if (str(get(el, 'AXIdentifier')) === 'ChatBar_AttachMediaButton') {
      $.AXUIElementPerformAction(el, $('AXPress'));
      pressed = true;
      break;
    }
    if (d > 25) continue;
    const kids = get(el, 'AXChildren');
    if (kids) for (let i = 0; i < kids.count; i++) q.push([kids.objectAtIndex(i), d + 1]);
  }
  if (!pressed) return 'noattachbtn';
  let pop = null;
  for (let t = 0; t < 8 && !pop; t++) {
    $.NSThread.sleepForTimeInterval(0.2);
    const wkids = get(win, 'AXChildren');
    for (let i = 0; i < (wkids ? wkids.count : 0); i++) {
      const k = wkids.objectAtIndex(i);
      if (str(get(k, 'AXRole')) === 'AXPopover') { pop = k; break; }
    }
  }
  if (!pop) return 'nopopover';
  const pq = [[pop, 0]]; let m = 0;
  while (pq.length && m < 300) {
    const [el, d] = pq.shift(); m++;
    if (str(get(el, 'AXIdentifier')) === 'WAActionSheetController_Document') {
      return $.AXUIElementPerformAction(el, $('AXPress')) === 0 ? 'ok' : 'pressfail';
    }
    const kids = get(el, 'AXChildren');
    if (kids) for (let i = 0; i < kids.count; i++) pq.push([kids.objectAtIndex(i), d + 1]);
  }
  return 'nodoc';
}
"""


def has_open_sheet() -> bool:
    try:
        return osa(f'tell application "System Events" to tell process "{APP}" to return (count of sheets of window 1) > 0') == "true"
    except RuntimeError:
        return False


def attach_document_via_picker(fpath: Path) -> bool:
    """Fall back to Share -> Document picker when clipboard paste does not open an attachment sheet."""
    activate()
    time.sleep(0.3)
    if osa(ATTACH_DOCUMENT_JS, "JavaScript", timeout=12) != "ok":
        return False
    time.sleep(1.2)
    osa('tell application "System Events" to keystroke "g" using {command down, shift down}')
    time.sleep(0.7)
    clip_set_text(str(fpath))
    osa('tell application "System Events" to keystroke "v" using {command down}')
    time.sleep(0.4)
    osa('tell application "System Events" to key code 36')
    time.sleep(0.8)
    osa('tell application "System Events" to key code 36')
    return True


def compose_ready(text: str | None) -> bool:
    v = focused_value()
    if v is None:
        return False
    return norm(v) == norm(text) if text is not None else True


def ensure_accessibility(argv: list[str]) -> None:
    """Return if this process may drive the UI; otherwise re-run in the configured tmux or exit 3."""
    if ax_trusted():
        return
    if os.environ.get("WA_IN_TMUX") != "1":
        res = wa.run_in_tmux(Path(__file__).resolve(), argv, timeout=120)
        if res is not None:
            code, out = res
            sys.stdout.write(out)
            if code == 124:
                die("send inside tmux did not finish in 120 s; check WhatsApp before retrying.", EXIT_UNCONFIRMED)
            sys.exit(code)
    die("Accessibility permission missing: System Settings > Privacy & Security > Accessibility, "
        "enable the app running this command (or set WA_TMUX_SOCKET to a tmux server that has it).", EXIT_NO_AX)


# ---------- CLI ----------
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="send.py",
                                 description="Send via WhatsApp Desktop (default: preview only, nothing is sent)")
    ap.add_argument("chat", help="chat id, name, JID, or +<country><number>")
    src = ap.add_mutually_exclusive_group()
    src.add_argument("-m", "--text", help="message text")
    src.add_argument("--text-file", help="read message text from a file (- = stdin)")
    ap.add_argument("--file", help="file to send (photo/video/document); text follows as a separate message")
    ap.add_argument("--yes", action="store_true", help="really send (otherwise preview only)")
    ap.add_argument("--allow-duplicate", action="store_true",
                    help=f"send even if the same text went to this chat in the last {DUPLICATE_WINDOW_HOURS} h")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--open-only", action="store_true",
                    help="only open the chat and verify its title; type and send nothing")
    return ap


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    a = build_parser().parse_args(argv)

    text = a.text
    if a.text_file:
        text = sys.stdin.read() if a.text_file == "-" else Path(a.text_file).expanduser().read_text()
    text = norm(text) or None
    fpath = Path(a.file).expanduser().resolve() if a.file else None
    if not text and not fpath and not a.open_only:
        die("--text, --text-file or --file is required", EXIT_USAGE)
    if text and len(text) > MAX_TEXT:
        die(f"text is longer than {MAX_TEXT} characters", EXIT_USAGE)
    if fpath and not fpath.is_file():
        die(f"file not found: {fpath}", EXIT_USAGE)

    t = target(a.chat)
    dup = duplicate_of(t["id"], text)
    plan = {"chat": t["name"], "chat_id": t["id"], "type": t["type"], "jid": t["jid"], "route": t["route"],
            "text": text, "file": str(fpath) if fpath else None, "duplicate_of": dup}

    if a.open_only:
        ensure_accessibility(argv)
        old_clip = clip_get()
        try:
            if t["route"] == "url":
                open_url(t["phone"], None)
            else:
                open_search(t["name"])
            h = chat_header()
            ok = chat_is_open(t["name"])
        finally:
            subprocess.run(["pbcopy"], input=old_clip, timeout=5)
            wa.cleanup()
        print(json.dumps({"open_only": True, "chat": t["name"], "route": t["route"], "header": h, "verified": ok},
                         ensure_ascii=False))
        return 0 if ok else EXIT_UNVERIFIED

    if not a.yes:
        if a.json:
            print(json.dumps({"dry_run": True, **plan}, ensure_ascii=False, indent=1))
        else:
            print(f"PREVIEW (not sent) -> {t['name']} [{t['type']}, id {t['id']}, {t['jid']}]")
            if fpath:
                print(f"  file: {fpath}")
            if text:
                print("  text: " + text.replace("\n", "\n        "))
            if dup:
                print(f"  WARNING: identical text already sent to this chat (message id {dup}).")
            print("To send, run the same command with --yes after the user confirms.")
        wa.cleanup()
        return 0

    if dup and not a.allow_duplicate:
        die(f"identical text was already sent to this chat in the last {DUPLICATE_WINDOW_HOURS} h "
            f"(message id {dup}); nothing sent. Use --allow-duplicate only if the user asked for it.",
            EXIT_DUPLICATE)

    ensure_accessibility(argv)

    import atexit
    atexit.register(minimize_whatsapp)
    old_clip = clip_get()
    start = wa.to_apple(datetime.now()) - 2
    results = []
    try:
        if t["route"] == "url":
            # With a file, open the chat without text; the text goes as a separate message.
            open_url(t["phone"], None if fpath else text)
        else:
            open_search(t["name"])
            if not chat_is_open(t["name"]):
                die(f"could not verify that chat {t['name']!r} is open; nothing sent.", EXIT_UNVERIFIED)

        if fpath:
            if t["route"] == "url" and not wa.wait_for(lambda: chat_is_open(t["name"]), 8, 0.7):
                die(f"could not verify that chat {t['name']!r} is open; nothing sent.", EXIT_UNVERIFIED)
            if not focus_composer():
                die("could not focus the message box; nothing sent.", EXIT_UNVERIFIED)
            time.sleep(0.5)
            clip_set_file(fpath)
            shortcut("v")
            time.sleep(2.0)  # attachment preview sheet
            if not has_open_sheet() and not wa.wait_for(lambda: sent_in_db(t["id"], start, None, True), 1.5, 0.5):
                if not attach_document_via_picker(fpath):
                    die("could not open the document picker; nothing sent.", EXIT_UNVERIFIED)
                time.sleep(2.0)
            if frontmost() != APP:
                die("WhatsApp is not frontmost; Return not pressed.", EXIT_UNVERIFIED)
            key(36)
            pk = wa.wait_for(lambda: sent_in_db(t["id"], start, None, True), 20, 0.7)
            results.append({"kind": "file", "message_id": pk, "verified": bool(pk)})
            if not pk:
                die("file send not confirmed in the local database; check WhatsApp, do not resend.",
                    EXIT_UNCONFIRMED)
            if text:
                time.sleep(0.6)

        if text:
            if fpath or t["route"] == "search":
                focus_composer()
                time.sleep(0.3)
                clip_set_text(text)
                shortcut("a")  # select any draft in the message box
                shortcut("v")  # paste over it
            if not wa.wait_for(lambda: compose_ready(text), 4) and not (
                    focus_composer() and wa.wait_for(lambda: compose_ready(text), 4)):
                v = focused_value()
                die("message box text does not match "
                    f"({'unreadable' if v is None else 'different'}); Return not pressed, nothing sent.",
                    EXIT_UNVERIFIED)
            if frontmost() != APP:
                die("WhatsApp is not frontmost; Return not pressed.", EXIT_UNVERIFIED)
            key(36)
            pk = wa.wait_for(lambda: sent_in_db(t["id"], start, text, False), 15, 0.7)
            results.append({"kind": "text", "message_id": pk, "verified": bool(pk)})
            if not pk and t["id"] is not None:
                die("Return pressed but the message is not in the local database yet; check WhatsApp, "
                    "do not resend.", EXIT_UNCONFIRMED)
    finally:
        subprocess.run(["pbcopy"], input=old_clip, timeout=5)
        wa.cleanup()

    out = {"sent": True, **plan, "results": results}
    if a.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        ids = ", ".join(str(r["message_id"]) for r in results if r["message_id"])
        print(f"SENT -> {t['name']} ({'confirmed: ' + ids if ids else 'new chat; not confirmable locally'})")
    return 0


def entry() -> None:
    db = wa.chat_db()
    if os.environ.get("WA_IN_TMUX") != "1" and db.exists() and not wa.can_read(db):
        res = wa.run_in_tmux(Path(__file__).resolve(), sys.argv[1:], timeout=120)
        if res is None:
            die("the WhatsApp database is not readable from this app; grant Full Disk Access "
                "or set WA_TMUX_SOCKET.", EXIT_NO_AX)
        code, out = res
        sys.stdout.write(out)
        if code == 124:
            die("send inside tmux did not finish in 120 s; check WhatsApp before retrying.", EXIT_UNCONFIRMED)
        sys.exit(code)
    sys.exit(main())


if __name__ == "__main__":
    entry()
