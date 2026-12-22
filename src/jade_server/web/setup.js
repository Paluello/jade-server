import { TEXTS } from "./texts.js";

const $ = (selector) => document.querySelector(selector);
const root = document.documentElement;

let lang = navigator.language?.toLowerCase().startsWith("it") ? "it" : "en";
let state = {};
let server = null; // the Jellyfin being connected: {url, name}
let music = null; // the last answer about the folder
let panel = null;
let soulseek = "off"; // off, asking, connecting, connected, slow, unreachable
let lastError = null;
let attempt = 0;

const t = (key, values = {}) =>
  (TEXTS[lang][key] ?? key).replace(/\{(\w+)\}/g, (_, name) => values[name] ?? "");

function element(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
}

const bars = () => {
  const node = element("span", { className: "bars" }, element("i"), element("i"), element("i"));
  node.setAttribute("aria-hidden", "true");
  return node;
};
const waiting = (text) => element("p", { className: "waiting" }, bars(), text);
const check = () => $("#import-mark").cloneNode(true);
const pause = (ms) => new Promise((done) => setTimeout(done, ms));

async function ask(method, path, body) {
  let response;
  try {
    response = await fetch("/setup/api/" + path, {
      method,
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body && JSON.stringify(body),
    });
  } catch {
    throw { code: "offline" };
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw { code: data.error?.code ?? "other" };
  return data;
}

function showError(error) {
  lastError = error;
  const box = $("#error");
  box.hidden = !error;
  if (!error) return;
  const key = error.text ?? `error.${error.code}`;
  box.textContent = t(key in TEXTS.en ? key : "error.other");
  // Under what was just pressed, not at the bottom of the page.
  document.querySelector(`[data-panel="${panel}"]`).append(box);
}

/** Runs `work` with the button busy, and says what went wrong. */
async function busy(button, work) {
  if (button.getAttribute("aria-busy") === "true") return;
  showError(null);
  const mark = bars();
  button.setAttribute("aria-busy", "true");
  button.prepend(mark);
  try {
    return await work();
  } catch (error) {
    if (!error.code) console.error(error);
    showError(error.code ? error : { code: "other" });
  } finally {
    button.removeAttribute("aria-busy");
    mark.remove();
  }
}

const COLOURS = { signin: "jellyfin", starting: "sources" };
const POSITION = { jellyfin: 1, signin: 1, music: 2, sources: 3, starting: 4 };

function show(name) {
  showError(null);
  panel = name;
  root.dataset.step = COLOURS[name] ?? name;
  for (const section of document.querySelectorAll("[data-panel]")) section.hidden = section.dataset.panel !== name;
  const progress = $("#progress");
  progress.hidden = !POSITION[name];
  progress.setAttribute("aria-label", POSITION[name] ? `${POSITION[name]} / 4` : "");
  [...progress.children].forEach((item, i) => item.classList.toggle("on", i < POSITION[name]));
  write();
  scrollTo(0, 0);
  document.querySelector(`[data-panel="${name}"] h1`).focus({ preventScroll: true });
}

/** Every text on the page, again: at each step and when the language changes. */
function write() {
  root.lang = lang;
  document.title = t("page");
  $("#lang").textContent = t("lang");
  for (const node of document.querySelectorAll("[data-t]")) node.textContent = t(node.dataset.t);
  $("#signin-title").textContent = t("signin.title", { name: server?.name ?? "Jellyfin" });
  $("#starting-text").textContent = t(attempt > 40 ? "starting.slow" : "starting.wait");
  writeFound();
  writeMusic();
  writeSources();
  if (lastError) showError(lastError);
}

// ----- 1. Jellyfin -----

let found = null; // null while searching

function writeFound() {
  const box = $("#found");
  if (found === null) return box.replaceChildren(waiting(t("jellyfin.searching")));
  if (!found.length) return box.replaceChildren(element("p", { className: "lead", textContent: t("jellyfin.none") }));
  const rows = element("div", { className: "rows" });
  for (const one of found) {
    const use = element("button", { type: "button", textContent: t("jellyfin.use") });
    use.addEventListener("click", () => signInTo(one));
    const text = t("jellyfin.version", { version: one.version, url: one.url.replace(/^http:\/\//, "") });
    rows.append(
      element("div", { className: "row" },
        element("div", {}, element("h2", { textContent: one.name }), element("p", { className: "note", textContent: text })), use),
    );
  }
  const other = element("button", { type: "button", className: "link", textContent: t("jellyfin.elsewhere") });
  other.addEventListener("click", () => {
    $("#address-form").hidden = false;
    other.hidden = true;
    $("#address-form input").focus();
  });
  other.hidden = !$("#address-form").hidden;
  box.replaceChildren(element("p", { className: "lead", textContent: t("jellyfin.found") }), rows, other);
}

async function search() {
  found = null;
  $("#address-form").hidden = true;
  show("jellyfin");
  try {
    found = (await ask("GET", "jellyfin/search")).servers;
  } catch (error) {
    found = [];
    showError(error);
  }
  $("#address-form").hidden = found.length > 0;
  writeFound();
}

function signInTo(one) {
  server = one;
  show("signin");
  $("#signin-form input").focus({ preventScroll: true });
}

function onSubmit(form, work) {
  $(form).addEventListener("submit", (event) => {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(event.target));
    busy(event.target.querySelector('[type="submit"]'), () => work(values, event.target));
  });
}

onSubmit("#address-form", async ({ url }) => signInTo(await ask("POST", "jellyfin/check", { url })));
$("#search-again").addEventListener("click", search);
document.querySelector('[data-back="jellyfin"]').addEventListener("click", search);

function askForKey(yes) {
  showError(null);
  $("#key-form").hidden = !yes;
  $("#signin-form").hidden = yes;
  $(yes ? "#key-form input" : "#signin-form input").focus();
}
$("#use-key").addEventListener("click", () => askForKey(true));
$("#use-password").addEventListener("click", () => askForKey(false));

onSubmit("#signin-form", async (values, form) => {
  await ask("POST", "jellyfin/sign-in", { url: server.url, ...values });
  form.reset();
  checkMusic();
});
onSubmit("#key-form", async ({ key }, form) => {
  await ask("POST", "jellyfin/key", { url: server.url, key });
  form.reset();
  checkMusic();
});

// ----- 2. Music -----

async function checkMusic() {
  music = null;
  show("music");
  try {
    music = await ask("GET", "music");
  } catch (error) {
    music = { status: "unchecked" };
    showError(error);
  }
  writeMusic();
  if (lastError) showError(lastError);
}

function writeMusic() {
  const title = $("#music-title");
  const report = $("#music-report");
  const actions = $("#music-actions");
  if (!music) {
    title.textContent = t("music.checking.title");
    report.replaceChildren(waiting(t("music.checking")));
    return actions.replaceChildren();
  }
  const { status, inside } = music;
  const songs = (music.songs ?? 0).toLocaleString(lang);
  title.textContent = t(`music.${status}.title`);
  const parts = [];
  if (status === "ok") {
    parts.push(element("div", { className: "row" }, check(),
      element("div", {}, element("h2", { textContent: t("music.songs", { songs }) }),
        element("p", { className: "note", textContent: t("music.ok") }))));
    parts[0].firstChild.hidden = false;
  } else {
    if (status !== "missing") parts.push(element("p", { className: "lead", textContent: t(`music.${status}`, { songs, inside }) }));
    if (["missing", "empty", "different"].includes(status)) parts.push(element("p", { textContent: t("music.fix") }));
    if (status === "too_high") parts.push(element("p", { textContent: t("music.too_high.fix", { inside }) }));
  }
  report.replaceChildren(...parts);
  parts.slice(1).forEach((node) => (node.style.marginTop = "16px"));

  const next = element("button", { type: "button", textContent: t("next") });
  next.addEventListener("click", () => show("sources"));
  const again = element("button", { type: "button", textContent: t("music.again") });
  again.addEventListener("click", checkMusic);
  if (status === "ok" || status === "new") return actions.replaceChildren(next);
  if (status === "missing" || status === "readonly") return actions.replaceChildren(again);
  next.textContent = t("music.anyway");
  next.className = "link";
  actions.replaceChildren(again, next);
}

// ----- 3. Sources -----

let editing = false; // the Soulseek form is open

function writeSources() {
  if (!state.soulseek) return;
  $("#import-text").textContent = t(state.import.mounted ? "import.on" : "import.off");
  $("#import-mark").hidden = !state.import.mounted;
  const { available, account } = state.soulseek;
  const on = soulseek !== "off";
  $("#soulseek-switch").hidden = !available;
  $("#soulseek-switch").checked = on;
  $("#soulseek-text").textContent = !available
    ? t("soulseek.none")
    : on && !editing && account ? t("soulseek.account", { account }) : t("soulseek.off");
  $("#soulseek-form").hidden = !editing;
  $("#formats").hidden = !on;
  const status = $("#soulseek-status");
  if (soulseek === "connecting") status.replaceChildren(waiting(t("soulseek.connecting")));
  else if (soulseek === "connected") {
    const mark = check();
    mark.hidden = false;
    status.replaceChildren(element("p", { className: "waiting" }, mark, t("soulseek.connected")));
  } else if (soulseek === "slow" || soulseek === "unreachable") {
    status.replaceChildren(element("p", { className: "error", textContent: t(`soulseek.${soulseek}`) }));
  } else status.replaceChildren();
}

$("#soulseek-switch").addEventListener("change", async (event) => {
  showError(null);
  attempt++; // a check still running must not write over this
  if (event.target.checked) {
    soulseek = "asking";
    editing = true;
    writeSources();
    return $("#soulseek-form input").focus();
  }
  soulseek = "off";
  editing = false;
  writeSources();
  try {
    await ask("DELETE", "soulseek");
    state.soulseek.account = "";
  } catch (error) {
    showError(error);
  }
});

$("#soulseek-form").addEventListener("input", () => {
  if (["connected", "slow", "unreachable"].includes(soulseek)) {
    soulseek = "asking";
    writeSources();
  }
});

onSubmit("#soulseek-form", async (values) => {
  const mine = ++attempt;
  await ask("POST", "soulseek", values);
  soulseek = "connecting";
  writeSources();
  let status = "connecting";
  for (let i = 0; i < 12 && mine === attempt; i++) {
    await pause(2000);
    status = (await ask("GET", "soulseek")).status;
    if (status === "connected") break;
  }
  if (mine !== attempt) return;
  soulseek = status === "connecting" ? "slow" : status;
  if (soulseek === "connected") {
    editing = false;
    state.soulseek.account = values.username;
  }
  writeSources();
});

$("#finish").addEventListener("click", (event) => {
  if (soulseek === "asking" || soulseek === "connecting") return showError({ code: "unsaved", text: "soulseek.unsaved" });
  busy(event.target, async () => {
    const formats = soulseek === "off" ? null : $('[name="formats"]:checked')?.value ?? null;
    await ask("POST", "finish", { formats, timezone: Intl.DateTimeFormat().resolvedOptions().timeZone });
    await start();
  });
});

// ----- 4. The server starts, then the phone -----

async function start() {
  attempt = 0;
  show("starting");
  for (;;) {
    await pause(1000);
    attempt++;
    write();
    try {
      const health = await (await fetch("/api/v1/health", { cache: "no-store" })).json();
      // The bridge needs a few seconds more: without it there is no code to show.
      if (!health.setup && (health.bridge !== "starting" || attempt > 25)) return location.assign("/pair?new");
    } catch {
      // Between the two servers nobody answers.
    }
  }
}

// ----- beginning -----

onSubmit("#unlock-form", async (values) => {
  await ask("POST", "unlock", values);
  await begin();
});

$("#lang").addEventListener("click", () => {
  lang = lang === "it" ? "en" : "it";
  write();
});

async function begin() {
  state = await ask("GET", "state");
  if (state.mode === "locked" || state.mode === "environment") return show(state.mode);
  const { enabled, available } = state.soulseek;
  soulseek = enabled && available ? "kept" : "off";
  for (const radio of document.querySelectorAll('[name="formats"]')) radio.checked = radio.value === (state.formats ?? "");
  if (state.jellyfin.ready) {
    server = state.jellyfin;
    return checkMusic();
  }
  return search();
}

write();
begin().catch((error) => {
  show("jellyfin");
  found = [];
  $("#address-form").hidden = false;
  writeFound();
  showError(error.code ? error : { code: "other" });
});
