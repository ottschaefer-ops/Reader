#!/usr/bin/env python3
"""Update Reader's icon count on devices that turned on updates while closed.

usage: push_badge.py out_dir
Runs after fetch_feeds.py. Reads the sync gist (GIST_TOKEN): the push
subscriptions, and "seen", which is the unread count and the newest article of
each feed on the device that last had Reader open. Articles newer than that are
new; when there are more new ones than at the last push, each device gets the
count (unread then + new since) and a notification, sent by webpush.mjs.
reader-prefs.json holds the choices made in the app: muted words, feeds that
don't alert, quiet hours (new articles wait until they end) and the morning
digest, one notification a day with the night's top headlines. With an
ANTHROPIC_API_KEY secret, Claude writes its summary (ai_digest.py), which the
app reads from reader-digest.json. Once an hour in the daytime, when there are
new articles, it also looks for the same story under different headlines
(reader-groups.json), on top of the headline rules below.
The push key pair is made by Reader and kept in the gist (reader-push-key.json).
Nothing is sent without GIST_TOKEN, a repo secret.
"""
import email.utils, hashlib, html, json, os, re, subprocess, sys, time, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(__file__))
from ai_digest import find_groups, summarize  # noqa: E402
from fetch_feeds import fetch, key  # noqa: E402

SYNC_FILE, KEY_FILE, STATE_FILE = "reader-sync.json", "reader-push-key.json", "reader-push-state.json"
PREFS_FILE, DIGEST_FILE, GROUPS_FILE = "reader-prefs.json", "reader-digest.json", "reader-groups.json"
DIGEST_MS, HOUR = 12 * 3600_000, 3600_000
SUBJECT = "https://ottschaefer-ops.github.io/Reader/"


