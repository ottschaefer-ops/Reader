// Keep the whole text of each article in the feeds, so Reader can show it
// without opening the site.
//
// usage: full_text.mjs <dir> [seconds]   (<dir> holds index.json, f/*.xml and x/)
//
// Most feeds carry only the first lines of a story. This fetches each new
// story's own page once, reduces it to its text and pictures with Mozilla's
// Readability (the copy Reader uses), and writes x/<hash of its link>.bin.
// This repository is public, so the files are locked (AES-256-GCM) with a key
// kept in the private sync gist (reader-text-key.json), made here the first
// time. Reader on a device that syncs reads the key from there.
//
// x/index.json: { hash: [first seen, tries, 1 when there's a file] }.
import fs from "node:fs";
import path from "node:path";
import zlib from "node:zlib";
import crypto from "node:crypto";
import { createRequire } from "node:module";

const [dir, seconds = "240"] = process.argv.slice(2);
const require = createRequire(path.join(process.env.JSDOM_DIR || process.cwd(), "x.js"));
const { JSDOM, VirtualConsole } = require("jsdom");
const Readability = createRequire(import.meta.url)(path.resolve("readability.js"));

const SYNC_FILE = "reader-sync.json", KEY_FILE = "reader-text-key.json";
const UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Safari/605.1.15";
const KEEP_MS = 14 * 864e5, TRIES = 5, MIN = 300, GAP_MS = 400;
// A page that fails is tried again after 20 minutes, then ever longer waits.
const due = v => !v || (!v[2] && v[1] < TRIES && Date.now() - v[0] > v[1] ** 2 * 12e5 - 3e5);
const stopAt = Date.now() + Number(seconds) * 1000;
const quiet = new VirtualConsole();
const sleep = ms => new Promise(r => setTimeout(r, ms));

// The app's hash() and linkKey().
const hash = s => { let h = 2166136261; for (let i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 16777619); } return (h >>> 0).toString(36); };
const linkKey = l => { try { const u = new URL(l); const v = /(^|\.)youtube\.com$/.test(u.host) && u.pathname === "/watch" && u.searchParams.get("v"); return (u.host.replace(/^www\./, "") + u.pathname + (v ? "?v=" + v : "")).replace(/\/+$/, "").toLowerCase(); } catch { return ""; } };

async function gh(p, token, opt = {}) {
  const r = await fetch("https://api.github.com" + p, { ...opt, headers: { Authorization: "Bearer " + token, Accept: "application/vnd.github+json", "User-Agent": "reader-text" }, signal: AbortSignal.timeout(30000) });
  if (!r.ok) throw new Error("gist HTTP " + r.status);
  return r.json();
}
async function textKey(token) {
  let id = "";
  for (let page = 1; page <= 10 && !id; page++) {
    const l = await gh(`/gists?per_page=100&page=${page}`, token);
    id = (l.find(g => g.files && g.files[SYNC_FILE]) || {}).id || "";
    if (l.length < 100) break;
  }
  if (!id) return null;
  const f = (await gh("/gists/" + id, token)).files[KEY_FILE];
  if (f) { const k = Buffer.from(JSON.parse(f.content).k, "base64"); if (k.length !== 32) throw new Error("bad key"); return k; }
  const k = crypto.randomBytes(32);
  await gh("/gists/" + id, token, { method: "PATCH", body: JSON.stringify({ files: { [KEY_FILE]: { content: JSON.stringify({ k: k.toString("base64") }) } } }) });
  return k;
}
export function lock(key, obj) {
  const iv = crypto.randomBytes(12), c = crypto.createCipheriv("aes-256-gcm", key, iv);
  return Buffer.concat([iv, c.update(zlib.gzipSync(JSON.stringify(obj), { level: 9 })), c.final(), c.getAuthTag()]);
}

function storiesIn(xml) {
  const doc = new JSDOM(xml, { contentType: "text/xml", virtualConsole: quiet }).window.document, out = [];
  for (const e of [...doc.getElementsByTagName("item"), ...doc.getElementsByTagName("entry")]) {
    const kids = [...e.children], text = (...n) => (kids.find(c => n.includes(c.localName)) || {}).textContent?.trim() || "";
    let link = text("link");
    if (e.localName === "entry") link = (kids.find(c => c.localName === "link" && (c.getAttribute("rel") || "alternate") === "alternate") || { getAttribute: () => "" }).getAttribute("href") || "";
    if (!/^https?:/.test(link) && /^https?:/.test(text("guid"))) link = text("guid");
    if (!/^https?:/.test(link)) continue;
    out.push({ link, title: text("title"), full: text("encoded") || text("content"), ts: Date.parse(text("pubDate", "published", "updated", "date")) || 0 });
  }
  return out;
}

