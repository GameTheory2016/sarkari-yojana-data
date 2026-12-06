#!/usr/bin/env python3
"""Find government schemes the app does not have yet, and add the ones the owner approves.

    GEMINI_API_KEY=... python3 backend/new_schemes.py find            # every 3 months
    GEMINI_API_KEY=... python3 backend/new_schemes.py find --dry-run  # print, save nothing
    python3 backend/new_schemes.py apply --proposal backend/proposals/2027-01.json --numbers "1 3"
    python3 backend/new_schemes.py apply --proposal ... --comment-env COMMENT   # numbers from a reply

`find` reads recent Indian news headlines about government schemes (Google
News RSS, free and keyless), asks Gemini (free tier) which of them announce a
scheme the app does not have, or say one of ours was renamed, changed or ended,
then fetches news articles about each new scheme (Bing News RSS gives their
direct links) and has Gemini draft a record from that article text only. A
draft whose amounts are not in the articles, or that has no official
government link, is dropped. Every draft is also checked against the same rules
as Data/merge_schemes.py, so nothing the owner approves can break the data.
The free Gemini key has no Google Search, which is why the news is fetched
here instead. The result is saved as a proposal file plus the text of a
GitHub issue; the workflow opens the issue, and GitHub e-mails the owner.

`apply` adds the approved records to Data/work/_part_added_auto.json. It is
safe to run twice: a record whose id is already in the app is skipped. Renamed,
changed or ended schemes are listed in the issue for information only; the
monthly evidence-checked update handles field changes, and nothing is ever
deleted automatically.
"""
import argparse, datetime, difflib, glob, json, os, re, subprocess, sys, time
import urllib.error, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACK = os.path.join(ROOT, "backend")
sys.path.insert(0, BACK)
import ai_update as AU  # noqa: E402  (model choice, key, helpers)

DATA = os.path.join(ROOT, "Resources", "data", "schemes_en.json")
WORK = os.path.join(ROOT, "Data", "work")
PART = os.path.join(WORK, "_part_added_auto.json")
PROPOSALS = os.path.join(BACK, "proposals")
SEEN = os.path.join(BACK, "state", "proposed_schemes.json")
PORTALS = os.path.join(ROOT, "Data", "GovtOnlinePortals.json")

CATEGORIES = ["Agriculture", "Health", "Education", "Women", "Housing", "Employment",
              "Pension", "Identity", "Utilities", "Business", "Other"]
MAX_NEW = 20            # keep one issue readable
MAX_PER_REGION = 6
STATES_PER_ASK = 4
SEARCH_OK = os.environ.get("NEW_SCHEMES_SEARCH") == "1"   # paid keys only
GROUNDED = 0
REQUESTS = 0
MAX_REQUESTS = int(os.environ.get("NEW_SCHEMES_MAX_REQUESTS", "60"))
FAKE = os.environ.get("NEW_SCHEMES_FAKE", "")   # folder of canned answers, for tests


def load(p, default=None):
    return AU.load(p, default)


def dump(obj, p):
    AU.dump(obj, p)


def norm_name(s):
    s = re.sub(r"\(.*?\)", " ", s.lower())
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    stop = {"scheme", "yojana", "yojna", "the", "of", "for", "and", "a", "an", "mukhyamantri",
            "mukhya", "mantri", "chief", "minister", "pradhan", "pm", "cm", "state", "govt",
            "government", "programme", "program", "abhiyan", "card"}
    return " ".join(w for w in s.split() if w not in stop)


def similar(a, b):
    a, b = norm_name(a), norm_name(b)
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.78


# ---- Gemini ----------------------------------------------------------------

