// Liner Notes frontend: vanilla JS + Chart.js, no build step. Pure helpers (escaping, Markdown, reading return
// URLs) live in lib.js, where tests/frontend can run them in Node.
//
// How the page talks to the server (see backend/sessions.py and backend/middleware.py):
// * Who you are lives in an HttpOnly session cookie that scripts can't read. Nothing secret is kept in
//   localStorage, so even an injected script couldn't walk off with a login.
// * Every request carries `X-Requested-With: LinerNotes`. The server refuses changes without it, and a page on
//   another site can't add it: that stops cross-site request forgery.
// * Everything put on the page goes through esc() or md(). Song and artist names come from uploaded files and
//   chat replies from Claude, so none of it is trusted as HTML.
"use strict";

const { esc, md, spotifyErrorMessage, resetTokenFrom } = window.LinerNotes;
const $ = (sel, root = document) => root.querySelector(sel);
const fmt = (n) => Number(n).toLocaleString();
const MIN_PASSWORD = 8;  // security.MIN_PASSWORD_LENGTH. The server enforces it; this only warns sooner.

// Whoever is logged in, as /api/me describes them ({name, email, is_guest, is_demo, share_code, ...}), or null.
let me = null;
// Bumped whenever the person behind the page changes (log in, log out, a new guest, delete). Cached answers, the
// chat and requests still in flight belong to the old number, so nothing from one session shows up in the next.
let sessionGen = 0;
let bootedGen = -1;  // the sessionGen the app shell (header, filters, nav) was last built for
let charts = [];

function toast(msg, persistent = false) {
  const t = $("#toast");
  t.textContent = msg; t.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = persistent ? null : setTimeout(() => (t.hidden = true), 3200);
}

// ---------- Talking to the server ----------
// GET responses are cached per session + URL (filters are in the URL), so revisiting a tab is instant.
// Any write (upload, save, delete, tag) clears the cache, since it can change what the stats say.
const cache = new Map();

function api(path, opts = {}) {
  const method = (opts.method || "GET").toUpperCase();
  if (method !== "GET") { cache.clear(); return fetchApi(path, opts); }
  const k = `${sessionGen}|${path}`;
  if (!cache.has(k)) cache.set(k, fetchApi(path, opts).catch((e) => { cache.delete(k); throw e; }));
  return cache.get(k);
}

class ApiError extends Error {
  constructor(message, status) { super(message); this.name = "ApiError"; this.status = status; }
}

async function fetchApi(path, { probe = false, headers = {}, ...init } = {}) {
  const gen = sessionGen;
  let res;
  try {
    res = await fetch(path, { ...init, credentials: "same-origin",
                              headers: { "X-Requested-With": "LinerNotes", ...headers } });
  } catch {
    throw new ApiError("Couldn't reach Liner Notes. Check your connection and try again.", 0);
  }
  return readApiResponse(res, gen, probe);
}

async function readApiResponse(res, gen, probe = false) {
  // The session ended on the server (it expired, or was ended from another device). Callers that expect a 401
  // pass `probe: true` and handle it themselves.
  if (res.status === 401 && me && gen === sessionGen && !probe) {
    leaveSession("Your session has ended. Please log in again.");
    throw new ApiError("Your session has ended.", 401);
  }
  if (!res.ok) {
    let detail = res.statusText || `Something went wrong (${res.status}).`;
    try { const body = await res.json(); if (typeof body.detail === "string") detail = body.detail; } catch {}
    throw new ApiError(detail, res.status);
  }
  return (res.headers.get("content-type") || "").includes("json") ? res.json() : res.text();
}

// The From / To / Genre filters as a query string, for the pages whose numbers follow them.
function filterQuery() {
  const p = new URLSearchParams();
  for (const [id, name] of [["f-start", "start"], ["f-end", "end"], ["f-genre", "genre"]]) {
    const v = $("#" + id).value; if (v) p.set(name, v);
  }
  return p.toString();
}
const stat = (name, extra = "") => api(`/api/stats/${name}?${filterQuery()}${extra}`);

// ---------- Charts ----------
function css(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
const palette = () => ["--c1", "--c2", "--c3", "--c4", "--c5", "--c6"].map(css);

// Every chart goes through here, so it picks up the theme and is destroyed when the page changes.
function chart(canvas, config) {
  Chart.defaults.font.family = "JetBrains Mono, monospace";
  Chart.defaults.color = css("--ink-2");
  Chart.defaults.borderColor = css("--rule");
  const c = new Chart(canvas, config);
  charts.push(c);
  return c;
}

// Follow a redirect the server handed us, but only to this site or an https page (Spotify's login).
function leaveTo(url) {
  const u = new URL(url, location.href);
  if (u.origin !== location.origin && u.protocol !== "https:") throw new Error("Unexpected redirect.");
  location.assign(u.href);
}

// A page to come back to once Spotify sends the browser back (it always returns to /home).
const AFTER_SPOTIFY = "linernotes.afterSpotify";

// "Connect Spotify": the server sets up a single-use login and sends us to Spotify (in test mode, straight back).
async function connectSpotify(btn, report = toast) {
  btn.disabled = true;
  try { leaveTo((await api("/api/spotify/start", { method: "POST" })).url); }
  catch (e) { report(e.message); btn.disabled = false; }
}

// "Data as of": how fresh the numbers are, so nobody has to re-upload just to find out.
function ago(iso) {
  const mins = Math.round((Date.now() - new Date(iso)) / 60000);
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins} min ago`;
  if (mins < 24 * 60) return `${Math.round(mins / 60)} h ago`;
  return new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
}

function dataAsOfText(d) {
  if (!d) return "";
  const parts = [];
  if (d.history_until) {
    parts.push(`Uploaded history through ${new Date(d.history_until).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" })}`);
  }
  if (d.spotify_synced) {
    parts.push(`Spotify synced ${ago(d.spotify_synced)}${d.spotify_auto_sync ? " (syncs on its own)" : " (reconnect Spotify to keep it syncing)"}`);
  }
  return parts.length ? `Data as of: ${parts.join(" · ")}` : "";
}

function fillDataAsOf() {
  const el = $("#data-asof");
  if (!el) return;
  const text = dataAsOfText(me && me.data_as_of);
  el.textContent = text;
  el.hidden = !text;
}

// ---------- Sessions ----------
// Call whenever the person behind the page changes. `next` is the new /api/me summary, or null for logged out.
function switchSession(next) {
  me = next;
  sessionGen++;
  cache.clear();
  bootedGen = -1;
  resetChat();
  refreshCorner();
}

// Re-read who's logged in. A 401 means the session is gone; any other failure keeps what we had.
async function refreshMe() {
  try { me = await fetchApi("/api/me", { probe: true }); }
  catch (e) { if (e.status === 401 && me) switchSession(null); }
  return me;
}

// The profile's data changed (an upload, a reset): cached answers are stale and the filters need rebuilding.
async function dataChanged() {
  cache.clear();
  bootedGen = -1;
  await refreshMe();
  refreshCorner();
}

async function logout() {
  try { await fetchApi("/api/auth/logout", { method: "POST", probe: true }); }
  catch (e) { toast(e.message); return; }  // the server still has the session: say so rather than pretend
  leaveSession("Logged out.");
}

// The session is over (logged out, deleted, or ended by the server): back to the landing page.
function leaveSession(msg) {
  switchSession(null);
  history.pushState(null, "", "/");
  showLanding();
  toast(msg);
}

// Versions of this page before sessions kept a "profile key" in localStorage and sent it with every request.
// Trade it for a session once, then remove it and everything else those versions stored, so no credential is
// left where scripts can read it. If the server can't be reached right now, keep it and try on the next visit.
const LEGACY_STORES = ["linernotes.key", "linernotes.account", "linernotes.demo", "linernotes.friend"];

async function migrateLegacyKey() {
  let key;
  try { key = localStorage.getItem("linernotes.key"); } catch { return; }  // storage blocked: nothing saved
  if (key) {
    try {
      await fetchApi("/api/auth/legacy", { method: "POST", probe: true, headers: { "Content-Type": "application/json" },
                                           body: JSON.stringify({ key }) });
    } catch (e) {
      if (!e.status || e.status === 429 || e.status >= 500) return;
      toast("Your saved login from an older version of Liner Notes isn't valid anymore. Please log in again.");
    }
  }
  try { for (const k of LEGACY_STORES) localStorage.removeItem(k); } catch {}
}

// ---------- Upload / landing ----------

const UPLOAD_TIMEOUT_MS = 5 * 60 * 1000;
let uploadActive = false;

// Only this endpoint needs XHR: fetch does not expose browser upload progress.
function sendUpload(form, progress, gen) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    const networkError = () => reject(new ApiError("Couldn't reach Liner Notes. Check your connection and try again.", 0));
    let lastReport = -Infinity;
    xhr.upload.addEventListener("progress", (e) => {
      const now = performance.now();
      if (e.lengthComputable && e.total > 0 && now - lastReport >= 500) {
        lastReport = now;
        progress(`Uploading ${Math.min(100, Math.floor(100 * e.loaded / e.total))}%…`);
      }
    });
    xhr.upload.addEventListener("load", () => progress("Reading your history…"));
    xhr.addEventListener("error", networkError);
    xhr.addEventListener("abort", networkError);
    xhr.addEventListener("timeout", () => reject(new ApiError(
      "The upload timed out. It may still finish on the server. Check your history before trying again.", 0)));
    xhr.addEventListener("load", () => {
      if (!xhr.status) { networkError(); return; }
      const res = new Response([204, 205, 304].includes(xhr.status) ? null : xhr.responseText, { status: xhr.status, statusText: xhr.statusText,
        headers: { "Content-Type": xhr.getResponseHeader("Content-Type") || "" } });
      resolve(readApiResponse(res, gen));
    });
    xhr.open("POST", "/api/upload");
    xhr.timeout = UPLOAD_TIMEOUT_MS;
    xhr.setRequestHeader("X-Requested-With", "LinerNotes");
    xhr.send(form);
  });
}

// Used by the landing page, the import page and "Upload" on the You tab.
async function upload(files, name) {
  if (uploadActive) {
    toast("An upload is already in progress.", true);
    return false;
  }
  const fd = new FormData();
  for (const f of files) fd.append("files", f);
  fd.append("name", name || "Listener");
  uploadActive = true;
  const gen = sessionGen;
  const st = $("#upload-status");
  let busyToast = null;
  const update = (message, transient = false) => {
    if (st) st.textContent = message;
    if (!transient || !st?.getClientRects().length) {
      toast(message, transient);
      busyToast = transient ? message : null;
    }
  };
  cache.clear();
  try {
    update("Uploading…", true);
    const r = await sendUpload(fd, (message) => { if (gen === sessionGen) update(message, true); }, gen);
    if (gen !== sessionGen) return false;
    // Without a login, a first upload starts a guest profile with its own session. Otherwise it merged into yours.
    if (r.new_profile) switchSession(await fetchApi("/api/me", { probe: true }).catch(() => null));
    else await dataChanged();
    const dupes = r.plays_parsed - r.plays_added;
    const skipped = (r.skipped_files || []).length ? ` Skipped ${r.skipped_files.length} file(s) that weren't history: ${r.skipped_files.slice(0, 3).join(", ")}.` : "";
    toast(`Added ${fmt(r.plays_added)} new plays${dupes > 0 ? ` (${fmt(dupes)} were already in)` : ""} and ${fmt(r.playlist_tracks)} playlist tracks.${skipped}`);
    if (st) st.textContent = "";
    start();
    return true;
  } catch (e) {
    if (gen === sessionGen) update(e.message);
    return false;
  } finally {
    uploadActive = false;
    const t = $("#toast");
    if (!toast.timer && (t.textContent === busyToast || t.textContent === "An upload is already in progress.")) t.hidden = true;
  }
}

function initLanding() {
  // Logged out, Connect Spotify doubles as sign-up and log-in: the server finds or makes the account.
  const spotifyLogin = (ev) => connectSpotify(ev.currentTarget);
  $("#start-spotify").addEventListener("click", spotifyLogin);
  $("#auth-spotify").addEventListener("click", spotifyLogin);
  // Logged out: upload as a guest. The session holds the profile; signing up later saves it to an account.
  $("#start-upload").addEventListener("click", () => $("#guest-files").click());
  $("#guest-files").addEventListener("change", (ev) => {
    const files = [...ev.target.files]; ev.target.value = "";
    if (files.length) upload(files).then((ok) => { if (ok && me?.is_guest) toast("You're in as a guest. Create an account to save your stats."); });
  });
  // Account buttons: the landing corner, the demo's Sign up, and the logged-in corner.
  $("#login-btn").addEventListener("click", () => openAuth("login"));
  $("#landing-signup-btn").addEventListener("click", () => openAuth("signup"));
  $("#signup-btn").addEventListener("click", () => openAuth("signup"));
  $("#open-notes-btn").addEventListener("click", () => start());
  // Guests get a chance to save their stats first. "Lose export" logs out and goes home; Esc or clicking outside just closes.
  const guestOut = $("#guest-out");
  $("#logout-btn").addEventListener("click", () => (me?.is_guest ? guestOut.showModal() : logout()));
  $("#guest-out-x").addEventListener("click", () => { guestOut.close(); logout(); });
  $("#guest-out-signup").addEventListener("click", () => { guestOut.close(); openAuth("signup"); });
  guestOut.addEventListener("click", (e) => {
    const r = guestOut.getBoundingClientRect();
    if (e.target === guestOut && (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)) guestOut.close();
  });
  initAuth();
  initImport();
  initSpotify();
}

