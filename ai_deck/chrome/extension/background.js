// ai-deck Chrome bridge: runs commands that arrive from the local native host.
// It deliberately avoids chrome.debugger, which makes Chrome show a debugging banner.
const HOST = "dev.ai_deck.chrome";
const GROUP_TITLE = "ai-deck";
const INJECT_TIMEOUT_MS = 15000;

let port = null;

function connect() {
  if (port) return;
  port = chrome.runtime.connectNative(HOST);
  port.onMessage.addListener(onRequest);
  port.onDisconnect.addListener(() => {
    void chrome.runtime.lastError;
    port = null;
  });
}

async function onRequest({ id, cmd, args }) {
  let reply;
  try {
    const handler = handlers[cmd];
    if (!handler) throw new Error(`Unknown command: ${cmd}`);
    reply = { id, result: await handler(args || {}) };
  } catch (error) {
    reply = { id, error: String(error?.message || error) };
  }
  port?.postMessage(reply);
}

chrome.runtime.onStartup.addListener(connect);
chrome.runtime.onInstalled.addListener(connect);
chrome.alarms.create("reconnect", { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener(connect);
connect();

// --- Injection -----------------------------------------------------------

// A native dialog the page opened on its own blocks injection until a person closes it.
async function inject(tabId, func, args = [], world = "ISOLATED", frame = null) {
  let timer;
  const blocked = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error("The page is not responding; it may be showing a dialog")), INJECT_TIMEOUT_MS);
  });
  try {
    const target = frame ? { tabId, frameIds: [await findFrame(tabId, frame)] } : { tabId };
    const run = chrome.scripting.executeScript({ target, func, args, world });
    const [result] = await Promise.race([run, blocked]);
    return result?.result;
  } finally {
    clearTimeout(timer);
  }
}

// Finds the frame whose URL contains `frame` (a substring), so sites that render inside an iframe can be driven.
async function findFrame(tabId, frame) {
  const found = await chrome.scripting.executeScript({ target: { tabId, allFrames: true }, func: () => location.href });
  const match = found.find((item) => item.frameId !== 0 && String(item.result).includes(frame))
    ?? found.find((item) => String(item.result).includes(frame));
  if (!match) throw new Error(`No frame whose URL contains "${frame}"; frames: ${found.map((item) => item.result).join(", ")}`);
  return match.frameId;
}

// --- Page scripts --------------------------------------------------------

function pageSnapshot(limit) {
  const state = (window.__aiDeck ??= { refs: new Map(), next: 1 });
  state.refs.clear();
  const selector = "a[href],button,input,select,textarea,summary,[role],[onclick],[contenteditable=true],[tabindex]";
  const lines = [];
  for (const el of document.querySelectorAll(selector)) {
    if (lines.length >= limit) break;
    const rect = el.getBoundingClientRect();
    const style = getComputedStyle(el);
    if (!rect.width || !rect.height || style.visibility === "hidden" || style.display === "none") continue;
    const ref = `ref_${state.next++}`;
    state.refs.set(ref, el);
    const value = el.type === "password" ? "" : el.value;
    const name = (el.getAttribute("aria-label") || el.innerText || el.placeholder || value || el.title || el.alt || "")
      .trim().replace(/\s+/g, " ").slice(0, 80);
    const role = el.getAttribute("role") || el.tagName.toLowerCase();
    const type = el.type ? ` type=${el.type}` : "";
    lines.push(`${ref} ${role}${type} "${name}" @${Math.round(rect.x + rect.width / 2)},${Math.round(rect.y + rect.height / 2)}`);
  }
  return { title: document.title, url: location.href, elements: lines.join("\n"), count: lines.length };
}

function pageText(maxChars) {
  return { title: document.title, url: location.href, text: (document.body?.innerText || "").slice(0, maxChars) };
}

function pageClick(ref, x, y, double) {
  let target;
  if (ref) {
    target = window.__aiDeck?.refs.get(ref);
    if (!target?.isConnected) return { error: `${ref} is no longer on the page; call snapshot again` };
    target.scrollIntoView({ block: "center", inline: "center", behavior: "instant" });
    const rect = target.getBoundingClientRect();
    x = rect.x + rect.width / 2;
    y = rect.y + rect.height / 2;
    // An overlay on top of the ref receives the event, as it would for a real click.
    const top = document.elementFromPoint(x, y);
    if (top && (target.contains(top) || top.contains(target))) target = top;
  } else {
    target = document.elementFromPoint(x, y);
    if (!target) return { error: `Nothing at ${x},${y}` };
  }
  const init = { bubbles: true, cancelable: true, composed: true, view: window, clientX: x, clientY: y, button: 0 };
  const fire = (Type, type, buttons, detail = 1) => target.dispatchEvent(new Type(type, { ...init, buttons, detail }));
  const once = (detail) => {
    fire(PointerEvent, "pointerdown", 1, detail);
    fire(MouseEvent, "mousedown", 1, detail);
    target.closest("input,textarea,select,button,a,[contenteditable=true],[tabindex]")?.focus();
    fire(PointerEvent, "pointerup", 0, detail);
    fire(MouseEvent, "mouseup", 0, detail);
    target.click();
  };
  once(1);
  if (double) {
    once(2);
    fire(MouseEvent, "dblclick", 0, 2);
  }
  return { clicked: { x, y }, element: target.tagName.toLowerCase() };
}