def ask(prompt):
    """Text of one answer, grounded on Google Search when allowed. None on failure."""
    global SEARCH_OK, GROUNDED, REQUESTS
    if FAKE:
        REQUESTS += 1
        p = os.path.join(FAKE, f"{REQUESTS:02d}.txt")
        return open(p, encoding="utf-8").read() if os.path.exists(p) else None
    if REQUESTS >= MAX_REQUESTS or not AU.KEY:
        return None
    if not AU.MODEL:
        AU.MODEL = AU.next_model()
        print(f"  using {AU.MODEL}")
    REQUESTS += 1
    for attempt in range(5):
        if not AU.MODEL or AU.MODEL == "none":
            return None
        body = {"contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.2}}
        if SEARCH_OK:
            body["tools"] = [{"google_search": {}}]
        req = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/{AU.MODEL}:generateContent",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "x-goog-api-key": AU.KEY})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                data = json.load(r)
            cand = data["candidates"][0]
            if (cand.get("groundingMetadata") or {}).get("groundingChunks"):
                GROUNDED += 1
            text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts", [])
                           if not p.get("thought"))
            if not text.strip():
                print(f"  empty answer from {AU.MODEL} (finishReason {cand.get('finishReason')})")
                continue
            return text
        except urllib.error.HTTPError as e:
            msg = e.read()
            quota = sorted(set(re.findall(rb'"quotaId":\s*"([^"]+)"', msg)))
            print(f"  Gemini HTTP {e.code} on {AU.MODEL} (try {attempt + 1})"
                  + (f" quota: {b', '.join(quota).decode()}" if quota else f": {msg[:200]!r}"))
            if SEARCH_OK and e.code in (400, 403, 429):
                # Search grounding has its own quota, which is zero on many
                # free keys, and the error then reads like an ordinary quota
                # error. Ask the same model again without it before moving on.
                print("  asking again without Google Search")
                SEARCH_OK = False
                continue
            if e.code in (404, 429):
                # Retired, or this model's free quota is used up (per day or
                # per minute): every model has its own, so move on rather than
                # wait. When none is left, the run ends quickly.
                AU.MODEL = AU.next_model(AU.MODEL) or "none"
                print(f"  switching to {AU.MODEL}")
                continue
            if e.code in (500, 503) and attempt >= 1:
                # Busy for a while: another model has its own capacity.
                AU.MODEL = AU.next_model(AU.MODEL) or "none"
                print(f"  switching to {AU.MODEL}")
                continue
            if e.code in (429, 500, 503):
                time.sleep(40 * (attempt + 1))
                continue
            return None
        except Exception as e:
            print(f"  Gemini failed on {AU.MODEL} (try {attempt + 1}): {e!r}")
            if attempt >= 1:
                # Two slow answers in a row: this model is overloaded.
                AU.MODEL = AU.next_model(AU.MODEL) or "none"
                print(f"  switching to {AU.MODEL}")
            time.sleep(15)
        finally:
            time.sleep(7)
    print("  giving up on this question")
    return None


def ask_json(prompt):
    text = ask(prompt)
    ans = parse_json(text)
    if text and ans is None:
        print(f"  answer was not JSON: {text[:300]!r}")
    return ans


def parse_json(text):
    if not text:
        return None
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    cands = [m.group(1)] if m else []
    for opener, closer in (("{", "}"), ("[", "]")):
        i, j = text.find(opener), text.rfind(closer)
        if i != -1 and j > i:
            cands.append(text[i:j + 1])
    for c in cands:
        try:
            return json.loads(c)
        except Exception:
            continue
    return None


# ---- checks ----------------------------------------------------------------

def allowed_hosts(records):
    hosts = set()
    for p in (load(PORTALS, {}) or {}).get("portals", []):
        for u in [p.get("url", "")] + (p.get("also_urls") or []):
            h = host(u)
            if h:
                hosts.add(h)
    for r in records:
        for k in ("applyUrl", "formUrl", "portalUrl"):
            h = host(r.get(k, ""))
            if h:
                hosts.add(h)
    return hosts


def host(u):
    m = re.match(r"https?://([^/:?#]+)", u or "")
    return m.group(1).lower().removeprefix("www.") if m else ""


def official(u, hosts):
    h = host(u)
    return bool(h) and (h.endswith((".gov.in", ".nic.in", ".gov")) or h in hosts)


def url_status(u):
    if not u or FAKE:
        return "not checked"
    cmd = ["curl", "-skL", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "25",
           "-A", AU.UA, u]
    try:
        code = subprocess.run(cmd, capture_output=True, text=True, timeout=40).stdout.strip()
    except subprocess.TimeoutExpired:
        code = "000"
    return "opens" if code.startswith("2") else f"did not open from GitHub (code {code}); check it from India"