function showLanding() {
  $("#app").hidden = true; $("#landing").hidden = false;
  document.title = "Liner Notes";
  refreshCorner();
}

// Coming back to the page from elsewhere: a password-reset link (/#reset=<token>), or Spotify's login
// (/home?spotify=connected, /?spotify_error=<code>). The URL is cleaned at once, so a reset token doesn't linger
// in the address bar or history, and a reload doesn't repeat the message.
function readReturnParams() {
  const q = new URLSearchParams(location.search);
  resetToken = resetTokenFrom(location.hash, location.search);
  const spotifyError = q.get("spotify_error"), spotifyOk = q.get("spotify") === "connected";
  const back = sessionStorage.getItem(AFTER_SPOTIFY);
  if (q.has("spotify") || spotifyError !== null) sessionStorage.removeItem(AFTER_SPOTIFY);
  const returning = spotifyOk && isAppPath(back);
  if (q.has("reset") || /reset=/.test(location.hash) || q.has("spotify") || spotifyError !== null) {
    history.replaceState(null, "", returning ? back : location.pathname);
  }
  if (spotifyError !== null) toast(spotifyErrorMessage(spotifyError));
  else if (returning) toast("Spotify refreshed. Your latest plays are in.");
  else if (spotifyOk) toast("Spotify connected. Here's your first look.");
  if (resetToken) openAuth("reset");
}

// ---------- Accounts ----------
const AUTH_MODES = {
  signup: { title: "Create your account", submit: "Sign up", path: "/api/auth/signup", pw: "Password", ac: "new-password" },
  login: { title: "Log in", submit: "Log in", path: "/api/auth/login", pw: "Password", ac: "current-password" },
  forgot: { title: "Forgot your password?", submit: "Send reset link", path: "/api/auth/forgot" },
  reset: { title: "Choose a new password", submit: "Save password", path: "/api/auth/reset", pw: "New password", ac: "new-password" },
};
let authMode = "signup";
let resetToken = null;

function whoText() {
  if (me.is_demo) return "Exploring the demo";
  if (me.is_guest) return "Browsing as a guest";
  return me.email ? `Logged in as ${me.email}` : `Logged in with Spotify as ${me.name}`;
}

function refreshCorner() {
  const signedIn = !!me;
  $("#corner-account").hidden = !signedIn;
  $(".corner-auth:not(#corner-account)").hidden = signedIn;
  $("#home-public").hidden = signedIn;
  $("#home-import").hidden = !signedIn;
  if (signedIn) $("#import-who").textContent = whoText();
  refreshSpotifyCard();
}

// Home card copy follows what's done: nothing yet = "first look"; history in = "unlock"; connected = a green check.
function refreshSpotifyCard() {
  const connected = !!(me && (me.spotify || me.spotify_login)), extended = !!me?.extended;
  $("#sp-first-look").hidden = connected || extended;
  $("#sp-unlock").hidden = connected || !extended;
  $("#sp-done").hidden = !connected;
  $("#spotify-connect").hidden = connected;
  $(".quick-setup").classList.toggle("done", connected);
  setDropLocked(!!me && extended);
}

function setDropLocked(on) {
  const drop = $("#drop");
  drop.classList.toggle("locked", on);
  drop.classList.remove("dismissed");
  $(".drop-title", drop).innerHTML = on ? '<span class="check" aria-hidden="true">✓</span> Extended history uploaded' : "Drop your Spotify export here";
  $(".drop-sub", drop).textContent = on ? "Hover to reset and upload again" : "the .zip, or the JSON files inside it";
  $("#upload-form button[type=submit]").disabled = on;
}

// Quick setup: connect Spotify. The server sends us to Spotify's login and back to /home.
async function initSpotify() {
  const btn = $("#spotify-connect"), st = $("#spotify-status");
  btn.addEventListener("click", () => { st.textContent = "Opening Spotify…"; connectSpotify(btn, (m) => (st.textContent = m)); });
  try {
    const sp = await api("/api/spotify/status");
    if (!sp.configured) { btn.disabled = true; st.textContent = "Spotify isn't set up on this server yet."; }
    else if (sp.fake) { btn.textContent = "Connect Spotify (sample data)"; st.textContent = "Test mode: uses made-up Spotify data, no login."; }
  } catch {}
}

// Import page drop zone (logged in only).
function initImport() {
  const drop = $("#drop"), input = $("#files");
  let picked = [];
  // Files dropped on a locked box (history already in) still upload: they merge in and repeated plays are skipped.
  // Dropping used to be ignored there without a word, which looked like the upload never ran.
  const ready = () => {
    if (drop.classList.contains("locked")) setDropLocked(false);
    drop.querySelector("strong").textContent = `${picked.length} file(s) ready`;
    $("#upload-status").textContent = me?.extended ? "New plays get added to your history; ones already in are skipped." : "";
  };
  input.addEventListener("change", () => { picked = [...input.files]; ready(); });
  ["dragover", "dragenter"].forEach((e) => drop.addEventListener(e, (ev) => { ev.preventDefault(); drop.classList.add("over"); }));
  ["dragleave", "drop"].forEach((e) => drop.addEventListener(e, () => drop.classList.remove("over")));
  drop.addEventListener("drop", (ev) => { ev.preventDefault(); picked = [...ev.dataTransfer.files]; if (picked.length) ready(); });
  // Locked (extended history already in): clicking doesn't open the file picker; Reset clears it, Cancel hides the offer.
  drop.addEventListener("click", (ev) => { if (drop.classList.contains("locked")) ev.preventDefault(); });
  drop.addEventListener("mouseleave", () => drop.classList.remove("dismissed"));
  $("#drop-cancel").addEventListener("click", (ev) => { ev.preventDefault(); drop.classList.add("dismissed"); ev.currentTarget.blur(); });
  $("#drop-reset").addEventListener("click", async (ev) => {
    ev.preventDefault();
    const b = ev.currentTarget; b.disabled = true;
    try {
      await api("/api/me/reset", { method: "POST" });
      await dataChanged();
      toast("History cleared. Upload your export again.");
    } catch (e) { toast(e.message); }
    b.disabled = false;
  });
  $("#upload-form").addEventListener("submit", (ev) => {
    ev.preventDefault();
    if (!picked.length) { $("#upload-status").textContent = "Pick your export first."; return; }
    upload(picked);
  });
}

function setAuthMode(mode) {
  authMode = mode;
  const m = AUTH_MODES[mode], pw = $("#auth-form").password;
  $("#auth-title").textContent = m.title;
  $("#auth-submit").textContent = m.submit;
  $("#auth-error").textContent = "";
  $("#auth-submit").disabled = false;
  if (m.pw) { $("#pw-label").textContent = m.pw; pw.autocomplete = m.ac; }
  // A new password has to meet the policy; logging in takes whatever the account was made with.
  if (m.ac === "new-password") pw.minLength = MIN_PASSWORD; else pw.removeAttribute("minlength");
  document.querySelectorAll("#auth .pw-eye").forEach((b) => {
    b.previousElementSibling.type = "password"; b.setAttribute("aria-pressed", "false"); b.setAttribute("aria-label", "Show password");
  });
  // Show only the fields and links that belong to this mode; hidden inputs are also skipped by validation.
  document.querySelectorAll("#auth [data-for]").forEach((el) => {
    const on = el.dataset.for.split(" ").includes(mode);
    el.hidden = !on;
    el.querySelectorAll("input").forEach((i) => (i.disabled = !on));
  });
}

function openAuth(mode) {
  setAuthMode(mode);
  const d = $("#auth");
  if (!d.open) d.showModal();
  d.querySelector("input:not([disabled])")?.focus();
}