function pageType(ref, text) {
  let el = document.activeElement;
  if (ref) {
    el = window.__aiDeck?.refs.get(ref);
    if (!el?.isConnected) return { error: `${ref} is no longer on the page; call snapshot again` };
    el.scrollIntoView({ block: "center", behavior: "instant" });
    el.focus();
  }
  if (!el || el === document.body) return { error: "No element has focus; pass ref" };
  const isField = el.tagName === "INPUT" || el.tagName === "TEXTAREA";
  const before = isField ? el.value : el.textContent;
  document.execCommand("insertText", false, text);
  if ((isField ? el.value : el.textContent) === before && text) {
    if (isField) {
      const proto = el.tagName === "INPUT" ? HTMLInputElement.prototype : HTMLTextAreaElement.prototype;
      const start = el.selectionStart ?? el.value.length;
      const end = el.selectionEnd ?? el.value.length;
      Object.getOwnPropertyDescriptor(proto, "value").set.call(el, el.value.slice(0, start) + text + el.value.slice(end));
    } else {
      el.textContent += text;
    }
    el.dispatchEvent(new InputEvent("input", { bubbles: true, composed: true, data: text, inputType: "insertText" }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
  }
  return { typed: text.length };
}

function pageKey(combo) {
  const parts = combo.split("+").map((part) => part.trim());
  const name = parts.pop();
  const held = new Set(parts.map((part) => part.toLowerCase()));
  const ALIASES = { enter: "Enter", return: "Enter", tab: "Tab", escape: "Escape", esc: "Escape", backspace: "Backspace",
    delete: "Delete", space: " ", home: "Home", end: "End", pageup: "PageUp", pagedown: "PageDown",
    up: "ArrowUp", down: "ArrowDown", left: "ArrowLeft", right: "ArrowRight" };
  const key = ALIASES[name.toLowerCase()] ?? name;
  const mods = { ctrlKey: held.has("ctrl") || held.has("control"), metaKey: held.has("cmd") || held.has("meta") || held.has("command"),
    shiftKey: held.has("shift"), altKey: held.has("alt") || held.has("option") };
  const el = document.activeElement || document.body;
  const init = { key, bubbles: true, cancelable: true, composed: true, ...mods };
  const proceed = el.dispatchEvent(new KeyboardEvent("keydown", init));
  if (proceed) {
    const shortcut = mods.ctrlKey || mods.metaKey;
    if (shortcut) {
      const command = { a: "selectAll", c: "copy", x: "cut", v: "paste", z: "undo" }[key.toLowerCase()];
      if (command) document.execCommand(command);
    } else if (key === "Enter") {
      if (el.tagName === "TEXTAREA" || el.isContentEditable) document.execCommand("insertLineBreak");
      else if (el.tagName === "INPUT") el.form?.requestSubmit();
      else el.click?.();
    } else if (key === "Tab") {
      const items = [...document.querySelectorAll("a[href],button,input,select,textarea,[tabindex]")]
        .filter((item) => item.tabIndex >= 0 && !item.disabled && item.getClientRects().length);
      const step = mods.shiftKey ? -1 : 1;
      items[(items.indexOf(el) + step + items.length) % items.length]?.focus();
    } else if (key === "Backspace") {
      document.execCommand("delete");
    } else if (key === "Delete") {
      document.execCommand("forwardDelete");
    } else if (key.length === 1) {
      el.dispatchEvent(new KeyboardEvent("keypress", init));
      document.execCommand("insertText", false, key);
    }
  }
  document.activeElement?.dispatchEvent(new KeyboardEvent("keyup", init));
  return { pressed: combo };
}

function pageScroll(x, y, dx, dy) {
  let el = document.elementFromPoint(x, y);
  while (el && el !== document.documentElement) {
    const { overflowY, overflowX } = getComputedStyle(el);
    const scrollsY = dy && /auto|scroll/.test(overflowY) && el.scrollHeight > el.clientHeight;
    const scrollsX = dx && /auto|scroll/.test(overflowX) && el.scrollWidth > el.clientWidth;
    if (scrollsY || scrollsX) {
      el.scrollBy({ left: dx, top: dy, behavior: "instant" });
      return { scrolled: { delta_x: dx, delta_y: dy } };
    }
    el = el.parentElement;
  }
  window.scrollBy({ left: dx, top: dy, behavior: "instant" });
  return { scrolled: { delta_x: dx, delta_y: dy } };
}

function pageHistory(direction) {
  history[direction]();
}

function pageViewport() {
  return { width: innerWidth, height: innerHeight };
}

// Runs in the page's own world. Dialogs are declined so they cannot freeze the tab.
function pageArmDialogs() {
  if (window.__aiDeckDialogs) return;
  window.__aiDeckDialogs = [];
  const record = (type, value) => (message) => {
    window.__aiDeckDialogs.push(`${type}: ${message}`);
    return value;
  };
  window.alert = record("alert", undefined);
  window.confirm = record("confirm", false);
  window.prompt = record("prompt", null);
}

function pageTakeDialogs() {
  return (window.__aiDeckDialogs || []).splice(0);
}

async function pageEvaluate(expression) {
  try {
    const value = await (0, eval)(expression);
    return { value: value === undefined ? null : JSON.parse(JSON.stringify(value)) };
  } catch (error) {
    return { error: String(error?.message || error) };
  }
}

// --- Page action wrapper -------------------------------------------------

const NAVIGATED = /frame|channel|context|back\/forward|removed|navigat/i;

async function act(tabId, func, args, frame = null) {
  await inject(tabId, pageArmDialogs, [], "MAIN", frame);
  let result;
  try {
    result = await inject(tabId, func, args, "ISOLATED", frame);
  } catch (error) {
    if (!NAVIGATED.test(String(error?.message))) throw error;
    return { navigated: true };
  }
  if (result?.error) throw new Error(result.error);
  const dialogs = await inject(tabId, pageTakeDialogs, [], "MAIN", frame).catch(() => []);
  return dialogs?.length ? { ...result, dismissed_dialogs: dialogs } : result;
}

// --- Agent window --------------------------------------------------------

// Agent tabs get their own unfocused window so they can be active, and therefore
// capturable, without changing what the user is looking at.
async function agentState() {
  const { windowId, groupId } = await chrome.storage.session.get(["windowId", "groupId"]);
  try {
    if (windowId === undefined) return {};
    await chrome.windows.get(windowId);
  } catch {
    return {};
  }
  try {
    if (groupId === undefined) return { windowId };
    await chrome.tabGroups.get(groupId);
    return { windowId, groupId };
  } catch {
    return { windowId };
  }
}

async function openAgentTab(url) {
  const { windowId, groupId } = await agentState();
  let tab;
  let targetWindow = windowId;
  if (windowId === undefined) {
    const created = await chrome.windows.create({ focused: false, state: "normal", url });
    targetWindow = created.id;
    tab = created.tabs[0];
    await chrome.storage.session.set({ windowId: targetWindow });
  } else {
    tab = await chrome.tabs.create({ windowId, active: true, url });
  }
  const grouped = await chrome.tabs.group({ tabIds: [tab.id], groupId, ...(groupId === undefined ? { createProperties: { windowId: targetWindow } } : {}) });
  if (groupId === undefined) {
    await chrome.tabGroups.update(grouped, { title: GROUP_TITLE, color: "blue" });
    await chrome.storage.session.set({ groupId: grouped });
  }
  return tab;
}

function tabInfo(tab) {
  return { tabId: tab.id, title: tab.title, url: tab.url, active: tab.active, status: tab.status };
}

function normalizeUrl(url) {
  return /^[a-z][a-z0-9+.-]*:/i.test(url) ? url : `https://${url}`;
}

function waitForLoad(tabId, timeoutMs = 20000) {
  return new Promise((resolve) => {
    let timer;
    const finish = (timedOut) => {
      clearTimeout(timer);
      chrome.tabs.onUpdated.removeListener(listener);
      resolve(timedOut);
    };
    const listener = (id, change) => {
      if (id === tabId && change.status === "complete") finish(false);
    };
    timer = setTimeout(() => finish(true), timeoutMs);
    chrome.tabs.onUpdated.addListener(listener);
  });
}

// A new tab reports events for its initial blank page, so its real load is polled.
async function waitForNewTab(tabId, timeoutMs = 20000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const tab = await chrome.tabs.get(tabId);
    if (tab.status === "complete" && tab.url && tab.url !== "about:blank") return false;
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  return true;
}

// --- Screenshot ----------------------------------------------------------

async function captureWindow(windowId, quality) {
  try {
    return await chrome.tabs.captureVisibleTab(windowId, { format: "jpeg", quality });
  } catch (error) {
    if (!/MAX_CAPTURE/.test(String(error?.message))) throw error;
    await new Promise((resolve) => setTimeout(resolve, 600));
    return chrome.tabs.captureVisibleTab(windowId, { format: "jpeg", quality });
  }
}

function toBase64(bytes) {
  let binary = "";
  for (let start = 0; start < bytes.length; start += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(start, start + 0x8000));
  }
  return btoa(binary);
}

// --- Commands ------------------------------------------------------------

const handlers = {
  async status() {
    let { instanceId } = await chrome.storage.local.get("instanceId");
    if (!instanceId) {
      instanceId = crypto.randomUUID();
      await chrome.storage.local.set({ instanceId });
    }
    const { email } = await chrome.identity.getProfileUserInfo({ accountStatus: "ANY" });
    return { version: chrome.runtime.getManifest().version, instance_id: instanceId, email: email || null };
  },

  async has_tab({ tabId }) {
    try {
      await chrome.tabs.get(tabId);
      return { found: true };
    } catch {
      return { found: false };
    }
  },

  async reload() {
    setTimeout(() => chrome.runtime.reload(), 100);
    return { reloading: true };
  },

  async tabs_list({ all = false }) {
    const { groupId } = await agentState();
    if (!all && groupId === undefined) return { tabs: [] };
    const tabs = await chrome.tabs.query(all ? {} : { groupId });
    return { tabs: tabs.map(tabInfo) };
  },

  async tab_create({ url }) {
    const tab = await openAgentTab(url ? normalizeUrl(url) : undefined);
    const timed_out = url ? await waitForNewTab(tab.id) : false;
    return { ...tabInfo(await chrome.tabs.get(tab.id)), timed_out };
  },

  async tab_close({ tabId }) {
    await chrome.tabs.remove(tabId);
    return { closed: tabId };
  },

  async navigate({ tabId, url }) {
    const loaded = waitForLoad(tabId);
    // tabs.goBack skips entries the user never interacted with, so history is driven from the page.
    if (url === "back" || url === "forward") await inject(tabId, pageHistory, [url]);
    else await chrome.tabs.update(tabId, { url: normalizeUrl(url) });
    const timed_out = await loaded;
    return { ...tabInfo(await chrome.tabs.get(tabId)), timed_out };
  },

  read_text: ({ tabId, max_chars = 50000, frame }) => inject(tabId, pageText, [max_chars], "ISOLATED", frame),

  snapshot: ({ tabId, limit = 400, frame }) => inject(tabId, pageSnapshot, [limit], "ISOLATED", frame),

  async screenshot({ tabId, quality = 70 }) {
    const tab = await chrome.tabs.get(tabId);
    const { windowId } = await agentState();
    if (!tab.active) {
      if (tab.windowId !== windowId) throw new Error("This tab is not visible in the user's window, so it cannot be captured");
      await chrome.tabs.update(tabId, { active: true });
    }
    const view = await inject(tabId, pageViewport);
    const shot = await (await fetch(await captureWindow(tab.windowId, quality))).blob();
    // The capture is in device pixels; scale it so image pixels equal click coordinates.
    const bitmap = await createImageBitmap(shot);
    const canvas = new OffscreenCanvas(view.width, view.height);
    canvas.getContext("2d").drawImage(bitmap, 0, 0, view.width, view.height);
    const scaled = await canvas.convertToBlob({ type: "image/jpeg", quality: quality / 100 });
    return { data: toBase64(new Uint8Array(await scaled.arrayBuffer())), ...view };
  },

  async click({ tabId, ref, x, y, double = false, frame }) {
    if (!ref && (typeof x !== "number" || typeof y !== "number")) throw new Error("Pass ref, or both x and y");
    return act(tabId, pageClick, [ref ?? null, x ?? null, y ?? null, double], frame);
  },

  type_text: ({ tabId, text, ref, frame }) => act(tabId, pageType, [ref ?? null, text], frame),

  press_key: ({ tabId, key, frame }) => act(tabId, pageKey, [key], frame),

  scroll: ({ tabId, delta_y = 600, delta_x = 0, x = 200, y = 200, frame }) => act(tabId, pageScroll, [x, y, delta_x, delta_y], frame),

  async evaluate({ tabId, expression, frame }) {
    await inject(tabId, pageArmDialogs, [], "MAIN", frame);
    const result = await inject(tabId, pageEvaluate, [expression], "MAIN", frame);
    if (result?.error) throw new Error(result.error);
    const dialogs = await inject(tabId, pageTakeDialogs, [], "MAIN", frame).catch(() => []);
    return dialogs?.length ? { ...result, dismissed_dialogs: dialogs } : result;
  },
};