def problems(r, states, hosts):
    """Same rules as Data/merge_schemes.py, plus the official-link rule."""
    out = []
    for k in ("id", "title", "department", "level", "category", "mode", "brief", "benefit"):
        if not r.get(k):
            out.append(f"missing {k}")
    if r.get("level") == "State" and r.get("state") not in states:
        out.append(f"unknown state '{r.get('state')}'")
    if r.get("level") == "Central" and r.get("state"):
        out.append("Central record with a state")
    if r.get("level") not in ("Central", "State"):
        out.append("bad level")
    if r.get("category") not in CATEGORIES:
        out.append(f"bad category {r.get('category')}")
    if r.get("mode") not in ("online", "offline"):
        out.append("bad mode")
    if r.get("mode") == "online" and not r.get("applyUrl"):
        out.append("online but no applyUrl")
    if r.get("mode") == "offline" and not r.get("submitAt"):
        out.append("offline but no submitAt")
    for k in ("applyUrl", "formUrl", "portalUrl"):
        u = r.get(k, "")
        if u and not official(u, hosts):
            out.append(f"{k} is not an official government address: {u}")
    if r.get("mode") == "online" and not (r.get("applyUrl") or r.get("portalUrl")):
        out.append("no official link at all")
    for k, lo in (("eligibility", 2), ("documents", 3), ("demoSteps", 3)):
        if not isinstance(r.get(k), list) or len(r[k]) < lo:
            out.append(f"{k} needs {lo}+ entries")
    f = r.get("demoFields")
    if not isinstance(f, list) or len(f) < 5 or any(not (x.get("label") and x.get("value")) for x in f):
        out.append("demoFields needs 5+ complete entries")
    return out


# ---- find ------------------------------------------------------------------

# ---- news ------------------------------------------------------------------

NEWS_DAYS = int(os.environ.get("NEW_SCHEMES_NEWS_DAYS", "120"))
CENTRAL_QUERIES = [
    "new government scheme launched apply online India",
    "yojana launched apply online portal",
    "Union Cabinet approves new scheme beneficiaries",
    "PIB scheme launched registration beneficiaries",
    "central scheme renamed OR discontinued OR extended",
]
STATE_QUERY = '"{state}" government new scheme launched apply'


def get(url, timeout=30):
    if FAKE:
        return b""
    cmd = ["curl", "-sL", "--max-time", str(timeout), "-A", AU.UA, url]
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout + 15).stdout
    except subprocess.TimeoutExpired:
        return b""


def rss_items(xml):
    import email.utils
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return []
    out = []
    for it in root.iter("item"):
        d = it.findtext("pubDate") or ""
        try:
            day = email.utils.parsedate_to_datetime(d).date()
        except (TypeError, ValueError):
            day = None
        src = it.find("source")
        out.append({"title": (it.findtext("title") or "").strip(), "link": it.findtext("link") or "",
                    "date": day.isoformat() if day else "", "source": src.text if src is not None else ""})
    return out


def headlines(query):
    """Recent headlines from Google News for one query."""
    if FAKE:
        return load(os.path.join(FAKE, "news.json"), {}).get(query, [])
    import urllib.parse as up
    url = "https://news.google.com/rss/search?" + up.urlencode(
        {"q": f"{query} when:{NEWS_DAYS}d", "hl": "en-IN", "gl": "IN", "ceid": "IN:en"})
    time.sleep(2)
    return rss_items(get(url))


def article_links(query, n=3):
    """Direct article links from Bing News (Google News links need a browser)."""
    if FAKE:
        return load(os.path.join(FAKE, "bing.json"), {}).get(query, [])[:n]
    import urllib.parse as up
    time.sleep(2)
    links = []
    for it in rss_items(get("https://www.bing.com/news/search?" + up.urlencode(
            {"q": query, "format": "rss", "mkt": "en-IN"}))):
        real = up.parse_qs(up.urlparse(it["link"]).query).get("url", [""])[0]
        if real.startswith("http") and real not in links:
            links.append(real)
    return links[:n]


COMMON = set("""scheme schemes yojana yojna abhiyan pradhan mantri mukhyamantri mukhya chief
minister government govt state india indian national new the and for with from launch launched
programme program mission""".split())