async function submitAuth(e) {
  e.preventDefault();
  const form = $("#auth-form");
  if (!form.reportValidity()) return;
  const mode = authMode, body = Object.fromEntries(new FormData(form));
  if (mode === "signup" || mode === "reset") {
    if (body.password !== body.confirm) {
      $("#auth-error").textContent = "Passwords don't match.";
      form.confirm.focus();
      return;
    }
    delete body.confirm;
  }
  if (mode === "reset") body.token = resetToken;
  $("#auth-submit").disabled = true; $("#auth-error").textContent = "";
  try {
    const r = await api(AUTH_MODES[mode].path, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    if (mode === "forgot") {
      $("#auth-form").hidden = true;
      $("#auth-title").textContent = "Check your email";
      $(".auth-links").insertAdjacentHTML("beforebegin", '<p class="auth-sent muted">If an account exists for that email, a link to choose a new password is on its way. It works for one hour.</p>');
      return;
    }
    $("#auth").close(); form.reset();
    if (r.saved_guest) {  // signed up from a guest session: the same profile, now with a login
      me = r; refreshCorner(); $("#signup-btn").hidden = true;
      toast("Account created. Your stats are saved.");
      return;
    }
    if (mode === "reset") resetToken = null;  // spent
    switchSession(r);
    toast(mode === "signup" ? `Welcome, ${r.name}!` : mode === "reset" ? "Password updated. You're logged in." : `Welcome back, ${r.name}.`);
    navigate("/");  // logged-in home = import page
  } catch (err) {
    $("#auth-error").textContent = err.message;
    $("#auth-submit").disabled = false;
  }
}

function initAuth() {
  $("#auth-form").addEventListener("submit", submitAuth);
  // Eye buttons show or hide the password next to them.
  document.querySelectorAll("#auth .pw-eye").forEach((b) => b.addEventListener("click", () => {
    const input = b.previousElementSibling, show = input.type === "password";
    input.type = show ? "text" : "password";
    b.setAttribute("aria-pressed", show); b.setAttribute("aria-label", show ? "Hide password" : "Show password");
  }));
  // Live match check on the confirm field.
  const checkMatch = () => {
    const f = $("#auth-form"), mismatch = f.confirm.value && f.confirm.value !== f.password.value;
    f.confirm.classList.toggle("mismatch", !!mismatch);
    f.confirm.setCustomValidity(mismatch ? "Passwords don't match." : "");
  };
  $("#auth-form").password.addEventListener("input", checkMatch);
  $("#auth-form").confirm.addEventListener("input", checkMatch);
  $("#auth-close").addEventListener("click", () => $("#auth").close());
  $("#auth").addEventListener("close", () => {
    $("#auth-form").hidden = false; document.querySelectorAll(".auth-sent").forEach((el) => el.remove());
  });
  document.querySelectorAll("#auth [data-mode]").forEach((a) => a.addEventListener("click", (e) => {
    e.preventDefault();
    $("#auth-form").hidden = false; document.querySelectorAll(".auth-sent").forEach((el) => el.remove());
    setAuthMode(a.dataset.mode);
    $("#auth").querySelector("input:not([disabled])")?.focus();
  }));
}

// Two-step buttons for things that can't be undone: the first click says what will happen, the second does it.
// Left alone for a few seconds, the button goes back to normal.
function twoStep(btn, armedLabel, action) {
  if (!btn) return;
  const label = btn.textContent, wasDanger = btn.classList.contains("danger");
  let timer;
  const disarm = () => { delete btn.dataset.armed; btn.textContent = label; btn.classList.toggle("danger", wasDanger); };
  btn.addEventListener("click", async () => {
    clearTimeout(timer);
    if (btn.dataset.armed !== "1") {
      btn.dataset.armed = "1"; btn.textContent = armedLabel; btn.classList.add("danger");
      timer = setTimeout(disarm, 6000);
      return;
    }
    btn.disabled = true;
    try { await action(); }
    catch (e) { toast(e.message); btn.disabled = false; disarm(); }
  });
}

// ---------- Pages and URLs ----------
// Every page has its own URL (/stats/top, /explore/mixtape, ...), so the back button and shared links work.
// `filtered` marks the pages whose numbers follow the From / To / Genre filters.
const SECTIONS = [
  { id: "home", label: "Home", pages: [{ id: "home", label: "Overview" }] },
  { id: "stats", label: "Stats", pages: [
    { id: "top", label: "Top", filtered: true },
    { id: "time", label: "Over time", filtered: true },
    { id: "decades", label: "Decades & genres", filtered: true },
    { id: "clock", label: "Clock", filtered: true },
  ] },
  { id: "habits", label: "Habits", pages: [
    { id: "ghosts", label: "Ghosts", filtered: true },
    { id: "repeats", label: "Repeats", filtered: true },
    { id: "love", label: "Skips & love", filtered: true },
    { id: "cleanup", label: "Clean up" },
  ] },
  { id: "guess", label: "Guess", pages: [{ id: "artists", label: "Top artists" }] },
  { id: "swipe", label: "Swipe", pages: [{ id: "songs", label: "Songs" }] },
  { id: "explore", label: "Explore", pages: [
    { id: "discover", label: "Discover" },
    { id: "mixtape", label: "Mixtape" },
    { id: "local", label: "Local scene" },
  ] },
  { id: "social", label: "Social", pages: [
    { id: "compare", label: "Compare" },
    { id: "you", label: "You" },
  ] },
];
const pageUrl = (sec, page) => (sec.id === "home" ? "/home" : `/${sec.id}/${page.id}`);

// "/stats/top" -> { sec, page }. "/stats" opens the section's first page. Anything else is not an app page.
function parseRoute(path) {
  const [secId, pageId] = String(path).replace(/^\/+|\/+$/g, "").split("/");
  const sec = SECTIONS.find((x) => x.id === secId);
  if (!sec) return null;
  const page = sec.pages.find((p) => p.id === pageId) || (!pageId || sec.id === "home" ? sec.pages[0] : null);
  return page ? { sec, page } : null;
}

function navigate(path, { replace = false } = {}) {
  if (path !== location.pathname) history[replace ? "replaceState" : "pushState"](null, "", path);
  route();
}

// Links marked data-link change pages without reloading.
document.addEventListener("click", (e) => {
  const a = e.target.closest("a[data-link]");
  if (!a || e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
  e.preventDefault();
  navigate(a.getAttribute("href"));
});
window.addEventListener("popstate", () => route());

// Show whatever the URL says: the landing page for "/", otherwise an app page (if someone is logged in).
async function route() {
  const r = parseRoute(location.pathname);
  if (!r) { showLanding(); return; }
  if (!me) { history.replaceState(null, "", "/"); showLanding(); return; }
  if (bootedGen !== sessionGen && !(await boot())) return;
  renderRoute(r);
}

// ---------- App shell ----------
let hasPlays = true;
let quickMode = false;  // Spotify connected but no streaming history uploaded yet
// Pages that work from the Spotify snapshot in quick mode; every other page shows as locked.
const QUICK_PAGES = new Set(["home", "top", "decades", "artists", "you"]);
const isLocked = (pageId) => quickMode && !QUICK_PAGES.has(pageId);

// Set up the shell once per session (and after the data changes): header text and the filter options.
async function boot() {
  const gen = sessionGen;
  if (!(await refreshMe())) { history.replaceState(null, "", "/"); showLanding(); return false; }
  const ov = await api("/api/stats/overview");
  if (gen !== sessionGen) return false;  // logged out or switched while this was loading
  $("#signup-btn").hidden = !(me.is_demo || me.is_guest);
  $("#signup-btn").textContent = me.is_demo ? "Sign up" : "Create an account to save";
  $("#who").textContent = `The listening history of ${me.name}`;
  hasPlays = me.has_plays;
  quickMode = !hasPlays && me.spotify;
  const opts = ['<option value="">Any</option>', ...ov.years.map((y) => `<option>${esc(y)}</option>`)].join("");
  $("#f-start").innerHTML = opts; $("#f-end").innerHTML = opts;
  $("#f-genre").innerHTML = '<option value="">All</option>' + ov.genres.map((g) => `<option>${esc(g)}</option>`).join("");
  // In quick mode a section whose pages are all locked is greyed out (still clickable, to explain why).
  $("#side-nav").innerHTML = SECTIONS.map((sec) => {
    const locked = sec.pages.every((p) => isLocked(p.id));
    return `<a href="${pageUrl(sec, sec.pages[0])}" data-link data-sec="${sec.id}" class="${locked ? "locked" : ""}">${esc(sec.label)}${locked ? LOCK : ""}</a>`;
  }).join("");
  fillSongOfTheDay($("#side-sotd"));  // not awaited: the page shouldn't wait for Spotify
  bootedGen = gen;
  return true;
}

// Enter the app (after an upload, logging in, or "My liner notes").
async function start(path = "/home") {
  bootedGen = -1;  // the profile or its data may have changed
  history.pushState(null, "", path);
  await route();
  // A new account with no data yet goes straight to the upload step.
  if (bootedGen === sessionGen && !hasPlays && !quickMode && path === "/home") navigate("/social/you", { replace: true });
}

let renderSeq = 0;
function renderRoute({ sec, page }) {
  $("#landing").hidden = true; $("#app").hidden = false;
  document.title = `${page.id === "home" ? "Home" : page.label} · Liner Notes`;
  $("#page-title").textContent = sec.id === "home" ? "Home" : sec.label;
  fillDataAsOf();
  const gen = sessionGen;
  refreshMe().then(() => { if (gen === sessionGen) fillDataAsOf(); });  // not awaited: a sync may have landed
  $("#side-nav").querySelectorAll("a").forEach((a) => a.classList.toggle("active", a.dataset.sec === sec.id));
  // Sub-tabs only for the current section (none for Home).
  const tabs = $("#tabs");
  tabs.hidden = sec.pages.length < 2;
  tabs.innerHTML = sec.pages.map((p) => `<a href="${pageUrl(sec, p)}" data-link
    class="${[p === page && "active", isLocked(p.id) && "locked"].filter(Boolean).join(" ")}"
    ${p === page ? 'aria-current="page"' : ""}>${esc(p.label)}${isLocked(p.id) ? LOCK : ""}</a>`).join("");
  // Filters only matter on pages whose numbers follow them (and never in quick mode: the snapshot has no years).
  $("#filters").hidden = !page.filtered || quickMode;
  renderChips(page.filtered && !quickMode);

  charts.forEach((c) => c.destroy()); charts = [];
  // Each render draws into a fresh box, so a slow page that finishes after you've moved on can't overwrite the new one.
  const seq = ++renderSeq;
  const box = document.createElement("div");
  box.innerHTML = skeleton();
  $("#view").replaceChildren(box);
  const view = isLocked(page.id) ? (v) => lockedView(v, page) : (quickMode && QUICK_VIEWS[page.id]) || VIEWS[page.id];
  // A view that throws shows its message in place of the page, marked so the browser tests can tell it from an empty state.
  view(box).catch((e) => { if (seq === renderSeq) box.innerHTML = `<div class="empty view-error" role="alert">${esc(e.message)}</div>`; });
}
const rerender = () => { const r = parseRoute(location.pathname); if (r) renderRoute(r); };

// ---------- Active filter chips ----------
function renderChips(show) {
  const chips = [["f-start", "From"], ["f-end", "To"], ["f-genre", "Genre"]]
    .filter(([id]) => $("#" + id).value)
    .map(([id, label]) => `<button class="chip" type="button" data-clear="${id}" aria-label="Remove ${label} filter">
      ${label}: ${esc($("#" + id).value)} <span aria-hidden="true">✕</span></button>`);
  const box = $("#filter-chips");
  box.hidden = !show || !chips.length;
  box.innerHTML = `<span class="chip-label">Filtered</span>${chips.join("")}
    ${chips.length > 1 ? '<button class="chip-clear" type="button" data-clear="all">Clear all</button>' : ""}`;
}
$("#filter-chips").addEventListener("click", (e) => {
  const b = e.target.closest("[data-clear]");
  if (!b) return;
  const ids = b.dataset.clear === "all" ? ["f-start", "f-end", "f-genre"] : [b.dataset.clear];
  ids.forEach((id) => ($("#" + id).value = ""));
  rerender();
});

// ---------- Loading states ----------
const skeleton = (cards = 3) => `<div class="skel-wrap" aria-busy="true" aria-label="Loading">
  <div class="skel skel-line" style="width:40%"></div><div class="skel skel-line" style="width:65%"></div>
  <div class="grid">${'<div class="skel skel-card"></div>'.repeat(cards)}</div></div>`;
// Inline "still working" note for text that sits inside a paragraph.
const aiNote = (msg) => `<span class="ai-pending"><span class="spinner" aria-hidden="true"></span>${esc(msg)}</span>`;
const spinner = (msg) => `<p class="loading"><span class="spinner" aria-hidden="true"></span>${esc(msg)}</p>`;

// ---------- Fix-it export ----------
async function exportTracks(tracks, filename) {
  const text = await api("/api/actions/export", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ tracks }),
  });
  try { await navigator.clipboard.writeText(text); toast("Copied! In Spotify desktop, open a playlist and press Ctrl+V / Cmd+V."); }
  catch { toast("Downloaded. Paste the spotify:track lines into a Spotify desktop playlist."); }
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([text], { type: "text/plain" }));
  a.download = filename; a.click(); URL.revokeObjectURL(a.href);
}

// ---------- Views ----------
const empty = (msg) => `<div class="empty">${msg}</div>`;
const playlistsBadges = (pls) => pls.map((p) => `<span class="badge hot">in ${esc(p)}</span>`).join(" ");

// ---------- Quick mode (Spotify snapshot only) ----------
const LOCK = `<svg class="lock" viewBox="0 0 24 24" width="12" height="12" role="img" aria-label="locked" fill="none"
  stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><title>Needs your streaming history</title>
  <rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>`;
const UNLOCK_NOTE = `Upload your Spotify <b>extended streaming history</b> to unlock this.
  <a href="/" data-link>Go to the import page</a>`;

async function lockedView(v, page) {
  v.innerHTML = `<div class="locked-panel">
    <div class="locked-ghost" aria-hidden="true">${'<div class="skel-static"></div>'.repeat(6)}</div>
    <div class="locked-msg"><p class="kicker">${LOCK} Locked</p><h2>${esc(page.label)}</h2>
      <p>Spotify's quick connection only shares your top songs and artists, not your full history, plays or skips,
      so ${esc(page.label)} can't be worked out yet.</p><p>${UNLOCK_NOTE}</p></div></div>`;
}

const quickBanner = (q) => `<div class="quick-banner"><span>${LOCK} <b>Quick view</b> from Spotify
  (${new Date(q.fetched_at).toLocaleDateString()}). Plays, minutes, skips and history are locked.</span>
  <a class="btn small" href="/" data-link>Unlock everything</a></div>`;

const QUICK_VIEWS = {
  async home(v) {
    const q = await api("/api/spotify/quick");
    const short = q.top.short_term, long = q.top.long_term;
    const card = (kicker, title, sub, href, cta) => `<a class="home-card" href="${href}" data-link><p class="kicker">${esc(kicker)}</p>
      <h3>${esc(title)}</h3>${sub ? `<p class="muted">${esc(sub)}</p>` : ""}<span class="home-cta">${esc(cta)} →</span></a>`;
    const lockedCard = (kicker, title, href) => `<a class="home-card locked" href="${href}" data-link><p class="kicker">${LOCK} ${esc(kicker)}</p>
      <h3>${esc(title)}</h3><p class="muted">Needs your streaming history.</p><span class="home-cta">Why it's locked →</span></a>`;
    v.innerHTML = `${quickBanner(q)}<section class="sotd home-sotd" aria-label="Song of the day"></section>
      <div class="stats">
        <div class="stat locked-stat"><b>—</b><span>hours ${LOCK}</span></div>
        <div class="stat locked-stat"><b>—</b><span>plays ${LOCK}</span></div>
        <div class="stat"><b>${fmt(long.artists.length)}</b><span>top artists</span></div>
        <div class="stat"><b>${fmt(long.tracks.length)}</b><span>top songs</span></div>
        <div class="stat"><b>${fmt(q.playlists.length)}</b><span>playlists</span></div>
      </div>
      <div class="home-cards">
        ${short.artists[0] ? card("Top artist · last 4 weeks", short.artists[0].artist, short.artists[0].genres.slice(0, 2).join(" · "), "/stats/top", "See your top artists") : ""}
        ${short.tracks[0] ? card("Top song · last 4 weeks", short.tracks[0].track, short.tracks[0].artist, "/stats/top", "See your top songs") : ""}
        ${q.genres[0] ? card("Your main genre", q.genres[0][0], q.genres.slice(1, 4).map((g) => g[0]).join(" · "), "/stats/decades", "See genres & decades") : ""}
        ${lockedCard("Biggest ghost", "Who did you stop playing?", "/habits/ghosts")}
        ${lockedCard("When you listen", "Your listening clock", "/stats/clock")}
        ${lockedCard("Rediscovery mixtape", "Songs you loved and forgot", "/explore/mixtape")}
      </div>
      ${q.recent.length ? `<section class="section recent"><p class="kicker">Just played</p><h2>Your last ${q.recent.length} plays</h2>
        <ol class="quick-list">${q.recent.slice(0, 10).map((t) => `<li><b>${esc(t.track)}</b> · ${esc(t.artist)}
          <span class="muted">${new Date(t.played_at).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })}</span></li>`).join("")}</ol></section>` : ""}`;
    fillSongOfTheDay(v.querySelector(".home-sotd"));
  },

  async top(v) {
    const q = await api("/api/spotify/quick");
    let range = "short_term";
    const draw = () => {
      const t = q.top[range];
      v.innerHTML = `${quickBanner(q)}
        <div class="toolbar">Range ${Object.entries(q.ranges).map(([k, label]) =>
          `<button class="btn small ${k === range ? "primary" : ""}" data-range="${k}">${esc(label)}</button>`).join("")}</div>
        <p class="muted">Spotify ranks these but doesn't share play counts. ${LOCK} Counts and minutes unlock with your history.</p>
        <div class="grid two">
          <section><h2>Top songs</h2><ol class="quick-list">${t.tracks.map((x) =>
            `<li><b>${esc(x.track)}</b><br><span class="muted">${esc(x.artist)}${x.year ? ` · ${esc(x.year)}` : ""}</span></li>`).join("") || "<li>None yet</li>"}</ol></section>
          <section><h2>Top artists</h2><ol class="quick-list">${t.artists.map((a) =>
            `<li><b>${esc(a.artist)}</b><br>${a.genres.map((g) => `<span class="badge">${esc(g)}</span>`).join(" ")}</li>`).join("") || "<li>None yet</li>"}</ol></section>
        </div>`;
      v.querySelectorAll("[data-range]").forEach((b) => b.addEventListener("click", () => { range = b.dataset.range; draw(); }));
    };
    draw();
  },

  async decades(v) {
    const q = await api("/api/spotify/quick");
    v.innerHTML = `${quickBanner(q)}
      <p class="muted">Worked out from your top 50 songs and artists of the last year, not your full library.</p>
      <div class="grid two">
        <section><h2>Decades</h2><div class="chart-box"><canvas id="q-dec"></canvas></div></section>
        <section><h2>Genres</h2><div class="chart-box"><canvas id="q-gen"></canvas></div></section>
      </div>`;
    const c = palette();
    chart($("#q-dec"), { type: "bar", data: { labels: q.decades.map((d) => d[0]),
      datasets: [{ label: "Top songs", data: q.decades.map((d) => d[1]), backgroundColor: c[0] }] },
      options: { maintainAspectRatio: false, plugins: { legend: { display: false } } } });
    chart($("#q-gen"), { type: "bar", data: { labels: q.genres.map((g) => g[0]),
      datasets: [{ label: "Weight", data: q.genres.map((g) => g[1]), backgroundColor: c[1] }] },
      options: { indexAxis: "y", maintainAspectRatio: false, plugins: { legend: { display: false } },
        scales: { x: { display: false } } } });
  },
};

