// Unit tests for frontend/lib.js, the helpers every piece of data on the page goes through.
// Run: node --test tests/frontend/   (also run by tests/test_frontend_assets.py)
import { test } from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { Worker } from "node:worker_threads";

const require = createRequire(import.meta.url);
const LIB = require.resolve("../../frontend/lib.js");
const { esc, md, spotifyErrorMessage, resetTokenFrom, SPOTIFY_ERRORS } = require(LIB);

// Runs md(input) in a worker thread and resolves to its running time in ms, or Infinity if it didn't finish
// within limitMs (the worker is then stopped). A hang can't freeze the test run this way.
function timeMd(input, limitMs) {
  return new Promise((resolve, reject) => {
    const worker = new Worker(
      `const { parentPort, workerData } = require("node:worker_threads");
       const { md } = require(workerData.lib);
       const start = performance.now(); md(workerData.input); parentPort.postMessage(performance.now() - start);`,
      { eval: true, workerData: { lib: LIB, input } });
    const timer = setTimeout(() => { worker.terminate(); resolve(Infinity); }, limitMs);
    worker.once("message", (ms) => { clearTimeout(timer); worker.terminate(); resolve(ms); });
    worker.once("error", (e) => { clearTimeout(timer); reject(e); });
  });
}

// Payloads that have broken real Markdown renderers and escapers.
const XSS = [
  "<script>alert(1)</script>",
  "<img src=x onerror=alert(1)>",
  "<svg/onload=alert(1)>",
  '"><script>alert(1)</script>',
  "'><img src=x onerror=alert(1)>",
  "[click](javascript:alert(1))",
  "![x](javascript:alert(1))",
  "<a href=\"javascript:alert(1)\">x</a>",
  "**<img src=x onerror=alert(1)>**",
  "`<script>alert(1)</script>`",
  "*<iframe src=//evil.example>*",
  "| <b onmouseover=alert(1)>x</b> | y |\n|---|---|\n| <script> | z |",
  "- <style>*{}</style>\n- <object data=x>",
  "# <h1>title</h1>",
  "&lt;script&gt;alert(1)&lt;/script&gt;",
  "<<script>script>alert(1)<</script>/script>",
  "<scr<script>ipt>alert(1)</scr</script>ipt>",
  "<!--<script>alert(1)//-->",
  "<math><mtext><table><mglyph><style><img src=x onerror=alert(1)>",
  "javascript:alert(1)",
  "data:text/html,<script>alert(1)</script>",
];

const ALLOWED_TAGS = new Set(["p", "br", "b", "i", "code", "ul", "ol", "li", "table", "thead", "tbody", "tr", "th",
  "td"]);

// Every tag md() emits must be one it writes itself: known, and with no attributes at all.
function assertOnlySafeTags(html) {
  for (const m of html.matchAll(/<\/?([^\s>/]+)([^>]*)>/g)) {
    assert.ok(ALLOWED_TAGS.has(m[1]), `unexpected tag <${m[1]}> in ${html}`);
    assert.equal(m[2].trim(), "", `attributes on <${m[1]}> in ${html}`);
  }
}

