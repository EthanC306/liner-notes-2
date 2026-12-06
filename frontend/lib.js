// Pure helpers for app.js: no DOM, no network, so tests/frontend can run them in Node.
// In the browser they're on window.LinerNotes; in Node, require("./lib.js").
(function (root) {
  "use strict";

  const ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };

  // HTML-escape any value so it's safe as element text or inside a quoted attribute. Every piece of data the
  // page shows (song and artist names from uploads, Claude's replies, error messages) goes through this.
  function esc(s) {
    return String(s ?? "").replace(/[&<>"']/g, (c) => ESCAPES[c]);
  }

  // A small, safe Markdown renderer for chat replies: the text is escaped first, then only bold, italic, code,
  // lists, tables and paragraphs are turned into HTML. No links, images or raw HTML can come through.
  // Every branch below consumes at least one line, so the loop always ends (a line that only looks like the start
  // of a table, "| a | b" with no closing pipe, once made it spin forever).
  const TABLE_ROW = /^\s*\|.*\|\s*$/, LIST_ITEM = /^\s*([-*]|\d+\.)\s+/;
  function md(src) {
    const inline = (s) => esc(s).replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<i>$2</i>");
    const out = [], lines = String(src ?? "").replace(/\r/g, "").split("\n");
    for (let i = 0; i < lines.length;) {
      const l = lines[i];
      if (TABLE_ROW.test(l)) {  // table
        const rows = [];
        while (i < lines.length && TABLE_ROW.test(lines[i])) rows.push(lines[i++]);
        const cells = (r) => r.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
        const body = rows.filter((r) => !/^\s*\|[\s:|-]+\|\s*$/.test(r));
        if (!body.length) continue;
        const [head, ...rest] = body;
        out.push(`<table><thead><tr>${cells(head).map((c) => `<th>${inline(c)}</th>`).join("")}</tr></thead><tbody>${
          rest.map((r) => `<tr>${cells(r).map((c) => `<td>${inline(c)}</td>`).join("")}</tr>`).join("")}</tbody></table>`);
      } else if (LIST_ITEM.test(l)) {  // list
        const ordered = /^\s*\d+\./.test(l), items = [];
        while (i < lines.length && LIST_ITEM.test(lines[i])) items.push(lines[i++].replace(LIST_ITEM, ""));
        const tag = ordered ? "ol" : "ul";
        out.push(`<${tag}>${items.map((x) => `<li>${inline(x)}</li>`).join("")}</${tag}>`);
      } else if (!l.trim()) { i++; }
      else {  // paragraph, up to a blank line, a table or a list (headings become bold lines)
        const para = [lines[i++]];
        while (i < lines.length && lines[i].trim() && !TABLE_ROW.test(lines[i]) && !LIST_ITEM.test(lines[i])) {
          para.push(lines[i++]);
        }
        out.push(`<p>${para.map((x) => inline(x.replace(/^#+\s*(.*)$/, "**$1**"))).join("<br>")}</p>`);
      }
    }
    return out.join("");
  }

  // The server reports Spotify login problems as a short code (?spotify_error=expired), never as text, so a
  // crafted link can't put words on the page. Unknown codes get the generic message.
  const SPOTIFY_ERRORS = {
    cancelled: "Spotify connection was cancelled.",
    expired: "That Spotify login expired. Try connecting again.",
    browser: "That Spotify login was started in a different browser or tab. Try connecting again here.",
    session: "You logged out or switched accounts while connecting. Try connecting again.",
    denied: "Spotify refused access. While the app is in Development Mode, your Spotify account has to be added " +
      "as a user in the app's Spotify developer dashboard (5 users max).",
    rate_limited: "Spotify is rate limiting us. Wait a minute and connect again.",
    unreachable: "Couldn't reach Spotify. Try again.",
    failed: "Spotify didn't accept the login. Try connecting again.",
    identity: "Spotify didn't say who you are. Try again.",
  };

  function spotifyErrorMessage(code) {
    return Object.prototype.hasOwnProperty.call(SPOTIFY_ERRORS, code) ? SPOTIFY_ERRORS[code] : SPOTIFY_ERRORS.failed;
  }

  // The token in a password-reset link: #reset=<token>, or ?reset=<token> in emails sent before the fragment was
  // used. Anything that isn't shaped like a token is ignored.
  function resetTokenFrom(hash, search) {
    const fromHash = new URLSearchParams(String(hash || "").replace(/^#/, "")).get("reset");
    const token = fromHash || new URLSearchParams(String(search || "")).get("reset");
    return token && /^[A-Za-z0-9_-]{20,128}$/.test(token) ? token : null;
  }

  const api = { esc, md, spotifyErrorMessage, resetTokenFrom, SPOTIFY_ERRORS };
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.LinerNotes = Object.freeze(api);
})(typeof globalThis !== "undefined" ? globalThis : this);