// "silence for 300 days", or for a ghost with a few stray recent plays, "only 2 plays in the last 6 months".
const ghostGone = (g) => g.recent_plays
  ? `only ${fmt(g.recent_plays)} play${g.recent_plays > 1 ? "s" : ""} in the last 6 months`
  : `silence for ${fmt(g.days_gone)} days`;

// "Saturdays around 21:00": the busiest weekday + hour in a clock grid.
function peakHour({ grid }) {
  const days = ["Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays", "Saturdays", "Sundays"];
  const [, d, h] = grid.flatMap((r, d) => r.map((n, h) => [n, d, h])).sort((a, b) => b[0] - a[0])[0];
  return `${days[d]} around ${h}:00`;
}

// ---------- Artist photos ----------
// avatar() renders an initials placeholder right away; fillAvatars() swaps in Spotify photos once they arrive.
function avatar(name, size = "") {
  const initials = String(name).split(/\s+/).filter((w) => /[\p{L}\p{N}]/u.test(w)).slice(0, 2)
    .map((w) => [...w.replace(/^[^\p{L}\p{N}]+/u, "")][0] || "").join("").toUpperCase() || "♪";
  let h = 0; for (const ch of String(name)) h = (h * 31 + ch.codePointAt(0)) >>> 0;
  return `<span class="avatar ${size}" data-artist="${esc(name)}" style="--av:var(--c${h % 6 + 1})" aria-hidden="true">${esc(initials)}</span>`;
}

async function fillAvatars(root) {
  const els = [...root.querySelectorAll(".avatar[data-artist]:not([data-filled])")];
  const names = [...new Set(els.map((el) => el.dataset.artist))];
  if (!names.length) return;
  els.forEach((el) => (el.dataset.filled = "1"));
  let urls = {};
  try {
    const q = new URLSearchParams(); names.slice(0, 40).forEach((n) => q.append("names", n));
    urls = await api(`/api/spotify/artist-images?${q}`);
  } catch { return; }  // placeholders stay; photos are decoration
  for (const el of els) {
    const url = urls[el.dataset.artist];
    if (!url) continue;
    const img = new Image();
    img.alt = ""; img.loading = "lazy"; img.referrerPolicy = "no-referrer";
    img.onload = () => el.classList.add("has-img");
    img.onerror = () => img.remove();
    img.src = url;
    el.appendChild(img);
  }
}

// ---------- Song of the Day ----------
// A card in the sidebar on every page; on narrow screens the sidebar is a top bar, so Home shows it instead.
// The browser sends its own date, so the song changes at the listener's midnight (the server allows a day either
// side of UTC). Both places share one cached request.
const localDate = (d = new Date()) =>
  `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
const SOTD_EMPTY = {
  needs_history: `Upload your streaming history to unlock a new song picked for you every day.
    <a href="/" data-link>Go to the import page</a>`,
  spotify_unavailable: "Spotify isn't set up on this server, so there's no song of the day.",
  no_candidates: "Nothing new to suggest today: everything that fits your taste is already heard or was picked lately. Check back tomorrow.",
};

function sotdCard(r) {
  const kicker = '<p class="kicker">Song of the day</p>';
  const p = r.pick;
  if (!p) return `${kicker}<p class="muted">${SOTD_EMPTY[r.reason] || SOTD_EMPTY.no_candidates}</p>`;
  return `${kicker}<div class="sotd-main">
      <span class="sotd-cover" aria-hidden="true">♪${p.image ? `<img src="${esc(p.image)}" alt="" loading="lazy" referrerpolicy="no-referrer">` : ""}</span>
      <div><h3>${esc(p.track)}</h3><p class="muted">${esc(p.artist)}</p></div>
    </div>${p.album ? `<p class="muted sotd-album">From <i>${esc(p.album)}</i></p>` : ""}
    <a class="home-cta" href="${esc(p.url)}" target="_blank" rel="noopener noreferrer">Play on Spotify ↗</a>`;
}

async function fillSongOfTheDay(el) {
  const gen = sessionGen;
  el.hidden = false;
  el.innerHTML = `<p class="kicker">Song of the day</p><div class="skel skel-line" style="width:80%"></div>
    <div class="skel skel-line" style="width:55%"></div>`;
  let html;
  try { html = sotdCard(await api(`/api/song-of-the-day?date=${localDate()}`)); }
  catch { html = '<p class="kicker">Song of the day</p><p class="muted">Couldn\'t load today\'s song.</p>'; }
  if (gen !== sessionGen) return;  // logged out or switched while it loaded
  el.innerHTML = html;
  el.querySelector("img")?.addEventListener("error", (e) => e.target.remove());  // the ♪ stays behind it
}

// A card on Home that fills itself in when its data arrives and links into its section.
function homeCard(v, id, { kicker, href }, load) {
  const card = v.querySelector(`[data-card="${id}"]`);
  card.innerHTML = `<p class="kicker">${esc(kicker)}</p><div class="skel skel-line" style="width:70%"></div>
    <div class="skel skel-line" style="width:45%"></div>`;
  card.href = href;
  load().then(({ title, sub, cta, artist }) => {
    card.innerHTML = `<p class="kicker">${esc(kicker)}</p>${artist ? avatar(artist, "lg") : ""}<h3>${esc(title)}</h3>
      ${sub ? `<p class="muted">${esc(sub)}</p>` : ""}<span class="home-cta">${esc(cta)} →</span>`;
    if (artist) fillAvatars(card);
  }).catch(() => {
    card.innerHTML = `<p class="kicker">${esc(kicker)}</p><p class="muted">Couldn't load this one.</p><span class="home-cta">Open →</span>`;
  });
}