def gh(path, token, body=None, method=None):
    req = urllib.request.Request("https://api.github.com" + path, data=json.dumps(body).encode() if body else None,
        method=method or ("PATCH" if body else "GET"), headers={"Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json", "Content-Type": "application/json", "User-Agent": "reader-push"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def file_text(f, token):
    if not f:
        return ""
    if not f.get("truncated"):
        return f.get("content") or ""
    req = urllib.request.Request(f["raw_url"], headers={"Authorization": "Bearer " + token, "User-Agent": "reader-push"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8")


def now_ms():
    return int(time.time() * 1000)


def find_gist(token):
    for page in range(1, 11):
        lst = gh("/gists?per_page=100&page=%d" % page, token)
        for g in lst:
            if SYNC_FILE in (g.get("files") or {}):
                return g["id"]
        if len(lst) < 100:
            break
    return None


def parse_ts(s):
    s = (s or "").strip()
    if not s:
        return None
    try:
        d = email.utils.parsedate_to_datetime(s)
    except Exception:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return int(d.timestamp() * 1000)


def link_key(link):
    # The app's linkKey: host without www, then the path, no trailing slash, lower case.
    try:
        u = urllib.parse.urlsplit(link)
        if not u.netloc:
            return ""
        # Every YouTube video has the same path, so its v= counts too.
        v = urllib.parse.parse_qs(u.query).get("v", [""])[0] if re.search(r"(^|\.)youtube\.com$", u.netloc.lower()) and u.path == "/watch" else ""
        return (u.netloc.lower().removeprefix("www.") + (u.path or "/") + ("?v=" + v if v else "")).rstrip("/").lower()
    except Exception:
        return ""


# Sponsored posts and shopping deals: the same rules as the app.
AD = re.compile(r"^\W*(sponsored|sponsor|advertorial|advertisement|paid post|paid content|promoted)\b", re.I)
AD_TEXT = re.compile(r"^\W*(sponsored (post|content|article)|this (post|article|story) is sponsored|paid post|advertisement\b)", re.I)
DEAL = re.compile(r"^\W*deals?:|\bdeals:|(\$\d[\d,.]*|\b\d+%) off\b|\bsave (up to )?(\$\d|\d+%)|\bbest\b.*\bdeals\b|\bdeals (right now|still|from|today|of the (day|week)|this week|under|you can)\b|\b(lowest|record[- ]low|all-time low) (price\b|\$\d)|\b(holiday|massive|big|steep)\b.*\bdiscounts\b|^(grab|get|snag|score)\b.*\$\d", re.I)
CAR = re.compile(r"\b(rivian|porsche|r[123][st]?|tesla|lucid|ev|evs)\b", re.I)


def is_hidden(it, prefs):
    t = it["title"]
    return bool((prefs.get("ads", True) and it.get("ad")) or (prefs.get("deals", True) and DEAL.search(t) and not CAR.search(t))
                or has_word(plain(t), prefs.get("mute") or []))


def plain_text(h):
    h = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", h[:20000])
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", h))).strip()


def items_of(body):
    root = ET.fromstring(body)
    name = lambda e: e.tag.rsplit("}", 1)[-1].lower()
    def kid(e, *names):
        for n in names:
            for c in e:
                if name(c) == n and (c.text or "").strip():
                    return c.text.strip()
        return ""
    out = []
    for e in root.iter():
        n = name(e)
        if n == "entry":
            link = ""
            for c in e:
                if name(c) == "link" and (c.get("rel") or "alternate") == "alternate":
                    link = c.get("href") or ""
                    break
            ts = parse_ts(kid(e, "published") or kid(e, "updated"))
        elif n == "item":
            link = kid(e, "link")
            guid = kid(e, "guid")
            if not link and guid.startswith("http"):
                link = guid
            ts = parse_ts(kid(e, "pubdate", "date", "published", "updated"))
        else:
            continue
        title = kid(e, "title")
        if ts and (link or title):
            out.append({"k": link_key(link) or title.lower(), "ts": ts, "title": html.unescape(re.sub(r"<[^>]+>", "", title)), "link": link,
                        "text": max((plain_text(kid(e, n)) for n in ("description", "encoded", "summary", "content")), key=len)[:1200]})
            marks = [" ".join(c.itertext()).strip() or c.get("term") or "" for c in e if name(c) in ("creator", "author", "category")]
            last = out[-1]
            last["ad"] = bool(any(AD.search(m) for m in marks) or AD.search(last["title"]) or AD_TEXT.search(last["text"]) or re.search(r"/sponsored\b", link, re.I))
    return out


# The same rules as the app: which headlines are muted, and which are one story.
STOP = set("a an the and or but of to in on at for from by with as is are was were be been it its this that these those you your we our i he she they his her their not no new now how what when why who will can could would should may might just more most than then over under after before into out up down off about has have had do does did get gets here heres there all some any one two first says say said vs via amid still also".split())
GENERIC = set("apple iphone ipad mac macbook ios ipados macos watch airpod siri ai rivian r1 r1s r1t r2 r3 porsche 911 cayenne macan taycan".split())


def plain(t):
    return (t or "").lower().replace("\u2019", "'")


def has_word(text, words):
    return any(re.search(r"(?:^|[\W_])" + re.escape(plain(w)) + r"(?:'?s)?(?![^\W_])", text) for w in words)


def tokens(title):
    t = re.sub(r"'s(?![^\W_])", "", plain(title)).replace("'", "")
    out = set()
    if re.search(r"\bdeals?\b", t):
        return out
    for w in re.findall(r"[^\W_]+(?:\.\d+)*", t):
        if w in STOP or (len(w) < 2 and not w.isdigit()):
            continue
        if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.add(w)
    return out


def same_story(a, b):
    c = a & b
    return len(c) >= 3 and len(c - GENERIC) >= 2 and len(c) / min(len(a), len(b)) >= 0.5


def story_leads(items, extra=()):
    """{article key: key of its story's first article}. extra: lists of keys
    Claude found to be one story; groups that overlap become one."""
    groups, lead, done = [], {}, set()
    for it in sorted(items, key=lambda i: (i["ts"], i["k"])):
        if it["k"] in done:
            continue
        done.add(it["k"])
        host, w = it["k"].split("/")[0], tokens(it["title"])
        for g in groups:
            if it["ts"] - g["ts"] <= 36 * HOUR and host not in g["hosts"] and same_story(g["w"], w):
                g["hosts"].add(host)
                lead[it["k"]] = g["k"]
                break
        else:
            groups.append({"k": it["k"], "ts": it["ts"], "w": w, "hosts": {host}})
            lead[it["k"]] = it["k"]
    first = {}
    for it in items:
        first[it["k"]] = min(first.get(it["k"], (it["ts"], it["k"])), (it["ts"], it["k"]))
    for g in extra:
        tops = {lead[k] for k in g if k in lead}
        if len(tops) > 1:
            top = min(tops, key=lambda k: first[k])
            for k, v in lead.items():
                if v in tops:
                    lead[k] = top
    return lead


def local_time(now, prefs):
    try:
        return datetime.fromtimestamp(now / 1000, ZoneInfo(prefs.get("tz") or "UTC"))
    except Exception:
        return datetime.fromtimestamp(now / 1000, timezone.utc)


def ai_groups(old, everything, prefs, now):
    """reader-groups.json after this round, or None when it stays as it is.
    t: last check, done: articles already checked, groups: [{t, k: keys}]."""
    if not prefs.get("group", bool(prefs)) or not prefs.get("ai", True):
        return None
    if now - (old.get("t") or 0) < 55 * 60_000 or not 6 <= local_time(now, prefs).hour < 22:
        return None
    recent, done = {}, set(old.get("done") or [])
    for i in sorted(everything, key=lambda i: -i["ts"]):
        if now - 36 * HOUR < i["ts"] <= now + HOUR:
            recent.setdefault(i["k"], i)
    arts = [{**i, "new": app_hash(i["k"]) not in done} for i in list(recent.values())[:250]]
    if not any(a["new"] for a in arts):
        return None
    found = find_groups(arts)
    if found is None:
        return {**old, "t": now} if os.environ.get("ANTHROPIC_API_KEY", "").strip() else None
    keep = [g for g in old.get("groups") or [] if now - g["t"] < 10 * 24 * HOUR]
    return {"t": now, "done": [app_hash(a["k"]) for a in arts], "groups": keep + [{"t": now, "k": [arts[i]["k"] for i in g]} for g in found]}


def app_hash(s):
    # The app's hash(): FNV-1a over UTF-16 units, in base 36.
    h, b = 2166136261, s.encode("utf-16-le")
    for i in range(0, len(b), 2):
        h = ((h ^ (b[i] | b[i + 1] << 8)) * 16777619) & 0xFFFFFFFF
    out = ""
    while True:
        h, r = divmod(h, 36)
        out = "0123456789abcdefghijklmnopqrstuvwxyz"[r] + out
        if not h:
            return out


def is_quiet(q, hour):
    a, b = q.get("from", 22), q.get("to", 7)
    return bool(q.get("on")) and (a <= hour < b if a < b else a != b and (hour >= a or hour < b))


def plan(new, unread, everything, marks, prefs, state, seen_t, now, extra=()):
    """What to send now: (payload or None, state to keep, the digest's stories)."""
    base = state.get("n", 0) if state.get("t") == seen_t else 0
    off = set(prefs.get("alertsOff") or [])
    alert = [i for i in new if i["feed"] not in off]
    local = local_time(now, prefs)
    today, count = local.strftime("%Y-%m-%d"), unread + len(new)
    keep = {**state, "t": seen_t, "n": max(base, len(alert))}
    d = prefs.get("digest") or {}
    at = d.get("at", 7)
    if d.get("on") and at <= local.hour < at + 3 and state.get("digest") != today:
        end = int(local.replace(hour=at, minute=0, second=0, microsecond=0).timestamp() * 1000)
        lead, groups = story_leads(everything, extra), {}
        for i in everything:
            if end - DIGEST_MS < i["ts"] <= end:
                groups.setdefault(lead[i["k"]], []).append(i)
        done = lambda g: any((marks.get("l:" + app_hash(i["k"])) or 0) > 0 for i in g)
        left = [sorted(g, key=lambda i: i["ts"]) for g in groups.values() if not done(g)]
        keep["digest"] = today
        if left:
            # Stories several sites ran first, then one per feed, then the newest.
            wide = lambda g: len({i["k"].split("/")[0] for i in g})
            left.sort(key=lambda g: (-wide(g), -g[0]["ts"]))
            used, top, rest = set(), [], []
            for g in left:
                (top if wide(g) > 1 or g[0]["feed"] not in used else rest).append(g)
                used.add(g[0]["feed"])
            top += rest
            body = "\n".join("• " + g[0]["title"][:90] for g in top[:3])
            n = len(left)
            return {"badge": count, "title": "Morning digest: %d %s" % (n, "story" if n == 1 else "stories"), "body": body, "digest": True, "end": end}, keep, top
    if len(alert) <= base or is_quiet(prefs.get("quiet") or {}, local.hour):
        return None, {**keep, "n": base}, []
    title = "1 new article" if len(alert) == 1 else "%d new articles" % len(alert)
    return {"badge": count, "title": title, "body": alert[0]["title"][:180]}, keep, []


def main():
    out = sys.argv[1]
    token = os.environ.get("GIST_TOKEN", "").strip()
    if not token:
        print("push: no GIST_TOKEN secret, skipping")
        return
    gid = find_gist(token)
    if not gid:
        print("push: no sync gist yet")
        return
    files = gh("/gists/" + gid, token).get("files") or {}
    data = json.loads(file_text(files.get(SYNC_FILE), token) or "{}")
    try:
        state = json.loads(file_text(files.get(STATE_FILE), token) or "{}")
    except Exception:
        state = {}
    try:
        vapid = json.loads(file_text(files.get(KEY_FILE), token) or "{}").get("d", "")
    except Exception:
        vapid = ""
    subs = [v["s"] for v in (data.get("subs") or {}).values()
            if isinstance(v, dict) and v.get("ts", 0) > 0 and isinstance(v.get("s"), dict) and v["s"].get("endpoint") and v.get("dead") != v["s"]["endpoint"]]
    # Marks a device sent on closing, before its next full sync.
    data["marks"] = data.get("marks") or {}
    for name, f in files.items():
        if re.match(r"reader-recent-[a-z0-9]+\.json$", name):
            try:
                for k, v in json.loads(file_text(f, token) or "{}").items():
                    if isinstance(v, (int, float)) and abs(v) > abs(data["marks"].get(k) or 0):
                        data["marks"][k] = v
            except Exception:
                pass
    seen = data.get("seen") or {}
    at = seen.get("at") or {}
    r = seen.get("r") if isinstance(seen.get("r"), dict) else {}
    if seen.get("t"):
        newest = max(at.values()) if at else 0
        print("push: last open %d min ago, device %s, app v%s, screen %s, storage %s chars, newest article it has %s min old, last refresh %s min ago: %s of %s feeds failed%s%s%s" % (
            (now_ms() - int(seen["t"])) // 60000, str(r.get("d", "?"))[:4], r.get("v", "<41"), str(r.get("w", "?"))[:12], r.get("ls", "?"),
            (now_ms() - newest) // 60000 if newest else -1, (now_ms() - int(r.get("at") or 0)) // 60000 if r.get("at") else "?",
            r.get("fails", "?"), r.get("n", "?"), (", server: " + str(r["srv"])[:60]) if r.get("srv") else "", (", error: " + str(r["err"])[:60]) if r.get("err") else "", (" (" + str(r["bad"])[:200] + ")") if r.get("bad") else ""))
    if not at:
        print("push: nothing seen yet")
        return

    try:
        with open(os.path.join(out, "index.json")) as fh:
            index = json.load(fh).get("feeds", {})
    except Exception:
        index = {}
    try:
        prefs = json.loads(file_text(files.get(PREFS_FILE), token) or "{}")
    except Exception:
        prefs = {}
    known, fresh, everything, now = set(), {}, [], int(time.time() * 1000)
    for k, f in (data.get("feeds") or {}).items():
        if not isinstance(f, dict) or f.get("ts", 0) <= 0 or not f.get("u") or k not in at:
            continue
        try:
            e = index.get(key(f["u"]))
            if e and e.get("file") and os.path.exists(os.path.join(out, e["file"])):
                body = open(os.path.join(out, e["file"]), "rb").read()
            else:
                body = fetch(f["u"])[1]
            got = items_of(body)
        except Exception as err:
            print("push: skipped a feed:", str(err)[:100])
            continue
        for it in got:
            if it["ts"] >= now + 864e5 or is_hidden(it, prefs):
                continue
            it["feed"], it["source"] = k, f.get("t") or k.split("/")[0]
            everything.append(it)
            if it["ts"] <= at[k]:
                known.add(it["k"])
            else:
                fresh.setdefault(it["k"], it)
    # A story counts once, and not at all if a site already seen ran it.
    try:
        groups = json.loads(file_text(files.get(GROUPS_FILE), token) or "{}")
    except Exception:
        groups = {}
    fresh_groups = ai_groups(groups, everything, prefs, now)
    if fresh_groups:
        groups = fresh_groups
        gh("/gists/" + gid, token, {"files": {GROUPS_FILE: {"content": json.dumps(groups)}}})
    extra = [g["k"] for g in groups.get("groups") or []] if prefs.get("group", bool(prefs)) and prefs.get("ai", True) else []
    lead = story_leads(everything, extra) if prefs.get("group", bool(prefs)) else {}
    told = {lead.get(k, k) for k in known}
    # A story already read on any device isn't new, even when the device that
    # last opened Reader hadn't loaded it yet.
    marks = data.get("marks") or {}
    is_read = lambda it: (marks.get("l:" + app_hash(it["k"])) or 0) > 0
    told |= {lead.get(it["k"], it["k"]) for it in fresh.values() if is_read(it)}
    new = []
    for it in sorted((it for k, it in fresh.items() if k not in known), key=lambda i: i["ts"]):
        g = lead.get(it["k"], it["k"])
        if g not in told:
            told.add(g)
            new.append(it)
    new.reverse()
    payload, keep, stories = plan(new, int(seen.get("n") or 0), everything, data.get("marks") or {}, prefs, state, seen.get("t"), now, extra)
    print("push: %d new since last open, %d at last push, %d devices, %s" % (
        len(new), state.get("n", 0) if state.get("t") == seen.get("t") else 0, len(subs),
        "digest" if payload and payload.get("digest") else "alert" if payload else "nothing to send"))
    send = bool(subs and vapid)
    save = {}
    if payload and payload.get("digest"):
        end, points = payload.pop("end"), summarize(stories)
        if points:
            payload["body"] = "\n".join("• " + p["head"] for p in points[:4])
            save[DIGEST_FILE] = {"content": json.dumps({"end": end, "points": points})}
    if (payload and (send or payload.get("digest"))) or keep.get("digest") != state.get("digest"):
        save[STATE_FILE] = {"content": json.dumps(keep)}
        gh("/gists/" + gid, token, {"files": save})
    if payload and send:
        job = json.dumps({"subs": subs, "payload": json.dumps(payload), "subject": SUBJECT})
        env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "GIST_TOKEN", "GH_TOKEN")}
        ran = subprocess.run(["node", os.path.join(os.path.dirname(__file__), "webpush.mjs")], input=job.encode(), check=False,
                             env={**env, "VAPID_PRIVATE_KEY": vapid}, stdout=subprocess.PIPE)
        lines = ran.stdout.decode("utf-8", "replace").splitlines()
        print("\n".join(l for l in lines if not l.startswith("GONE ")))
        mark_dead(gid, token, {l.split()[1] for l in lines if l.startswith("GONE ")})


def mark_dead(gid, token, gone):
    """Note the sign-ups the push service no longer knows, so they're skipped
    and that device signs up again when it next opens Reader."""
    if not gone:
        return
    f = (gh("/gists/" + gid, token).get("files") or {}).get(SYNC_FILE)
    data, n = json.loads(file_text(f, token) or "{}"), 0
    for v in (data.get("subs") or {}).values():
        end = ((v.get("s") if isinstance(v, dict) else None) or {}).get("endpoint") or ""
        if end and v.get("dead") != end and hashlib.sha256(end.encode()).hexdigest() in gone:
            v["dead"], n = end, n + 1
    if n:
        gh("/gists/" + gid, token, {"files": {SYNC_FILE: {"content": json.dumps(data)}}})
        print("push: %d dead sign-up%s set aside" % (n, "" if n == 1 else "s"))


if __name__ == "__main__":
    main()