def mentions(name, text):
    """True when an article is really about this scheme: most of the distinctive
    words of its name appear in it. News search also returns round-ups and
    unrelated stories, and a draft from those is made up."""
    words = {w for w in re.findall(r"[a-z0-9]{3,}", name.lower()) if w not in COMMON}
    if not words:
        return True
    t = text.lower()
    return sum(1 for w in words if w in t) >= max(1, (len(words) + 1) // 2)


def article_text(url):
    if FAKE:
        p = os.path.join(FAKE, "article.txt")
        return open(p, encoding="utf-8").read() if os.path.exists(p) else ""
    return AU.fetch_text(url)[:12000]


CLASSIFY = """Today is {today}. You help keep a free phone app accurate. The app explains Indian
government schemes that ORDINARY CITIZENS can apply for (cash help, pensions, health cards,
scholarships, loans, subsidies, free services, ID cards).

Below are news headlines from the last few months about {region}, numbered, and the schemes our
app already lists for it.

1. "new": headlines that announce a scheme for citizens which is NOT in our list (launched,
   opened for applications, or a big scheme we are missing). Give its official name.
   Skip events, statistics, schemes only for companies or officials, and our own schemes.
2. "changed": headlines saying one of OUR schemes was renamed or its amount or rules changed.
3. "ended": headlines saying one of OUR schemes was closed or replaced.
Use only what the headlines say. If unsure, leave it out.

OUR LIST (id: title):
{ours}

HEADLINES:
{heads}

Answer only with JSON inside ```json fences:
{{"new": [{{"name": "...", "state": "exact state name from the region, or empty for a Central scheme",
  "headlines": [1, 2]}}],
 "changed": [{{"id": "our id", "change": "what changed", "headline": 3}}],
 "ended": [{{"id": "our id", "evidence": "short reason", "headline": 4}}]}}
"""

DRAFT = """Write one record for a phone app that explains Indian government schemes to ordinary
citizens, many elderly or with little schooling. Today is {today}.

Scheme: {name}
Region: {region}

Use ONLY facts stated in the SOURCE TEXT below (news articles about this scheme). Do not add
amounts, ages, income limits, dates or links that are not in it; where the text is silent, write
the step in general words ("at the office named in the official notice") instead of guessing.

Rules:
- Plain, short English. State amounts exactly as the text gives them ("Rs.1,000 a month").
- "level": "Central" or "State"; "state": {state_rule}.
- "category": one of {cats}.
- "mode": "online" only if the text names the official website to apply on (put it in "applyUrl"
  and "portalUrl", with "portalName" and "applyKind": "form", "service-login", "registration" or
  "service-page"). Otherwise "offline", with "submitAt" set to the office the text names.
- A URL may be used only if it appears in the source text and is a government site. Never a news,
  blog or aggregator site. Put the official site, if the text gives one, in "portalUrl".
- "eligibility": 2 to 6 short lines; "documents": 3 to 8 items (common ones such as Aadhaar card,
  bank passbook and photo are fine when the text gives none); "demoFields": 6 to 8 entries for a
  sample form, each with "label", "value" (an invented person; Aadhaar like "9999 1234 5678") and
  "hint"; "demoSteps": 3 to 6 steps.
- "brief": 2 to 4 sentences: what it gives, who it is for, how to apply. "benefit": one short line.
- "helpline": only if the text gives one. "emoji": one emoji.
- Also "summary_gu": the brief in one simple Gujarati sentence.

Example of the style (another scheme):
{example}

SOURCE TEXT:
{source}

Answer only with the JSON object inside ```json fences, with keys: title, department, level,
state, category, mode, brief, benefit, emoji, eligibility, documents, applyUrl, portalUrl,
applyKind, portalName, formUrl, submitAt, demoFields, demoSteps, helpline, summary_gu.
"""


def needs_research():
    reports = sorted(glob.glob(os.path.join(BACK, "reports", "*.md")))
    reports = [r for r in reports if re.search(r"\d{4}-\d{2}\.md$", r)]
    if not reports:
        return []
    text = open(reports[-1], encoding="utf-8").read()
    m = re.search(r"## Needs research\n(.*?)(\n## |\Z)", text, re.S)
    return re.findall(r"^- (.+)$", m.group(1), re.M) if m else []


def find(dry):
    records = AU.records(load(DATA))
    by_id = {r["id"]: r for r in records}
    states = sorted({r["state"] for r in records if r.get("state")})
    prefix = {}
    for r in records:
        if r.get("state"):
            c = prefix.setdefault(r["state"], {})
            c[r["id"].split("-")[0]] = c.get(r["id"].split("-")[0], 0) + 1
    prefix = {s: max(c, key=c.get) for s, c in prefix.items()}
    hosts = allowed_hosts(records)
    seen = load(SEEN, {"names": []})
    today = datetime.date.today()
    since = (today - datetime.timedelta(days=NEWS_DAYS)).isoformat()

    # 1. Headlines, by region.
    news, seen_titles = {}, set()
    def add(region, items):
        for it in items:
            t = it["title"]
            if t and t not in seen_titles and (not it["date"] or it["date"] >= since):
                seen_titles.add(t)
                news.setdefault(region, []).append(it)
    for q in CENTRAL_QUERIES:
        add("", headlines(q))
    for st in states:
        add(st, headlines(STATE_QUERY.format(state=st)))
    # Keep the headlines that sound like a scheme for citizens, newest first,
    # so every state in a group gets room in one question.
    word = re.compile(r"(?i)scheme|yojana|yojna|launch|apply|portal|registration|benefit|pension|"
                      r"insurance|scholarship|subsid|loan|card|allowance|assistance|stipend|free|"
                      r"cash|incentive|renamed|scrapped|discontinued")
    for region in news:
        keep = sorted((h for h in news[region] if word.search(h["title"])),
                      key=lambda h: h["date"], reverse=True)
        news[region] = keep[:40 if region == "" else 20]
    total = sum(len(v) for v in news.values())
    print(f"headlines: {total} ({len(news.get('', []))} central)")
    if not total:
        print("no headlines could be read; no list this time")
        return 2

    # 2. Which headlines are about schemes we lack, or about ours changing.
    groups = [("Central government (all of India)", [""])]
    for i in range(0, len(states), STATES_PER_ASK):
        groups.append(("State governments of " + ", ".join(states[i:i + STATES_PER_ASK]),
                       states[i:i + STATES_PER_ASK]))
    found, changed, ended, failed = [], [], [], []
    for label, grp in groups:
        heads = [h for st in grp for h in news.get(st, [])][:80]
        if not heads:
            continue
        ours = "\n".join(f"{r['id']}: {r['title']}" for r in records if (r.get("state") or "") in grp)
        listing = "\n".join(f"{i + 1}. {h['title']} ({h['source']}, {h['date']})" for i, h in enumerate(heads))
        print(f"asking: {label} ({len(heads)} headlines)")
        ans = ask_json(CLASSIFY.format(today=today.strftime("%d %B %Y"), region=label,
                                       ours=ours, heads=listing))
        if not isinstance(ans, dict):
            print("  no usable answer")
            failed.append(label)
            continue
        def pick(nums):
            return [heads[n - 1] for n in nums if isinstance(n, int) and 0 < n <= len(heads)]
        for c in (ans.get("new") or [])[:MAX_PER_REGION]:
            st = (c.get("state") or "").strip()
            if grp == [""]:
                st = ""
            else:
                match = [s for s in grp if s.lower() == st.lower()]
                if not match:
                    continue
                st = match[0]
            name = (c.get("name") or "").strip()
            if not name or any(similar(name, r["title"]) for r in records if (r.get("state") or "") == st):
                continue
            if any(similar(name, n) for n in seen["names"]) or any(similar(name, f["name"]) for f in found):
                continue
            found.append({"name": name, "state": st, "heads": pick(c.get("headlines") or [])})
        for c in ans.get("changed") or []:
            if c.get("id") in by_id:
                h = pick([c.get("headline")])
                changed.append({"id": c["id"], "change": c.get("change", ""),
                                "source": h[0]["title"] if h else ""})
        for c in ans.get("ended") or []:
            if c.get("id") in by_id:
                h = pick([c.get("headline")])
                ended.append({"id": c["id"], "evidence": c.get("evidence", ""),
                              "source": h[0]["title"] if h else ""})
    if len(failed) == len(groups):
        # Not one answer: say so loudly (the workflow fails and GitHub
        # e-mails the owner) rather than open an issue that says "nothing new".
        print("Gemini gave no usable answer for any region; no list this time")
        return 2

    # 3. Draft each new scheme from articles about it.
    items, rejected = [], []
    for c in found[:MAX_NEW]:
        st = c["state"]
        region = st or "Central government (all of India)"
        links = article_links(f'"{c["name"]}" {st or "India"} scheme')
        texts = [(u, article_text(u)) for u in links]
        read = [(u, t) for u, t in texts if len(t) > 400]
        texts = [(u, t) for u, t in read if mentions(c["name"], t)]
        if not texts:
            rejected.append((c["name"], st, "no news article about it could be read" if read
                             else "no news article could be read"))
            continue
        source = "\n\n".join(f"[{u}]\n{t}" for u, t in texts)
        example = next((r for r in records if r.get("demoFields") and (r.get("state") or "") == st),
                       records[0])
        ex = {k: example.get(k) for k in ("title", "brief", "benefit", "eligibility", "documents",
                                           "demoFields", "demoSteps")}
        print(f"drafting: {c['name']} ({len(texts)} articles)")
        rec = ask_json(DRAFT.format(
            today=today.strftime("%d %B %Y"), name=c["name"], region=region,
            state_rule=f'exactly "{st}"' if st else 'empty ""', cats=", ".join(CATEGORIES),
            example=json.dumps(ex, ensure_ascii=False, indent=1), source=source[:30000]))
        if not isinstance(rec, dict):
            rejected.append((c["name"], st, "no usable draft"))
            continue
        summary_gu = rec.pop("summary_gu", "")
        rec.pop("sources", None)
        rec["level"] = "State" if st else "Central"
        rec["state"] = st
        base = re.sub(r"[^a-z0-9]+", "-", norm_name(rec.get("title") or c["name"])).strip("-")[:40] or "scheme"
        rid = first_id = (prefix.get(st, "") + "-" + base) if st else base
        n = 2
        while rid in by_id or any(it["record"]["id"] == rid for it in items):
            rid, n = f"{first_id}-{n}", n + 1
        rec["id"] = rid
        rec["emoji"] = rec.get("emoji") or "\U0001F4CB"
        rec["colorHex"] = {"Agriculture": "#2E7D32", "Health": "#C62828", "Education": "#2B52E0",
                           "Women": "#AD1457", "Housing": "#FF6B35", "Employment": "#E65100",
                           "Pension": "#5D4037", "Identity": "#0097A7", "Utilities": "#28A745",
                           "Business": "#6A1B9A"}.get(rec.get("category"), "#455A64")
        rec["lastVerified"] = today.strftime("%B %Y")
        for k in ("applyUrl", "formUrl", "submitAt", "portalName", "helpline", "portalUrl"):
            rec[k] = rec.get(k) or ""
        if rec.get("mode") == "offline":
            rec["applyUrl"] = ""
        # The facts must come from the articles: every link, and every amount
        # in the lines a citizen reads first.
        src_n = AU.norm(source)
        for k in ("applyUrl", "portalUrl", "formUrl"):
            if rec[k] and host(rec[k]) not in src_n:
                rec[k] = ""
        if rec.get("mode") == "online" and not rec["applyUrl"]:
            rec["mode"] = "offline"
            rec["submitAt"] = rec["submitAt"] or "The office named in the official notice of this scheme"
        missing = AU.numbers(rec.get("brief", "") + " " + rec.get("benefit", "")) - AU.numbers(source)
        bad = problems(rec, states, hosts)
        if missing:
            bad.insert(0, "amounts not found in the articles: " + ", ".join(sorted(missing)[:4]))
        if bad:
            rejected.append((c["name"], st, "; ".join(bad[:3])))
            continue
        link = rec.get("applyUrl") or rec.get("portalUrl")
        items.append({"n": len(items) + 1, "record": rec, "summary_gu": summary_gu,
                      "sources": [u for u, _ in texts][:3], "link_check": url_status(link)})

    month = today.strftime("%Y-%m")
    prop = {"failed_regions": failed, "created": today.isoformat(), "model": AU.MODEL,
            "news_headlines": total,
            "grounded_answers": GROUNDED, "requests": REQUESTS, "items": items,
            "changed": changed, "ended": ended,
            "rejected": [dict(name=a, state=b, why=c) for a, b, c in rejected],
            "needs_research": needs_research(), "applied": {}}
    rel = f"backend/proposals/{month}.json"
    body = issue_body(prop, rel, by_id)
    if dry:
        print("\n" + body)
        return 0
    dump(prop, os.path.join(ROOT, rel))
    with open(os.path.join(PROPOSALS, f"{month}.md"), "w", encoding="utf-8") as f:
        f.write(body)
    seen["names"] = (seen["names"] + [it["record"]["title"] for it in items])[-2000:]
    dump(seen, SEEN)
    print(f"saved {rel}: {len(items)} new, {len(changed)} changed, {len(ended)} ended")
    return 0


def issue_body(prop, rel, by_id):
    L = [f"<!-- proposal: {rel} -->",
         "Namaste! Aa 3 mahina nu list chhe: app ma **nathi** evi navi sarkari yojanao, ane je badlai hoy e.",
         "",
         "### ✅ Kevi rite app ma umervi",
         "Aa e-mail no **reply** karo (athva GitHub par comment lakho):",
         "- `apply 1 3 5` — fakt e number vali yojana umerashe",
         "- `apply all` — badhi umerashe",
         "",
         "Je number nahi lakho e app ma nahi jaay. Umeraya pachhi ahiya ✅ no jawab aavshe;",
         "app ma e ek divas ma, ane biji bhasha ma 2–7 divas ma dekhashe.",
         ""]
    if prop.get("news_headlines"):
        L += [f"Aa list chhella 4 mahina na {prop['news_headlines']} samachar parthi bani chhe. "
              "Darek yojana ni vigat e samachar ma lakhelu hoy etli j chhe; "
              "link kholi ne ek vaar joi lejo.", ""]
    if prop.get("failed_regions"):
        L += ["> ⚠️ Aa bhaag mate AI e jawab na aapyo, etle tyani yojanao aa list ma nathi: "
              + "; ".join(prop["failed_regions"]), ""]
    L += [f"## Navi yojanao ({len(prop['items'])})", ""]
    if not prop["items"] and not prop.get("failed_regions"):
        L += (["Aa vakhte pakki vigat vali navi yojana na mali. Samachar ma dekhaayeli yojanao "
               "niche \"nakki na thai shakya\" ma chhe; joie to Claude ne kaho, e tapasi ne umershe.", ""]
              if prop["rejected"] else ["Aa vakhte kai navu na malyu — badhu app ma chhe. 👍", ""])
    for it in prop["items"]:
        r = it["record"]
        where = r["state"] or "Central (aakha India mate)"
        link = r.get("applyUrl") or r.get("portalUrl")
        L += [f"**{it['n']}. {r['title']}** — {where}"]
        if it.get("summary_gu"):
            L += [f"> {it['summary_gu']}"]
        L += [f"- Shu male: {r['benefit']}",
              f"- Kone male: {r['eligibility'][0]}",
              (f"- Link: {link} ({it['link_check']})" if link else f"- Arji kya: {r.get('submitAt', '')}")]
        if it.get("sources"):
            L += ["- Source: " + ", ".join(it["sources"][:3])]
        L += ["<details><summary>Puri vigat</summary>", "", r["brief"], "",
              "**Kone male:**", *[f"- {e}" for e in r["eligibility"]], "",
              "**Documents:**", *[f"- {d}" for d in r["documents"]], "",
              "**Steps:**", *[f"{i + 1}. {s}" for i, s in enumerate(r["demoSteps"])], "",
              "</details>", ""]
    if prop["changed"] or prop["ended"]:
        L += ["## App ni yojanao ma badlaav (jaankari mate)", "",
              "Aa jaate nathi badlatu. Sacha hoy to mane (Claude ne) kaho.", ""]
        for c in prop["changed"]:
            t = by_id.get(c["id"], {}).get("title", c["id"])
            L += [f"- **{t}**: {c.get('change', '')} ({c.get('source', '')})"]
        for c in prop["ended"]:
            t = by_id.get(c["id"], {}).get("title", c["id"])
            L += [f"- ⛔ **{t}** bandh thai hoy evu lage chhe: {c.get('evidence', '')} ({c.get('source', '')})"]
        L += [""]
    if prop["needs_research"]:
        L += ["## Mahina na check ma atkela links", ""] + [f"- {x}" for x in prop["needs_research"]] + [""]
    if prop["rejected"]:
        L += ["<details><summary>Malya pan nakki na thai shakya (official link ke vigat khuti)</summary>", ""]
        L += [f"- {x['name']} ({x['state'] or 'Central'}): {x['why']}" for x in prop["rejected"]]
        L += ["", "</details>", ""]
    L += ["---", f"Model: {prop['model']} · Google Search answers: {prop['grounded_answers']} · "
          f"Requests: {prop['requests']}"]
    return "\n".join(L) + "\n"


# ---- apply -----------------------------------------------------------------

DIGITS = str.maketrans("૦૧૨૩૪૫૬૭૮૯०१२३४५६७८९", "01234567890123456789")


def read_reply(text):
    """('all' | [numbers] | None) from an e-mail reply or comment."""
    lines = []
    for line in (text or "").splitlines():
        if line.startswith(">") or re.match(r"^\s*On .+wrote:\s*$", line) or line.strip() == "--":
            break
        lines.append(line)
    body = "\n".join(lines).translate(DIGITS)
    m = re.search(r"(?i)(apply|એપ્લાય|અપ્લાય|अप्लाई|लागू)(.*)", body, re.S)
    if not m:
        return None
    rest = m.group(2)
    if re.search(r"(?i)\b(all|badhi|badha|sab|sabhi)\b|બધી|બધા|सभी|सब", rest[:60]):
        return "all"
    nums = [int(x) for x in re.findall(r"\d+", rest[:300])]
    return sorted(set(nums)) or None


def apply(proposal, numbers, comment_env, result, flag):
    path = proposal if os.path.isabs(proposal) else os.path.join(ROOT, proposal)
    prop = load(path)
    out = []
    if not prop:
        out.append(f"❌ Proposal file nathi malti: `{proposal}`")
        return finish(out, result, flag, 0)
    want = read_reply(os.environ.get(comment_env, "")) if comment_env else None
    if numbers:
        want = "all" if numbers.strip().lower() == "all" else \
            sorted({int(x) for x in re.findall(r"\d+", numbers.translate(DIGITS))})
    if not want:
        out.append("🤔 Reply ma `apply` ane number na malya. Aam lakho: `apply 1 3` athva `apply all`.")
        return finish(out, result, flag, 0)
    items = {it["n"]: it for it in prop["items"]}
    pick = sorted(items) if want == "all" else want
    existing = {r["id"] for r in AU.records(load(DATA))}
    part = load(PART, {"schemes": []})
    have = {r["id"] for r in part["schemes"]}
    added = []
    for n in pick:
        it = items.get(n)
        if not it:
            out.append(f"- {n}: aa number list ma nathi")
            continue
        rec = it["record"]
        if rec["id"] in existing or rec["id"] in have:
            out.append(f"- {n}. {rec['title']}: pehla thi app ma chhe")
            continue
        part["schemes"].append(rec)
        have.add(rec["id"])
        added.append((n, rec))
    if not added:
        out.insert(0, "Kai navu umervanu nathi.")
        return finish(out, result, flag, 0)
    backup = open(PART, encoding="utf-8").read() if os.path.exists(PART) else None
    dump(part, PART)
    r = subprocess.run([sys.executable, os.path.join(ROOT, "Data", "merge_schemes.py")],
                       capture_output=True, text=True)
    if r.returncode != 0:
        if backup is None:
            os.remove(PART)
        else:
            open(PART, "w", encoding="utf-8").write(backup)
        subprocess.run([sys.executable, os.path.join(ROOT, "Data", "merge_schemes.py")],
                       capture_output=True, text=True)
        errs = [l for l in r.stdout.splitlines() if "ERROR" in l][:5]
        out = ["❌ Data check fail thayo, kai umeryu nathi:"] + [f"- {e.strip()}" for e in errs]
        return finish(out, result, flag, 0)
    stamp = datetime.date.today().isoformat()
    for n, rec in added:
        prop["applied"][str(n)] = stamp
    dump(prop, path)
    out = ["✅ App ma umerai gai:"] + [f"- {n}. {rec['title']}" for n, rec in added] + \
          ["", "App ma kale sudhi ma aavi jashe. Biji bhasha nu translation 2–7 divas ma thashe."] + \
          ([""] + out if out else [])
    return finish(out, result, flag, len(added))


def finish(lines, result, flag, count):
    text = "\n".join(lines) + "\n"
    print(text)
    if result:
        with open(result, "w", encoding="utf-8") as f:
            f.write(text)
    if flag and count:
        open(flag, "w").write(str(count))
    return 0


def proposal_from_issue():
    m = re.search(r"<!-- proposal: (\S+) -->", os.environ.get("ISSUE_BODY", ""))
    print(m.group(1) if m else "")
    return 0 if m else 1


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("find")
    f.add_argument("--dry-run", action="store_true")
    a = sub.add_parser("apply")
    a.add_argument("--proposal", required=True)
    a.add_argument("--numbers", default="")
    a.add_argument("--comment-env", default="")
    a.add_argument("--result", default="")
    a.add_argument("--flag", default="", help="file written only when something was added")
    sub.add_parser("proposal-from-issue")
    o = ap.parse_args()
    if o.cmd == "find":
        if not AU.KEY and not FAKE:
            print("GEMINI_API_KEY is not set")
            return 1
        return find(o.dry_run)
    if o.cmd == "apply":
        return apply(o.proposal, o.numbers, o.comment_env, o.result, o.flag)
    return proposal_from_issue()


if __name__ == "__main__":
    sys.exit(main())