const VIEWS = {
  async home(v) {
    const ov = await api("/api/stats/overview");
    if (!ov.plays) {
      v.innerHTML = empty('No listening data yet. <a href="/social/you" data-link>Upload your Spotify export</a> to fill this in.');
      return;
    }
    const year = ov.years[ov.years.length - 1];
    v.innerHTML = `<section class="sotd home-sotd" aria-label="Song of the day"></section>
      <div class="stats">
        <div class="stat"><b>${fmt(Math.round(ov.minutes / 60))}</b><span>hours</span></div>
        <div class="stat"><b>${fmt(ov.plays)}</b><span>plays</span></div>
        <div class="stat"><b>${fmt(ov.artists)}</b><span>artists</span></div>
        <div class="stat"><b>${fmt(ov.tracks)}</b><span>songs</span></div>
        <div class="stat"><b>${esc(String(ov.first).slice(0, 4))}–${esc(String(ov.last).slice(2, 4))}</b><span>span</span></div>
      </div>
      <div class="home-cards">
        ${["artist", "song", "ghost", "next", "mixtape", "clock"].map((id) => `<a class="home-card" data-link data-card="${id}"></a>`).join("")}
      </div>`;
    fillSongOfTheDay(v.querySelector(".home-sotd"));
    const topYear = api(`/api/stats/top?${new URLSearchParams({ start: year, end: year })}`);
    homeCard(v, "artist", { kicker: `Top artist of ${year}`, href: "/stats/top" }, async () => {
      const a = (await topYear).artists[0];
      return a ? { title: a.artist, artist: a.artist, sub: `${fmt(a.minutes)} minutes · ${fmt(a.plays)} plays`, cta: "See your top artists" }
               : { title: "Nothing yet", cta: "See your top artists" };
    });
    homeCard(v, "song", { kicker: `Most-played song of ${year}`, href: "/stats/top" }, async () => {
      const t = (await topYear).tracks[0];
      return t ? { title: t.track, artist: t.artist, sub: `${t.artist} · ${fmt(t.plays)} plays`, cta: "See your top songs" }
               : { title: "Nothing yet", cta: "See your top songs" };
    });
    homeCard(v, "ghost", { kicker: "Biggest ghost", href: "/habits/ghosts" }, async () => {
      const g = (await api("/api/stats/ghosts"))[0];
      return g ? { title: g.artist, artist: g.artist, sub: `${fmt(g.plays)} plays, then ${ghostGone(g)}`, cta: "Meet your ghosts" }
               : { title: "No ghosts", sub: "You haven't dropped anyone you used to love.", cta: "Open Ghosts" };
    });
    homeCard(v, "next", { kicker: "Try next", href: "/explore/discover" }, async () => {
      const c = (await api("/api/recommendations?ai=false")).items[0];
      return c ? { title: c.artist, artist: c.artist, sub: c.because?.length ? `Because you play ${c.because.slice(0, 2).join(" and ")}` : "", cta: "More to discover" }
               : { title: "Still looking", sub: "Similar-artist data is still being looked up.", cta: "Open Discover" };
    });
    homeCard(v, "mixtape", { kicker: "Rediscovery mixtape", href: "/explore/mixtape" }, async () => (
      { title: "Songs you loved and forgot", sub: "A tape built from your old favorites, walked through your eras.", cta: "Make a mixtape" }));
    homeCard(v, "clock", { kicker: "When you listen", href: "/stats/clock" }, async () => {
      const c = await api("/api/stats/clock");
      return { title: peakHour(c), sub: "Your busiest time for music", cta: "See your listening clock" };
    });
  },

  async top(v) {
    const by = VIEWS.top.by || "plays";
    const d = await stat("top", `&by=${by}`);
    const max = (rows, k) => Math.max(1, ...rows.map((r) => r[k]));
    const mt = max(d.tracks, by), ma = max(d.artists, by);
    v.innerHTML = `
      <div class="toolbar"><span class="muted">Rank by</span>
        <button class="btn small ${by === "plays" ? "primary" : ""}" data-by="plays">Plays</button>
        <button class="btn small ${by === "minutes" ? "primary" : ""}" data-by="minutes">Minutes</button></div>
      <div class="grid" style="grid-template-columns: repeat(auto-fit, minmax(min(100%, 420px), 1fr))">
        <section><h2>Top songs</h2><div class="table-wrap"><table><thead><tr><th></th><th>Song</th><th class="num">${by}</th></tr></thead><tbody>
          ${d.tracks.slice(0, 30).map((t, i) => `<tr><td class="rank">${i + 1}</td><td>${esc(t.track)}<div class="sub">${esc(t.artist)}</div>
            <div class="bar"><i style="width:${(100 * t[by]) / mt}%"></i></div></td><td class="num">${fmt(t[by])}</td></tr>`).join("")}
        </tbody></table></div></section>
        <section><h2>Top artists</h2><div class="table-wrap"><table><thead><tr><th></th><th>Artist</th><th class="num">${by}</th></tr></thead><tbody>
          ${d.artists.slice(0, 30).map((a, i) => `<tr><td class="rank">${i + 1}</td><td>${esc(a.artist)}
            <div class="sub">since ${esc(a.since)} ${a.genres.map((g) => `<span class="badge">${esc(g)}</span>`).join(" ")}</div>
            <div class="bar"><i style="width:${(100 * a[by]) / ma}%"></i></div></td><td class="num">${fmt(a[by])}</td></tr>`).join("")}
        </tbody></table></div></section>
      </div>`;
    v.querySelectorAll("[data-by]").forEach((b) => b.addEventListener("click", () => { VIEWS.top.by = b.dataset.by; rerender(); }));
  },

  async time(v) {
    const d = await stat("timeline");
    v.innerHTML = `<h2>Who you listened to over time</h2><p class="muted">Minutes per month. Every artist who made a month's
      top 5 gets a line, so short obsessions show up too. Hover a month for its top 10, biggest first.</p>
      <div class="chart-box tall"><canvas id="tl"></canvas></div>`;
    const pal = palette();
    const many = d.series.length > 12;
    chart($("#tl"), {
      type: "line",
      data: { labels: d.months, datasets: d.series.map((s, i) => ({ label: s.artist, data: s.data, borderColor: pal[i % pal.length],
        backgroundColor: pal[i % pal.length], tension: 0.35, pointRadius: 0, borderWidth: many ? 1.5 : 2 })) },
      options: { maintainAspectRatio: false, interaction: { mode: "index", intersect: false },
        plugins: { legend: { display: !many, position: "bottom" },
          // The tooltip reads each month's full ranking (every artist, not just the ones with lines), biggest first.
          tooltip: { filter: (it) => it.datasetIndex === 0,
            callbacks: { label: () => null,
              afterBody: (items) => (d.ranking[items[0].dataIndex] || []).map((r, i) => `${i + 1}. ${r.artist}: ${fmt(r.minutes)} min`) } } },
        scales: { y: { beginAtZero: true, title: { display: true, text: "minutes" } } } },
    });
  },

  async ghosts(v) {
    const g = await stat("ghosts");
    v.innerHTML = `<p class="kicker">Artists you ghosted</p><h2>They didn't leave. You did.</h2>
      <p class="muted">Artists you played a lot who've barely come up in your last 6 months.</p>
      <div class="toolbar"><button class="btn primary" id="ghost-pl">Build a playlist of your ghosts</button></div>
      ${g.length ? `<div class="grid">${g.map((x) => `<article class="ghost"><p class="gone">${x.recent_plays ? `only ${fmt(x.recent_plays)} play${x.recent_plays > 1 ? "s" : ""} in 6 months` : `gone ${fmt(x.days_gone)} days`}</p>
        <div class="artist-head">${avatar(x.artist)}<h3>${esc(x.artist)}</h3></div><p class="sub">${fmt(x.plays)} plays · peaked ${esc(x.peak_month)} (${fmt(x.peak_plays)} plays)<br>last played ${esc(x.last_played)}</p></article>`).join("")}</div>`
        : empty("No ghosts. You're loyal.")}`;
    fillAvatars(v);
    $("#ghost-pl").addEventListener("click", async () => exportTracks(await api("/api/actions/ghost-playlist"), "ghosts-playlist.txt"));
  },

  async repeats(v) {
    const r = await stat("repeats");
    const day = (d) => new Date(d + "T00:00:00").toLocaleDateString(undefined, { month: "long", day: "numeric", year: "numeric" });
    const span = (x) => x.start === x.end ? `on ${day(x.start)}`
      : `from ${day(x.start)} to ${day(x.end)}`;
    v.innerHTML = `<p class="kicker">Repeats</p><h2>Songs you couldn't stop playing</h2>
      <p class="muted">Stretches where one song kept coming back, with each play within two days of the last. Biggest first.</p>
      ${r.length ? `<div class="grid">${r.map((x) => `<article class="ghost">
        <p class="gone">${fmt(x.plays)} plays in ${fmt(x.days)} day${x.days > 1 ? "s" : ""}</p>
        <div class="artist-head">${avatar(x.artist)}<h3>${esc(x.artist)} – ${esc(x.track)} phase</h3></div>
        <p>You played <b>${esc(x.track)}</b> ${fmt(x.plays)} times ${span(x)}.</p>
        ${x.days > 1 ? `<p class="sub">Peak: ${fmt(x.peak_day_plays)} plays on ${day(x.peak_day)} · played on ${fmt(x.active_days)} of those ${fmt(x.days)} days</p>` : ""}
      </article>`).join("")}</div>`
        : empty("No repeat phases in this range. You keep it varied.")}`;
    fillAvatars(v);
  },

  async decades(v) {
    const [d, g] = await Promise.all([stat("decades"), stat("genres")]);
    v.innerHTML = `<div class="grid" style="grid-template-columns: repeat(auto-fit, minmax(min(100%, 420px), 1fr))">
      <section><h2>Decades</h2><p class="muted">Plays by release decade. ${fmt(d.unknown)} plays still waiting on release-year lookups.</p>
        ${d.decades.length ? '<div class="chart-box"><canvas id="dec"></canvas></div>' : empty("Release years are still being looked up. Check back soon.")}</section>
      <section><h2>Genres</h2><p class="muted">Minutes by each artist's main genre. Use the Genre filter up top to slice every page.</p>
        ${g.genres.length ? '<div class="chart-box"><canvas id="gen"></canvas></div>' : empty("Genres are still being looked up.")}</section></div>`;
    const accent = css("--accent");
    if (d.decades.length) chart($("#dec"), { type: "bar",
      data: { labels: d.decades.map((x) => x.decade), datasets: [{ data: d.decades.map((x) => x.plays), backgroundColor: accent, borderRadius: 3 }] },
      options: { maintainAspectRatio: false, plugins: { legend: { display: false },
        tooltip: { callbacks: { afterBody: (it) => d.decades[it[0].dataIndex].examples } } } } });
    if (g.genres.length) chart($("#gen"), { type: "bar",
      data: { labels: g.genres.map((x) => x.genre), datasets: [{ data: g.genres.map((x) => x.minutes), backgroundColor: css("--c2"), borderRadius: 3 }] },
      options: { indexAxis: "y", maintainAspectRatio: false, plugins: { legend: { display: false } },
        onClick: (_, els) => { if (els[0]) { $("#f-genre").value = g.genres[els[0].index].genre; rerender(); } } } });
  },

  async clock(v) {
    const { grid } = await stat("clock");
    const max = Math.max(1, ...grid.flat());
    const days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
    const accent = css("--accent");
    let cells = '<div class="lbl"></div>' + Array.from({ length: 24 }, (_, h) => `<div class="hr">${h % 3 ? "" : h}</div>`).join("");
    grid.forEach((row, d) => {
      cells += `<div class="lbl">${days[d]}</div>` + row.map((n, h) =>
        `<div title="${days[d]} ${h}:00 · ${fmt(n)} plays" style="background:color-mix(in srgb, ${accent} ${Math.round((100 * n) / max)}%, var(--paper-2))"></div>`).join("");
    });
    const busiest = grid.flatMap((r, d) => r.map((n, h) => [n, d, h])).sort((a, b) => b[0] - a[0])[0];
    v.innerHTML = `<h2>Your listening clock</h2><p class="muted">Peak: ${days[busiest[1]]}s around ${busiest[2]}:00.</p><div class="clock">${cells}</div>`;
  },

  async love(v) {
    const [sk, lv] = await Promise.all([stat("skips"), stat("love")]);
    const row = (t, cols) => `<tr><td>${esc(t.track)}<div class="sub">${esc(t.artist)} ${playlistsBadges(t.playlists)}</div></td>${cols}</tr>`;
    v.innerHTML = `
      <section class="section"><p class="kicker">Skips as data</p><h2>Songs you keep skipping but never remove</h2>
        <p class="muted">Skipped at least half the time. The ones still sitting in your playlists come first.${""}</p>
        <div class="toolbar"><button class="btn primary" id="skip-exp">Export the skipped playlist songs</button></div>
        ${sk.length ? `<div class="table-wrap"><table><thead><tr><th>Song</th><th class="num">skipped</th><th class="num">rate</th></tr></thead><tbody>
          ${sk.map((t) => row(t, `<td class="num">${fmt(t.skips)}/${fmt(t.attempts)}</td><td class="num">${Math.round(t.skip_rate * 100)}%</td>`)).join("")}
        </tbody></table></div>` : empty("No chronic skips.")}</section>
      <div class="grid" style="grid-template-columns: repeat(auto-fit, minmax(min(100%, 420px), 1fr))">
        <section><p class="kicker">Count vs. love</p><h2>Loved, barely played</h2>
          <p class="muted">Always finished, never skipped, only a few plays. Maybe they deserve more.</p>
          ${lv.loved_rarely.length ? `<table><tbody>${lv.loved_rarely.map((t) => row(t, `<td class="num">${fmt(t.plays)}×</td>`)).join("")}</tbody></table>` : empty("Nothing here yet.")}
          ${lv.loved_rarely.length ? '<div class="toolbar"><button class="btn" id="love-exp">Make these a playlist</button></div>' : ""}</section>
        <section><p class="kicker">Count vs. love</p><h2>Played a lot, not loved</h2>
          <p class="muted">High play count, high skip rate. Probably shuffle filler.</p>
          ${lv.played_not_loved.length ? `<table><tbody>${lv.played_not_loved.map((t) => row(t, `<td class="num">${Math.round(t.skip_rate * 100)}% skipped</td>`)).join("")}</tbody></table>` : empty("Nothing here.")}</section>
      </div>`;
    $("#skip-exp").addEventListener("click", () => exportTracks(sk.filter((t) => t.playlists.length), "skipped-in-playlists.txt"));
    $("#love-exp")?.addEventListener("click", () => exportTracks(lv.loved_rarely, "loved-rarely.txt"));
  },

  async cleanup(v) {
    const days = VIEWS.cleanup.days || 365;
    const d = await api(`/api/actions/dead-weight?days=${days}`);
    v.innerHTML = `<p class="kicker">Fix-it actions</p><h2>Dead weight</h2>
      <p class="muted">Songs in your playlists you haven't played in
        <select id="dw-days">${[90, 180, 365, 730].map((n) => `<option ${n === days ? "selected" : ""} value="${n}">${n} days</option>`).join("")}</select>.
        Export a list, then in Spotify desktop select those songs and remove them.</p>
      ${d.length ? d.map((pl, i) => `<section class="section"><div class="toolbar"><h3 style="margin:0">${esc(pl.playlist)}</h3>
          <span class="badge hot">${fmt(pl.dead.length)} of ${fmt(pl.size)} unplayed</span>
          <button class="btn small" data-i="${i}">Export list</button></div>
          <table><tbody>${pl.dead.map((t) => `<tr><td>${esc(t.track)}<div class="sub">${esc(t.artist)}</div></td></tr>`).join("")}</tbody></table></section>`).join("")
        : empty("No dead weight. Every playlist song has been played recently. (Did you upload Playlist1.json?)")}`;
    $("#dw-days").addEventListener("change", (e) => { VIEWS.cleanup.days = +e.target.value; rerender(); });
    v.querySelectorAll("[data-i]").forEach((b) => b.addEventListener("click", () =>
      exportTracks(d[+b.dataset.i].dead, `dead-weight-${d[+b.dataset.i].playlist}.txt`)));
  },

  async discover(v) {
    // Inputs: a genre (bases picks on your artists in it) and up to 5 artists you love, found by searching your history.
    const st = VIEWS.discover;
    st.seeds = st.seeds || []; st.genre = st.genre || "";
    v.innerHTML = `<p class="kicker">Discover</p><h2>Who to try next</h2>${spinner("Loading your artists…")}`;
    const top = (await api("/api/stats/top?by=minutes")).artists;
    const genres = [...new Set(top.flatMap((a) => a.genres))].sort();
    const qs = new URLSearchParams();
    st.seeds.forEach((a) => qs.append("seed", a));
    if (st.genre && !st.seeds.length) qs.set("genre", st.genre);
    const full = st.seeds.length >= 5;
    v.innerHTML = `<p class="kicker">Discover</p><h2>Who to try next</h2>
      <div class="toolbar" style="flex-wrap:wrap;gap:8px"><label class="muted" for="dc-genre">Genre</label>
        <select id="dc-genre"><option value="">Any genre</option>${genres.map((g) => `<option ${g === st.genre ? "selected" : ""}>${esc(g)}</option>`).join("")}</select></div>
      <label class="muted" for="dc-search">Pick up to 5 artists you love to find more like them${st.genre ? ` (searching your ${esc(st.genre)} artists)` : ""}.</label>
      <div class="seed-picker">
        <div class="seed-chips">${st.seeds.map((a) => `<span class="seed-chip">${esc(a)}<button type="button" data-unseed="${esc(a)}" aria-label="Remove ${esc(a)}">&times;</button></span>`).join("")}</div>
        <div class="seed-search"><input id="dc-search" type="search" autocomplete="off" role="combobox" aria-expanded="false" aria-controls="dc-sugg"
          placeholder="${full ? "5 picked. Remove one to add another" : "Search your artists…"}" ${full ? "disabled" : ""}>
          <ul id="dc-sugg" class="seed-sugg" role="listbox" hidden></ul></div>
      </div>
      <div id="dc-out">${spinner("Ranking candidates from real similar-artist data…")}${skeleton(6)}</div>`;
    $("#dc-genre").addEventListener("change", (e) => { st.genre = e.target.value; rerender(); });
    v.querySelectorAll("[data-unseed]").forEach((b) => b.addEventListener("click", () => {
      st.seeds = st.seeds.filter((x) => x !== b.dataset.unseed); rerender();
    }));
    // Autocomplete: every artist in your uploaded history, names starting with what you typed first, most played first.
    const input = $("#dc-search", v), list = $("#dc-sugg", v);
    let seq = 0, items = [], active = -1;
    const pick = (a) => { if (!st.seeds.includes(a) && st.seeds.length < 5) st.seeds = [...st.seeds, a]; rerender(); };
    const paint = () => {
      list.hidden = !items.length; input.setAttribute("aria-expanded", String(!!items.length));
      list.innerHTML = items.map((x, i) => `<li role="option" id="dc-opt-${i}" aria-selected="${i === active}" data-pick="${esc(x.artist)}"
        class="${i === active ? "active" : ""}"><span>${esc(x.artist)}</span><span class="muted">${fmt(x.plays)} plays</span></li>`).join("");
      if (active >= 0) input.setAttribute("aria-activedescendant", `dc-opt-${active}`); else input.removeAttribute("aria-activedescendant");
    };
    input.addEventListener("input", async () => {
      const q = input.value.trim(), mine = ++seq;
      if (!q) { items = []; active = -1; paint(); return; }
      const res = await api(`/api/artists?${new URLSearchParams({ q, ...(st.genre ? { genre: st.genre } : {}) })}`).catch(() => []);
      if (mine !== seq) return;  // a newer keystroke already answered
      items = res.filter((x) => !st.seeds.includes(x.artist)); active = items.length ? 0 : -1; paint();
    });
    input.addEventListener("keydown", (e) => {
      if (e.key === "ArrowDown" && items.length) { e.preventDefault(); active = (active + 1) % items.length; paint(); }
      else if (e.key === "ArrowUp" && items.length) { e.preventDefault(); active = (active - 1 + items.length) % items.length; paint(); }
      else if (e.key === "Enter" && active >= 0) { e.preventDefault(); pick(items[active].artist); }
      else if (e.key === "Escape") { items = []; paint(); }
    });
    list.addEventListener("mousedown", (e) => { const li = e.target.closest("[data-pick]"); if (li) { e.preventDefault(); pick(li.dataset.pick); } });
    input.addEventListener("blur", () => { items = []; paint(); });
    // Plain similarity results come back in well under a second; Claude's notes take a few seconds more.
    // So show the plain list now and swap in the AI version when (and if) it arrives.
    const out = $("#dc-out", v);
    const basis = st.seeds.length ? `Similar to ${st.seeds.map(esc).join(", ")}.` : st.genre ? `Based on your ${esc(st.genre)} artists.` : "Based on what you play now.";
    const draw = (r, aiPending) => {
      out.innerHTML = `<p class="muted">${basis} ${r.ai ? "Ranked and explained by Claude, which can only pick from real similar-artist data."
          : aiPending ? `Ranked by similarity. ${aiNote("Claude is writing notes. They'll appear here in a few seconds.")}`
          : "Ranked by similarity."}</p>
        ${r.items.length ? `<div class="grid">${r.items.map((c) => `<article class="ghost"><div class="artist-head">${avatar(c.artist)}<h3>${esc(c.artist)}</h3></div>
          <p>${esc(c.why)}</p>${c.tracks?.length ? `<p class="sub">Start with: ${c.tracks.map(esc).join(" · ")}</p>` : ""}
          <p><a href="https://open.spotify.com/search/${encodeURIComponent(c.artist)}" target="_blank" rel="noopener noreferrer">Open in Spotify ↗</a></p></article>`).join("")}</div>`
          : empty(st.seeds.length || st.genre ? "No new artists found for that. Similar-artist data may not be looked up yet for those artists, or LASTFM_API_KEY isn't set."
            : "No recommendations yet. Similar-artist data is still being looked up, or LASTFM_API_KEY isn't set.")}`;
      fillAvatars(out);
    };
    const plain = await api(`/api/recommendations?${qs}&ai=false`);
    draw(plain, plain.items.length > 0);
    if (!plain.items.length) return;
    const smart = await api(`/api/recommendations?${qs}&ai=true`).catch(() => null);
    if (!out.isConnected) return;  // you moved on (new picks, another page) while the AI was thinking
    draw(smart?.ai ? smart : plain, false);
  },

  async songs(v) {
    // Swipe: one recommended song at a time. Drag the card, press ← / →, or use the buttons. A like raises that
    // artist and genre in your recommendations; passes lower them, gently (the weights are in backend/taste.py).
    // The server never deals a song you've swiped or already listen to. The demo is read-only, so swipes made there
    // stay on this page (st.local) instead of being saved.
    const st = VIEWS.songs;
    if (st.gen !== sessionGen) { st.gen = sessionGen; st.local = new Set(); }
    const key = (c) => `${c.artist}\t${c.track}`.toLowerCase();
    const head = `<p class="kicker">Swipe</p><h2>Like it or pass</h2>`;
    const demoNote = me.is_demo ? `<p class="muted">This is the shared demo, so your swipes stay on this page. Sign up to save them and tune your recommendations.</p>` : "";
    v.innerHTML = `${head}${spinner("Dealing your songs…")}`;

    const deck = [], dealt = new Set(), tally = { like: 0, pass: 0 };
    let reason = null, filling = null, saving = Promise.resolve(), busy = false;
    let refocus = null;  // the button you pressed, focused again on the next card so keyboard users keep their place

    // Top the deck up from the server. It only deals songs not swiped yet, so first wait for the saves in flight;
    // cards still in hand come back too, and `dealt` drops them.
    const refill = () => (filling ||= (async () => {
      await saving;
      const r = await api("/api/swipe/next?n=10");
      for (const c of r.cards) {
        if (!dealt.has(key(c)) && !st.local.has(key(c))) { dealt.add(key(c)); deck.push(c); }
      }
      reason = r.cards.length ? "done" : r.reason;  // nothing new among the cards dealt: the demo ran out
    })().finally(() => { filling = null; }));

    const EMPTY = {
      no_history: `<h3>Nothing to deal yet</h3><p>Swipe picks songs from artists similar to the ones you play.
        <a href="/social/you" data-link>Upload your Spotify history</a> and your first cards will be waiting.</p>`,
      no_data: `<h3>Still listening around</h3><p>Similar-artist data for your library is still being looked up.
        Check back in a few minutes.</p>`,
      done: `<h3>That's the whole stack, for now</h3><p>You've been through every song we can find from artists
        like yours. Your likes already re-ranked <a href="/explore/discover" data-link>Discover</a>. Have a look, or
        come back once you've listened a little more.</p>`,
    };

    const art = (c) => c.image
      ? `<img class="swipe-img" src="${esc(c.image)}" alt="" referrerpolicy="no-referrer" draggable="false">`
      : avatar(c.artist, "xl");

    function draw() {
      if (!v.isConnected) return;
      const c = deck[0];
      const score = tally.like || tally.pass ? `<p class="muted swipe-tally">${fmt(tally.like)} liked · ${fmt(tally.pass)} passed</p>` : "";
      if (!c) {
        v.innerHTML = filling ? `${head}${spinner("Dealing more songs…")}`
          : `${head}<div class="empty swipe-empty">${EMPTY[reason] || EMPTY.done}</div>${score}`;
        return;
      }
      const because = c.because?.length ? `Because you play ${c.because.join(" and ")}` : "A new artist for you";
      const listen = `https://open.spotify.com/search/${encodeURIComponent(`${c.artist} ${c.track}`)}`;
      v.innerHTML = `${head}${demoNote}
        <div class="swipe">
          <div class="swipe-stage">
            ${deck[1] ? '<div class="swipe-card swipe-under" aria-hidden="true"></div>' : ""}
            <article class="swipe-card" id="swipe-card" aria-roledescription="song card"
              aria-label="${esc(`${c.track} by ${c.artist}`)}">
              <span class="swipe-stamp like" aria-hidden="true">Like</span>
              <span class="swipe-stamp pass" aria-hidden="true">Pass</span>
              <div class="swipe-art">${art(c)}</div>
              <p class="kicker">${esc(because)}</p>
              <h3 class="swipe-track">${esc(c.track)}</h3>
              <p class="swipe-artist">${esc(c.artist)}${c.album ? ` · ${esc(c.album)}` : ""}</p>
              ${c.genre ? `<span class="badge">${esc(c.genre)}</span>` : ""}
            </article>
          </div>
          <div class="swipe-actions">
            <button class="btn swipe-pass" type="button" data-dir="pass" aria-keyshortcuts="ArrowLeft">← Pass</button>
            <button class="btn primary" type="button" data-dir="like" aria-keyshortcuts="ArrowRight">Like →</button>
          </div>
          <p class="muted swipe-hint">Drag the card, press ← or →, or use the buttons.
            <a href="${listen}" target="_blank" rel="noopener noreferrer">Listen on Spotify ↗</a></p>
          ${score}
        </div>`;
      v.querySelectorAll("[data-dir]").forEach((b) => b.addEventListener("click", () => {
        refocus = b.dataset.dir; decide(b.dataset.dir);
      }));
      if (refocus) $(`[data-dir="${refocus}"]`, v)?.focus();
      refocus = null;
      fillAvatars(v);
      drag($("#swipe-card", v));
    }

    function decide(dir) {
      const c = deck[0];
      if (busy || !c) return;
      busy = true;
      deck.shift();
      tally[dir]++;
      if (me.is_demo) st.local.add(key(c));
      else {
        const body = { track: c.track, artist: c.artist, album: c.album, direction: dir,
                       track_id: c.track_id, artist_id: c.artist_id, album_id: c.album_id };
        saving = saving.then(() => api("/api/swipe", { method: "POST", headers: { "Content-Type": "application/json" },
                                                         body: JSON.stringify(body) }).catch((e) => toast(e.message)));
      }
      if (deck.length <= 2) refill().then(() => { if (!busy && !deck.length) draw(); }).catch((e) => toast(e.message));
      const card = $("#swipe-card", v);
      const done = () => { busy = false; draw(); };
      if (!card || matchMedia("(prefers-reduced-motion: reduce)").matches) { done(); return; }
      card.classList.add(`out-${dir}`);
      setTimeout(done, 200);
    }

    // Drag the card sideways; let go past the threshold to decide. Vertical drags still scroll the page.
    function drag(card) {
      if (!card) return;
      const THRESHOLD = 100;
      let startX = null, dx = 0;
      card.addEventListener("dragstart", (e) => e.preventDefault());  // the browser's own image drag would cancel ours
      const set = (x) => {
        card.style.transform = x ? `translateX(${x}px) rotate(${x / 18}deg)` : "";
        card.style.setProperty("--like", Math.max(0, Math.min(1, x / THRESHOLD)));
        card.style.setProperty("--pass", Math.max(0, Math.min(1, -x / THRESHOLD)));
      };
      card.addEventListener("pointerdown", (e) => {
        if (e.button !== 0 || busy) return;
        startX = e.clientX; dx = 0;
        card.setPointerCapture(e.pointerId);
        card.classList.add("dragging");
      });
      card.addEventListener("pointermove", (e) => { if (startX !== null) { dx = e.clientX - startX; set(dx); } });
      const release = () => {
        if (startX === null) return;
        startX = null;
        card.classList.remove("dragging");
        if (Math.abs(dx) >= THRESHOLD) decide(dx > 0 ? "like" : "pass");
        else set(0);
      };
      card.addEventListener("pointerup", release);
      card.addEventListener("pointercancel", release);
    }

    // ← and → anywhere on the page, unless you're typing (the chat box) or a dialog is open. The listener removes
    // itself once you've left this page.
    if (st.onKey) document.removeEventListener("keydown", st.onKey);
    st.onKey = (e) => {
      if (!v.isConnected) { document.removeEventListener("keydown", st.onKey); return; }
      if (e.altKey || e.ctrlKey || e.metaKey || e.shiftKey || e.repeat) return;
      if (e.target.closest?.("input, textarea, select, [contenteditable], dialog")) return;
      if (e.key === "ArrowRight") { e.preventDefault(); decide("like"); }
      else if (e.key === "ArrowLeft") { e.preventDefault(); decide("pass"); }
    };
    document.addEventListener("keydown", st.onKey);

    await refill();
    draw();
  },

  async artists(v) {
    // Guess who you've played most in the last 30 days, then see who it really was (from Spotify's recent plays).
    const st = VIEWS.artists;
    st.guesses = st.guesses || [];
    const head = `<p class="kicker">Guess</p><h2>Who have you been playing lately?</h2>`;
    const refreshBtn = (label) => `<button class="btn small" type="button" data-refresh>${esc(label)}</button>`;
    const wireRefresh = () => v.querySelectorAll("[data-refresh]").forEach((b) => b.addEventListener("click", () => {
      sessionStorage.setItem(AFTER_SPOTIFY, location.pathname);
      connectSpotify(b);
    }));
    const day = (iso) => new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric" });
    let info;
    try { info = await api("/api/spotify/guess"); }
    catch (e) {
      if (e.status !== 404) throw e;
      v.innerHTML = `${head}<div class="empty"><p>This game uses your recent plays from Spotify.</p>
        <p>${refreshBtn("Connect Spotify")}</p></div>`;
      wireRefresh();
      return;
    }
    const basis = `${fmt(info.plays)} play${info.plays === 1 ? "" : "s"} since ${day(info.since)}
      ${info.tracked_since && new Date(info.tracked_since) > new Date(info.since) ? `(tracked from ${day(info.tracked_since)})` : ""}.
      Last pulled from Spotify ${info.fetched_at ? ago(info.fetched_at) : "a while ago"}.`;
    const intro = `${head}<p class="muted">Rank the artists you think you've played most in the last
      ${fmt(info.window_days)} days, then reveal who it really was. Every play counts, however short.</p>
      <div class="toolbar guess-basis"><span class="muted">Based on ${basis}</span>${refreshBtn("Refresh from Spotify")}</div>
      <p class="muted guess-note">${info.auto_sync
        ? "Your plays sync from Spotify on their own every few minutes."
        : "Spotify only shares your last 50 plays at a time. Reconnect once and they'll sync on their own from then on."}</p>`;
    if (!info.plays) {
      v.innerHTML = `${intro}${empty(`No plays from the last ${fmt(info.window_days)} days yet. Refresh from Spotify to pull in your latest.`)}`;
      wireRefresh();
      return;
    }

    const showForm = () => {
      v.innerHTML = `${intro}<form class="card guess-form" id="guess-form" novalidate>
          <ol class="guess-inputs">${Array.from({ length: info.max_guesses }, (_, i) => `<li><label>
            <span class="guess-num">#${i + 1}</span><input name="g" maxlength="300" autocomplete="off" spellcheck="false"
              aria-label="Your number ${i + 1} artist" placeholder="${i ? "Artist (optional)" : "Artist"}" value="${esc(st.guesses[i] || "")}"></label></li>`).join("")}</ol>
          <p class="auth-error" id="guess-error" role="alert"></p>
          <button class="btn primary" type="submit">Reveal my top artists</button>
        </form>`;
      wireRefresh();
      const form = $("#guess-form", v);
      form.addEventListener("submit", async (e) => {
        e.preventDefault();
        const typed = [...form.querySelectorAll("input")].map((i) => i.value.trim());
        st.guesses = typed;
        const artists = typed.filter(Boolean);
        const err = $("#guess-error", v);
        if (!artists.length) { err.textContent = "Type at least one artist."; return; }
        const btn = form.querySelector("button[type=submit]");
        btn.disabled = true; err.textContent = "";
        try {
          showResult(await api("/api/spotify/guess", { method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ artists }) }));
        } catch (e2) { err.textContent = e2.message; btn.disabled = false; }
      });
    };

    const showResult = (r) => {
      const n = r.guesses.length;
      const verdict = (g) => g.exact ? `<span class="badge hot">✓ spot on</span>`
        : g.in_top ? `<span class="badge hot">in your top ${fmt(n)} · really #${fmt(g.rank)}</span>`
        : g.rank ? `<span class="badge">really #${fmt(g.rank)}</span>`
        : `<span class="badge">not played lately</span>`;
      const guessed = new Set(r.guesses.filter((g) => g.artist).map((g) => g.artist));
      v.innerHTML = `${intro}
        <div class="guess-score"><b>${fmt(r.in_top)}/${fmt(n)}</b>
          <span>in your real top ${fmt(n)}${r.exact ? ` · ${fmt(r.exact)} in the exact spot` : ""}</span></div>
        <div class="grid two">
          <section><h2>Your guess</h2><ol class="quick-list guess-list">${r.guesses.map((g) => `<li class="${g.in_top ? "hit" : "miss"}">
            <b>${esc(g.artist || g.guess)}</b><br><span class="muted">${g.plays ? `${fmt(g.plays)} play${g.plays === 1 ? "" : "s"}` : "0 plays"}</span>
            ${verdict(g)}</li>`).join("")}</ol></section>
          <section><h2>Who it really was</h2><ol class="quick-list guess-list actual">${r.actual.map((a) => `<li value="${esc(a.rank)}"
            class="${guessed.has(a.artist) ? "hit" : ""}"><b>${esc(a.artist)}</b>
            <span class="muted">· ${fmt(a.plays)} play${a.plays === 1 ? "" : "s"}</span>${guessed.has(a.artist) ? ` <span class="badge hot">you guessed</span>` : ""}</li>`).join("")}</ol>
            ${r.artists > r.actual.length ? `<p class="muted">and ${fmt(r.artists - r.actual.length)} more artists.</p>` : ""}</section>
        </div>
        <div class="toolbar"><button class="btn" type="button" id="guess-again">Guess again</button></div>`;
      wireRefresh();
      $("#guess-again", v).addEventListener("click", showForm);
    };
    showForm();
  },

  async compare(v) {
    const st = VIEWS.compare;
    v.innerHTML = `<p class="kicker">Friend comparison</p><h2>Taste compatibility</h2>
      <p class="muted">Ask a friend for their share code (it's on their You page) and paste it here.
        Yours is on <a href="/social/you" data-link>your You page</a>.</p>
      <form class="inline" id="cmp-form" style="max-width:560px"><input id="cmp-code" placeholder="Friend's share code" required
        maxlength="64" autocomplete="off" spellcheck="false" aria-label="Friend's share code" value="${esc(st.code || "")}">
        <button class="btn primary">Compare</button></form>
      <div id="cmp-out" style="margin-top:24px"></div>`;
    $("#cmp-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const out = $("#cmp-out"), code = $("#cmp-code").value.trim();
      st.code = code;  // kept for this visit only, never stored
      if (!/^[A-Za-z0-9_-]{16,64}$/.test(code)) {
        out.innerHTML = empty("That doesn't look like a share code. It's 16 to 64 letters, digits, - and _.");
        return;
      }
      try {
        const c = await api(`/api/compare?${new URLSearchParams({ code })}`);
        out.innerHTML = `<div class="compat">${fmt(c.compatibility)}%</div><p>compatible: <b>${esc(c.a)}</b> &amp; <b>${esc(c.b)}</b> share ${fmt(c.shared_count)} artists
          (${fmt(c.only_a)} only ${esc(c.a)}, ${fmt(c.only_b)} only ${esc(c.b)}).</p>
          <div class="grid" style="grid-template-columns: repeat(auto-fit, minmax(min(100%, 380px), 1fr))">
          <section><h3>Shared artists</h3><table><thead><tr><th>Artist</th><th class="num">${esc(c.a)}</th><th class="num">${esc(c.b)}</th></tr></thead><tbody>
            ${c.shared.map((s) => `<tr><td>${esc(s.artist)}</td><td class="num">${fmt(s.a_share)}%</td><td class="num">${fmt(s.b_share)}%</td></tr>`).join("")}</tbody></table></section>
          <section><h3>Who got who into what</h3><table><tbody>
            ${c.intros.map((i) => `<tr><td><b>${esc(i.first_by === "a" ? c.a : c.b)}</b> found <b>${esc(i.artist)}</b> first</td><td class="num">${fmt(i.days_ahead)} days ahead</td></tr>`).join("") || "<tr><td>You found everything together.</td></tr>"}
          </tbody></table>
          <h3 style="margin-top:20px">Genres</h3><p>${esc(c.a)}: ${c.genres_a.map((g) => `<span class="badge">${esc(g)}</span>`).join(" ")}</p>
          <p>${esc(c.b)}: ${c.genres_b.map((g) => `<span class="badge">${esc(g)}</span>`).join(" ")}</p></section></div>`;
      } catch (err) { out.innerHTML = empty(esc(err.message)); }
    });
  },

  async local(v) {
    const draw = (tags) => {
      $("#local-list").innerHTML = tags.length ? `<table><thead><tr><th>Artist</th><th>City</th><th class="num">your plays</th><th></th></tr></thead><tbody>
        ${tags.map((t) => `<tr><td>${esc(t.artist)}</td><td>${esc(t.city)}</td><td class="num">${fmt(t.plays)}</td>
        <td class="num"><button class="btn small" data-del="${esc(t.id)}">remove</button></td></tr>`).join("")}</tbody></table>` : empty("Tag the local artists you listen to and build your own scene map.");
      v.querySelectorAll("[data-del]").forEach((b) => b.addEventListener("click", async () => {
        try { draw(await api(`/api/local/${encodeURIComponent(b.dataset.del)}`, { method: "DELETE" })); }
        catch (err) { toast(err.message); }
      }));
    };
    const artists = (await stat("top", "&by=plays")).artists;
    v.innerHTML = `<p class="kicker">Local scene</p><h2>Your local scene</h2><p class="muted">Tag artists from your area. Local music is more personal than any algorithm.</p>
      <form class="toolbar" id="local-form"><input id="la" list="artist-list" placeholder="Artist" maxlength="300" required>
        <datalist id="artist-list">${artists.map((a) => `<option value="${esc(a.artist)}">`).join("")}</datalist>
        <input id="lc" placeholder="City (e.g. Athens, OH)" maxlength="120" required><button class="btn primary">Tag as local</button></form>
      <div id="local-list"></div>`;
    $("#local-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const form = e.currentTarget;
      try {
        draw(await api("/api/local", { method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ artist: $("#la").value, city: $("#lc").value }) }));
        form.reset();
      } catch (err) { toast(err.message); }
    });
    draw(await api("/api/local"));
  },

  async mixtape(v) {
    v.innerHTML = `<p class="kicker">Side B</p><h2>Rediscovery Mixtape</h2>
      <p class="muted">Songs you loved, played to death and never skipped, then quietly stopped playing.</p>
      <div class="toolbar mix-controls">
        <label>Length <input type="range" id="mx-len" min="5" max="30" value="15"> <b id="mx-len-v">15</b></label>
        <label>Gone at least <input type="range" id="mx-gone" min="1" max="24" value="6"> <b id="mx-gone-v">6</b> mo</label>
        <label class="check"><input type="checkbox" id="mx-ai" checked> AI liner notes</label>
      </div>
      <div id="mx-out">${spinner("Rewinding…")}</div>
      <section class="section" id="mx-saved"></section>`;
    let tape = null;
    const draw = async () => {
      $("#mx-len-v").textContent = $("#mx-len").value; $("#mx-gone-v").textContent = $("#mx-gone").value;
      $("#mx-out").innerHTML = spinner("Rewinding…");
      const mine = ++drawSeq, base = `/api/mixtape?length=${$("#mx-len").value}&months_gone=${$("#mx-gone").value}`;
      tape = await api(`${base}&ai=false`);
      if (mine !== drawSeq) return;
      if (!tape.tracks.length) { $("#mx-out").innerHTML = empty("Nothing you loved has gone quiet that long. Try a shorter gap."); return; }
      const wantAi = $("#mx-ai").checked;
      paint(wantAi);
      if (!wantAi) return;
      // Claude takes a few seconds; the plain tape is already on screen, so swap the AI one in when it's ready.
      const smart = await api(`${base}&ai=true`).catch(() => null);
      if (mine !== drawSeq || !$("#mx-out")?.isConnected) return;  // sliders moved or you left the page
      if (smart?.ai) tape = smart;
      paint(false);
    };
    let drawSeq = 0;
    const paint = (aiPending) => {
      $("#mx-out").innerHTML = `${aiPending ? `<p class="muted">${aiNote("Here's the tape. Claude is writing liner notes, which take a few seconds.")}</p>` : ""}
        ${cassette(tape.title, tape.tracks, tape.ai ? "liner notes by AI" : "")}
        <div class="toolbar"><button class="btn primary" id="mx-copy">Copy to Spotify</button>
          <button class="btn" id="mx-save">Save &amp; get share link</button></div>
        ${tape.fresh.length ? `<h3>Bonus: something new</h3><ul class="plain">${tape.fresh.map((f) =>
          `<li><b>${esc(f.track)}</b> · ${esc(f.artist)} <span class="muted">(if you miss ${esc(f.because)})</span></li>`).join("")}</ul>` : ""}`;
      $("#mx-copy").addEventListener("click", () => exportTracks(tape.tracks, "rediscovery-mixtape.txt"));
      $("#mx-save").addEventListener("click", async () => {
        let slug;
        try {
          ({ slug } = await api("/api/mixtape", { method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ title: tape.title, tracks: tape.tracks }) }));
        } catch (err) { toast(err.message); return; }
        const link = `${location.origin}/?mixtape=${encodeURIComponent(slug)}`;
        try { await navigator.clipboard.writeText(link); toast("Saved! Share link copied."); } catch { toast(`Saved: ${link}`); }
        drawSaved();
      });
    };
    const drawSaved = async () => {
      const list = await api("/api/mixtapes");
      $("#mx-saved").innerHTML = list.length ? `<h3>Your saved tapes</h3><ul class="plain">${list.map((m) =>
        `<li><a href="/?mixtape=${esc(encodeURIComponent(m.slug))}" target="_blank" rel="noopener">${esc(m.title)}</a> <span class="muted">${fmt(m.count)} tracks · ${esc(m.created)}</span>
         <button class="btn small" data-del="${esc(m.slug)}">delete</button></li>`).join("")}</ul>` : "";
      v.querySelectorAll("#mx-saved [data-del]").forEach((b) => b.addEventListener("click", async () => {
        try { await api(`/api/mixtape/${encodeURIComponent(b.dataset.del)}`, { method: "DELETE" }); drawSaved(); }
        catch (err) { toast(err.message); } }));
    };
    $("#mx-len").addEventListener("input", () => ($("#mx-len-v").textContent = $("#mx-len").value));
    $("#mx-gone").addEventListener("input", () => ($("#mx-gone-v").textContent = $("#mx-gone").value));
    ["mx-len", "mx-gone", "mx-ai"].forEach((id) => $("#" + id).addEventListener("change", draw));
    await Promise.all([draw(), drawSaved()]);
  },

  async you(v) {
    const p = await api("/api/me");
    const connected = p.spotify || p.spotify_login;
    const who = p.is_demo ? "This is the shared demo, so it's read-only. Sign up to make your own."
      : p.email ? `Logged in as ${esc(p.email)}`
      : p.spotify_login ? "Logged in with Spotify."
      : "Browsing as a guest. Create an account to keep this history.";
    const shareCode = `<section class="section"><h3>Your share code</h3>
        <p class="muted">A friend pastes this on their Compare page to see how your tastes match: the artists you share,
          who found each one first, and your top genres. It shows nothing else and can't change anything.</p>
        <div class="share-row"><div class="keybox">${esc(p.share_code)}</div>
          <button class="btn small" id="share-copy" type="button">Copy</button>
          ${p.is_demo ? "" : '<button class="btn small ghost" id="share-new" type="button">Make a new code</button>'}</div></section>`;
    const spotify = `<section class="section ${connected ? "card done" : ""}"><h3>${connected ? '<span class="check">✓</span> Spotify connected' : "Spotify"}</h3>
        ${connected ? `<p class="muted">Your top songs, artists and playlists are in.</p>`
          : p.extended ? `<p class="muted">Connect Spotify to unlock:</p><ul class="unlock-list"><li>Save your ghosts and mixtapes as real Spotify playlists</li>
              <li>Play songs right inside Liner Notes</li><li>Keep your stats current with your recent plays</li></ul>
              <button class="btn primary spotify-btn" id="you-spotify" type="button">Connect Spotify</button>`
          : `<p class="muted">Connect Spotify for a first look at your top songs, artists, genres and decades.</p>
              <button class="btn primary spotify-btn" id="you-spotify" type="button">Connect Spotify</button>`}</section>`;
    const exportSection = `<section class="section ${p.extended ? "card done" : ""}"><h3>${p.extended ? '<span class="check">✓</span> Extended history uploaded' : "Spotify export"}</h3>
        ${p.extended ? `<p class="muted">Skips are exact. Uploading it again isn't needed.</p>
            <div class="status-row"><button class="btn small" id="you-reset" type="button">Reset and upload again</button></div>`
          : `<p class="muted">${p.has_plays ? "Only basic history so far, so skips are estimated (plays under 30s). Upload your extended history when it arrives." : "Upload your Spotify export to unlock history-based stats."}
              Duplicates are merged automatically.</p>
            <input type="file" id="more" multiple accept=".zip,.json"> <button class="btn" id="more-btn" type="button">Upload</button>`}</section>`;
    const demo = `<section class="section"><h3>Make it yours</h3>
        <p class="muted">Sign up, then upload your own Spotify export or connect Spotify.</p>
        <button class="btn primary" id="you-signup" type="button">Sign up</button></section>`;
    // Accounts with a password can change it. The hidden username field tells password managers which login it is.
    const password = p.email ? `<section class="section"><h3>Password</h3>
        <form class="account-form" id="pw-form">
          <input name="username" type="email" autocomplete="username" value="${esc(p.email)}" hidden readonly>
          <label class="field">Current password<input name="current_password" type="password" autocomplete="current-password" maxlength="256" required></label>
          <label class="field">New password<input name="new_password" type="password" autocomplete="new-password" minlength="${MIN_PASSWORD}" maxlength="256" required></label>
          <label class="field">Confirm new password<input name="confirm" type="password" autocomplete="new-password" maxlength="256" required></label>
          <p class="auth-error" id="pw-error" role="alert"></p>
          <div class="status-row"><button class="btn primary" type="submit">Change password</button>
            <span class="muted">At least ${MIN_PASSWORD} characters. Your other devices get logged out.</span></div>
        </form></section>` : "";
    const data = `<section class="section"><h3>Your data</h3>
        <p class="muted">Export files are read, then thrown away: only the plays and playlists in them are kept.
          Download everything stored about you, or delete all of it for good.</p>
        <div class="status-row"><a class="btn" href="/api/me/export" download>Download my data</a>
          ${p.is_demo ? "" : '<button class="btn danger" id="del" type="button">Delete everything</button>'}
          ${p.is_demo || p.is_guest ? "" : '<button class="btn ghost" id="out-all" type="button">Log out everywhere</button>'}
          <button class="btn ghost" id="out" type="button">Log out</button></div></section>`;
    v.innerHTML = `<h2>${esc(p.name)}</h2><p class="muted">${who}</p>${shareCode}
      ${p.is_demo ? demo : spotify + exportSection}${password}${data}`;

    $("#share-copy").addEventListener("click", async () => {
      try { await navigator.clipboard.writeText(p.share_code); toast("Share code copied."); }
      catch { toast("Couldn't copy it. Select the code and copy it yourself."); }
    });
    twoStep($("#share-new"), "Click again: the old code stops working", async () => {
      await api("/api/me/share-code", { method: "POST" });
      toast("New share code made. The old one no longer works.");
      rerender();
    });
    $("#you-signup")?.addEventListener("click", () => openAuth("signup"));
    $("#you-spotify")?.addEventListener("click", (e) => connectSpotify(e.currentTarget));
    $("#more-btn")?.addEventListener("click", () => { const f = $("#more").files; if (f.length) upload(f, p.name); });
    twoStep($("#you-reset"), "Click again to clear your history", async () => {
      await api("/api/me/reset", { method: "POST" });
      await dataChanged();
      toast("History cleared. Upload your export again.");
      rerender();
    });
    $("#pw-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = e.currentTarget, err = $("#pw-error", f), btn = f.querySelector("button[type=submit]");
      if (!f.reportValidity()) return;
      if (f.new_password.value !== f.confirm.value) { err.textContent = "The new passwords don't match."; f.confirm.focus(); return; }
      btn.disabled = true; err.textContent = "";
      try {
        await api("/api/auth/password", { method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ current_password: f.current_password.value, new_password: f.new_password.value }) });
        f.reset();
        toast("Password changed. Your other devices were logged out.");
      } catch (problem) { err.textContent = problem.message; }
      btn.disabled = false;
    });
    twoStep($("#out-all"), "Click again to log out every device", async () => {
      await api("/api/auth/logout-all", { method: "POST" });
      leaveSession("Logged out everywhere.");
    });
    $("#out").addEventListener("click", () => $("#logout-btn").click());  // same guest "save your data" check
    twoStep($("#del"), "Click again to delete everything for good", async () => {
      await api("/api/me", { method: "DELETE" });
      leaveSession("Everything was deleted.");
    });
  },
};