const OK = new Set("p br a strong b em i u ul ol li blockquote h2 h3 h4 h5 img figure figcaption pre code span div small sup sub hr table thead tbody tr td th".split(" "));
const GONE = /^(script|style|iframe|object|embed|form|input|button|noscript|svg|link|meta|video|audio)$/;
// Site furniture, not pictures of the story.
const JUNK_PIC = /\/themes\/|\/(authors?|avatars?|badges?)\/|gravatar|badge|pixel|tracking|\.svg(\?|$)/i;
const norm = t => (t || "").replace(/\W+/g, " ").trim().toLowerCase();
// Only plain text tags, links and pictures stay. (Reader checks it all again.)
function slim(html, base, title) {
  const body = new JSDOM(html, { url: base, virtualConsole: quiet }).window.document.body;
  const walk = node => {
    for (const el of [...node.children]) {
      const tag = el.localName;
      if (!OK.has(tag)) { if (GONE.test(tag)) el.remove(); else { walk(el); el.replaceWith(...el.childNodes); } continue; }
      const url = { a: "href", img: "src" }[tag];
      let u = ""; if (url) try { u = new URL(el.getAttribute(url) || "", base).href; } catch {}
      const alt = tag === "img" ? el.getAttribute("alt") : "", tiny = tag === "img" && +(el.getAttribute("width") || 999) < 120;
      for (const a of [...el.attributes]) el.removeAttribute(a.name);
      if (/^https?:/.test(u) && !(tag === "img" && (JUNK_PIC.test(u) || tiny))) el.setAttribute(url, u); else if (tag === "img") { el.remove(); continue; }
      if (alt) el.setAttribute("alt", alt);
      walk(el);
    }
  };
  walk(body);
  // Shop links and buttons that sites tack on.
  for (const el of body.querySelectorAll("p, h2, h3, h4, div, a")) {
    const t = el.textContent.replace(/\s+/g, " ").trim(); if (t.length > 90 || !el.parentElement) continue;
    if (/^worth checking out on amazon:?$/i.test(t) && el.nextElementSibling && /^(ul|ol)$/.test(el.nextElementSibling.localName)) { el.nextElementSibling.remove(); el.remove(); }
    else if (/^(FTC: We use (income earning )?(auto )?affiliate links\.?( More\.)?|Subscribe now|Share|Leave a comment|Subscribe|-->)$/i.test(t)) el.remove();
  }
  const h = body.querySelector("h2, h3");
  if (h && norm(h.textContent) === norm(title)) h.remove();
  for (let again = true; again;) { again = false; for (const el of body.querySelectorAll("p, div, span, figure, li, ul, ol, h2, h3, h4, h5, a, strong, em, b, i")) if (!el.textContent.trim() && !el.querySelector("img")) { el.remove(); again = true; } }
  return { html: body.innerHTML.replace(/\s+/g, " ").trim(), n: body.textContent.replace(/\s+/g, " ").trim().length };
}
async function pageOf(link) {
  const r = await fetch(link, { headers: { "User-Agent": UA, Accept: "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5", "Accept-Language": "en-US,en;q=0.9" }, signal: AbortSignal.timeout(20000) });
  if (!r.ok) throw new Error("HTTP " + r.status);
  if (!/html/.test(r.headers.get("content-type") || "")) throw new Error("not a page");
  return { url: r.url, html: (await r.text()).slice(0, 6_000_000) };
}
async function articleOf(s) {
  // A feed that carries the whole story needs no trip to the site.
  const github = /^github\.com\//.test(s.k);
  if (s.full.length > 3000 || github) { const own = slim(s.full, s.link, s.title); if (own.n > 2500 || github) return own; }
  const { url, html } = await pageOf(s.link);
  const doc = new JSDOM(html.replace(/<script\b(?![^>]*ld\+json)[\s\S]*?<\/script>/gi, "").replace(/<style\b[\s\S]*?<\/style>/gi, ""), { url, virtualConsole: quiet });
  for (const e of doc.window.document.querySelectorAll('[class*="author-bio" i], [class*="author-box" i], [class*="about-author" i], [class*="author-card" i], [class*="post-author" i], [class*="newsletter" i], [class*="related-posts" i]')) if (e.textContent.length < 1500) e.remove();
  const got = new Readability(doc.window.document, { charThreshold: 400 }).parse();
  doc.window.close();
  return got && got.content ? slim(got.content, url, s.title) : { html: "", n: 0 };
}