test("esc escapes every character that can end text or a quoted attribute", () => {
  assert.equal(esc(`<a href='x' title="y">&</a>`), "&lt;a href=&#39;x&#39; title=&quot;y&quot;&gt;&amp;&lt;/a&gt;");
  assert.equal(esc(null), "");
  assert.equal(esc(undefined), "");
  assert.equal(esc(0), "0");
  assert.equal(esc(false), "false");
  for (const p of XSS) assert.doesNotMatch(esc(p), /[<>"']/);
});

test("esc is idempotent only through its own entities", () => {
  assert.equal(esc("&amp;"), "&amp;amp;"); // already-escaped text is shown as typed, not unescaped
});

test("md renders the Markdown it supports", () => {
  assert.equal(md("**bold** and *it* and `code`"), "<p><b>bold</b> and <i>it</i> and <code>code</code></p>");
  assert.equal(md("- one\n- two"), "<ul><li>one</li><li>two</li></ul>");
  assert.equal(md("1. one\n2. two"), "<ol><li>one</li><li>two</li></ol>");
  assert.equal(md("# Title\nline"), "<p><b>Title</b><br>line</p>");
  assert.equal(md("| a | b |\n|---|---|\n| 1 | 2 |"),
    "<table><thead><tr><th>a</th><th>b</th></tr></thead><tbody><tr><td>1</td><td>2</td></tr></tbody></table>");
  assert.equal(md(""), "");
  assert.equal(md(null), "");
});

test("md never lets markup, links or images through", () => {
  for (const p of XSS) {
    const html = md(p);
    assertOnlySafeTags(html);
    assert.doesNotMatch(html, /<(a|img|script|svg|iframe|style|object|math)\b/i, p);  // escaped text is inert
  }
});

test("md and esc hold up against random input", async () => {
  // A small seeded PRNG, so a failure can be reproduced.
  let seed = 20261204;
  const rand = (n) => { seed = (seed * 1103515245 + 12345) % 2147483648; return seed % n; };
  const alphabet = ["<", ">", "\"", "'", "&", "*", "**", "`", "|", "-", "#", "1.", " ", "\n", "a", "b", "script",
    "img", "=", "/", ":", "javascript", "(", ")", "[", "]", "!", String.fromCharCode(0), String.fromCharCode(0x202e)];
  const samples = [];
  for (let i = 0; i < 4000; i++) {
    let s = "";
    for (let j = rand(60); j > 0; j--) s += alphabet[rand(alphabet.length)];
    samples.push(s);
  }
  // All of them in one worker first: if any made md() hang, this fails instead of freezing the run.
  assert.ok(await timeMd(samples.join("\n\n"), 10000) < 10000, "md hung on random input");
  for (const s of samples) {
    assertOnlySafeTags(md(s));
    assert.doesNotMatch(esc(s), /[<>"']/);
  }
});

test("md always finishes, even on lines that only look like a table or a list", async () => {
  // "| a | b" without a closing pipe once made md() loop forever, freezing the tab.
  for (const s of ["|", "| a", "| Song | Plays", " |x", "|\n|", "| a | b\n| c | d |", "- ", "1.", "* ", "#"]) {
    assert.ok(await timeMd(s, 2000) < 2000, `md hung on ${JSON.stringify(s)}`);
  }
  assert.equal(md("| Song | Plays"), "<p>| Song | Plays</p>");
  assert.equal(md("| a | b\n| c | d |"), "<p>| a | b</p><table><thead><tr><th>c</th><th>d</th></tr></thead><tbody></tbody></table>");
  assert.equal(md("text\n| a | b |"), "<p>text</p><table><thead><tr><th>a</th><th>b</th></tr></thead><tbody></tbody></table>");
});

test("md stays fast on hostile input (no catastrophic regex backtracking)", async () => {
  const n = 50000;
  const inputs = ["*".repeat(n), "**".repeat(n / 2) + "x", "|" + " ".repeat(n), "|" + "-|".repeat(n / 2) + "x",
    " ".repeat(n) + "|", "`".repeat(n), "*a".repeat(n / 2), "- ".repeat(n / 2), "1. ".repeat(n / 3),
    "#".repeat(n) + " x", ("| a ".repeat(50) + "|\n").repeat(200), "|\n".repeat(n / 2), ("| x\n").repeat(n / 4)];
  for (const s of inputs) {
    const ms = await timeMd(s, 3000);
    assert.ok(ms < 1500, `md took ${ms} ms on ${JSON.stringify(s.slice(0, 20))}...`);
  }
});

test("Spotify errors are looked up, never reflected", () => {
  for (const [code, message] of Object.entries(SPOTIFY_ERRORS)) assert.equal(spotifyErrorMessage(code), message);
  for (const code of ["<script>alert(1)</script>", "unknown", "", null, undefined, 42, "__proto__", "constructor",
    "toString", "hasOwnProperty", "valueOf"]) {
    assert.equal(spotifyErrorMessage(code), SPOTIFY_ERRORS.failed, String(code));
  }
});

test("reset tokens are read from the fragment or the query, and must look like tokens", () => {
  const token = "A".repeat(21) + "b_c-" + "9".repeat(18); // 43 characters, like the server's
  assert.equal(resetTokenFrom(`#reset=${token}`, ""), token);
  assert.equal(resetTokenFrom("", `?reset=${token}`), token);
  assert.equal(resetTokenFrom(`#reset=${token}`, "?reset=" + "Z".repeat(43)), token); // the fragment wins
  assert.equal(resetTokenFrom("#reset=" + "x".repeat(20), ""), "x".repeat(20));
  assert.equal(resetTokenFrom("#reset=" + "x".repeat(128), ""), "x".repeat(128));
  for (const bad of ["x".repeat(19), "x".repeat(129), "abc<script>defghijklmnop", "javascript:alert(1)xxxxxx",
    "a b c d e f g h i j k l m", "%3Cscript%3Exxxxxxxxxxxxxxxx", "aaaaaaaaaaaaaaaaaaaa\n", ""]) {
    assert.equal(resetTokenFrom(`#reset=${encodeURIComponent(bad)}`, ""), null, bad);
    assert.equal(resetTokenFrom("", `?reset=${encodeURIComponent(bad)}`), null, bad);
  }
  assert.equal(resetTokenFrom("", ""), null);
  assert.equal(resetTokenFrom(undefined, null), null);
  assert.equal(resetTokenFrom("#other=1", "?x=2"), null);
});