function cassette(title, tracks, tag) {
  return `<article class="cassette"><header><span class="reel"></span><h3>${esc(title)}</h3><span class="reel"></span></header>
    ${tag ? `<p class="kicker">${esc(tag)}</p>` : ""}
    <ol class="tracklist">${tracks.map((t) => `<li><div><b>${esc(t.track)}</b> · ${esc(t.artist)}
      <span class="badge">${esc(t.era)}</span></div><p class="note">${esc(t.note)}</p></li>`).join("")}</ol></article>`;
}

async function showShared(slug) {
  $("#landing").hidden = true;
  const v = $("#shared"); v.hidden = false;
  try {
    const m = await api(`/api/mixtape/${encodeURIComponent(slug)}`);
    v.innerHTML = `<p class="kicker">A mixtape from ${esc(m.by)} · ${esc(m.created)}</p>${cassette(m.title, m.tracks, "")}
      <div class="toolbar"><button class="btn primary" id="sh-copy">Copy to Spotify</button>
      <a class="btn ghost" href="/">Make your own</a></div>`;
    $("#sh-copy").addEventListener("click", () => exportTracks(m.tracks, "mixtape.txt"));
  } catch (e) { v.innerHTML = empty(esc(e.message)) + '<a class="btn ghost" href="/">Liner Notes</a>'; }
}