const box = path.join(dir, "x"), list = path.join(box, "index.json");
fs.mkdirSync(box, { recursive: true });
let had = {}; try { had = JSON.parse(fs.readFileSync(list, "utf8")); } catch {}
const key = process.env.TEXT_KEY ? Buffer.from(process.env.TEXT_KEY, "base64") : process.env.GIST_TOKEN ? await textKey(process.env.GIST_TOKEN) : null;
if (!key) { console.log("text: no sync gist yet"); process.exit(0); }

const now = Date.now(), want = new Map();
const feeds = new Set(Object.values(JSON.parse(fs.readFileSync(path.join(dir, "index.json"), "utf8")).feeds).map(f => f.file).filter(Boolean));
for (const f of feeds) try {
  // Reader keeps 60 stories of a feed at most.
  for (const s of storiesIn(fs.readFileSync(path.join(dir, f), "utf8")).sort((a, b) => b.ts - a.ts).slice(0, 60)) { const k = linkKey(s.link); if (k && !want.has(k)) want.set(k, { ...s, k, id: hash(k) }); }
} catch (e) { console.log("text: can't read", f, String(e).slice(0, 80)); }

const live = new Set([...want.values()].map(s => s.id)), index = {};
for (const [id, v] of Object.entries(had)) if (live.has(id) || now - v[0] < KEEP_MS) index[id] = v; else fs.rmSync(path.join(box, id + ".bin"), { force: true });
const todo = new Map(); // site -> its stories, newest first
for (const s of [...want.values()].sort((a, b) => b.ts - a.ts)) {
  if (!due(index[s.id])) continue;
  const site = s.k.split("/")[0]; (todo.get(site) || todo.set(site, []).get(site)).push(s);
}
// One story at a time from each site, with a pause between.
const tally = {};
await Promise.all([...todo].map(async ([site, stories]) => {
  const t = tally[site] = { want: stories.length, ok: 0, short: 0, failed: 0, chars: [], why: "" };
  let shut = 0;
  for (const s of stories) {
    if (Date.now() > stopAt) break;
    const v = index[s.id] ||= [now, 0, 0]; v[1]++;
    // No text to be had: an empty file, so Reader links to the site at once.
    const none = () => { fs.writeFileSync(path.join(box, s.id + ".bin"), lock(key, { k: s.k, h: "" })); v[1] = TRIES; };
    if (shut >= 3) { none(); t.failed++; continue; }
    try {
      const a = await articleOf(s);
      if (a.n >= MIN) { fs.writeFileSync(path.join(box, s.id + ".bin"), lock(key, { k: s.k, h: a.html })); v[2] = 1; t.ok++; t.chars.push(a.n); }
      else { t.short++; none(); }
      shut = 0;
    } catch (e) {
      t.failed++; t.why = String(e.message || e).slice(0, 60);
      // A site that turns this job away is left alone after three stories.
      if (/HTTP (401|403|451)/.test(t.why)) shut++;
      if (/HTTP (401|403|404|410|451)/.test(t.why)) none();
    }
    await sleep(GAP_MS);
  }
}));
fs.writeFileSync(list, JSON.stringify(index));
for (const [site, t] of Object.entries(tally)) { t.chars.sort((a, b) => a - b); console.log(`text: ${site}: ${t.ok} of ${t.want}${t.short ? `, ${t.short} with no text` : ""}${t.failed ? `, ${t.failed} failed (${t.why})` : ""}${t.chars.length ? `, middle length ${t.chars[t.chars.length >> 1]}` : ""}`); }
console.log(`text: ${Object.values(index).filter(v => v[2]).length} articles kept`);
process.exit(0);