// ---------- Chat with your data ----------
// Claude answers from your plays (server-side tools); the conversation lives in this tab only.
// It is cleared whenever the account changes (log in, log out, guest, delete), so no one sees another account's chat.
const chatHistory = [];
let chatGen = 0, resetChat = () => {};
const MAX_CHAT_MESSAGES = 40;  // the most the server takes per question (it reads the latest few)

// The latest messages, starting with a question as the API requires.
function recentChat() {
  const h = chatHistory.slice(-MAX_CHAT_MESSAGES);
  while (h.length && h[0].role !== "user") h.shift();
  return h;
}

// Claude can open a page for you; only paths of this app's own pages are followed.
const isAppPath = (path) => typeof path === "string" && /^\/(?!\/)/.test(path) && !!parseRoute(path);

function initChat() {
  const panel = $("#chat"), fab = $("#chat-fab"), log = $("#chat-log"), form = $("#chat-form"), input = $("#chat-input");
  const open = () => { panel.hidden = false; fab.setAttribute("aria-expanded", "true"); input.focus(); };
  const close = () => { panel.hidden = true; fab.setAttribute("aria-expanded", "false"); fab.focus(); };
  fab.addEventListener("click", open);
  $("#chat-close").addEventListener("click", close);
  panel.addEventListener("keydown", (e) => { if (e.key === "Escape") close(); });
  const hello = log.innerHTML;
  resetChat = () => {
    chatGen++;  // answers still on the way belong to the old account: drop them
    chatHistory.length = 0; log.innerHTML = hello; input.value = ""; panel.hidden = true;
    fab.setAttribute("aria-expanded", "false"); $("#chat-send").disabled = false;
  };
  const add = (cls, html) => {
    const d = document.createElement("div"); d.className = `msg ${cls}`; d.innerHTML = html;
    log.append(d); log.scrollTop = log.scrollHeight; return d;
  };
  const ask = async (q) => {
    q = q.trim(); if (!q) return;
    $(".chat-hello", log)?.remove();
    add("user", esc(q));
    chatHistory.push({ role: "user", content: q });
    const wait = add("bot", '<span class="typing" aria-label="Thinking"><i></i><i></i><i></i></span>');
    $("#chat-send").disabled = true;
    const gen = chatGen;
    try {
      const r = await api("/api/chat", { method: "POST", headers: { "Content-Type": "application/json" },
                                         body: JSON.stringify({ messages: recentChat() }) });
      if (gen !== chatGen) return;
      chatHistory.push({ role: "assistant", content: r.reply });
      const opens = (r.actions || []).filter((a) => a.type === "open" && isAppPath(a.path));
      wait.innerHTML = md(r.reply) + opens.map((a) => `<span class="opened">Opened ${esc(a.label)} →</span>`).join("<br>");
      if (opens.length) navigate(opens[0].path);
    } catch (e) {
      if (gen !== chatGen) return;
      chatHistory.pop();  // let them ask again
      wait.classList.add("error"); wait.textContent = e.message || "Something went wrong. Try again.";
    }
    $("#chat-send").disabled = false;
    log.scrollTop = log.scrollHeight;
  };
  form.addEventListener("submit", (e) => { e.preventDefault(); const q = input.value; input.value = ""; input.style.height = ""; ask(q); });
  input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); form.requestSubmit(); } });
  input.addEventListener("input", () => { input.style.height = ""; input.style.height = `${Math.min(input.scrollHeight, 120)}px`; });
  log.addEventListener("click", (e) => { const b = e.target.closest(".chat-try .btn"); if (b) ask(b.textContent); });
}

// ---------- Boot ----------
["f-start", "f-end", "f-genre"].forEach((id) => $("#" + id).addEventListener("change", rerender));
(async () => {
  initLanding();
  initChat();
  const sharedSlug = new URLSearchParams(location.search).get("mixtape");
  if (sharedSlug) { showShared(sharedSlug); return; }  // a shared mixtape is public: no login needed
  await migrateLegacyKey();
  await refreshMe();
  refreshCorner();
  readReturnParams();
  route();
})();
