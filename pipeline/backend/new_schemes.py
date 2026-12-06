#!/usr/bin/env python3
"""Find government schemes the app does not have yet, and add the ones the owner approves.

    GEMINI_API_KEY=... python3 backend/new_schemes.py find            # every 3 months
    GEMINI_API_KEY=... python3 backend/new_schemes.py find --dry-run  # print, save nothing
    python3 backend/new_schemes.py apply --proposal backend/proposals/2027-01.json --numbers "1 3"
    python3 backend/new_schemes.py apply --proposal ... --comment-env COMMENT   # numbers from a reply

`find` asks Gemini (free tier, with Google Search when the key allows it) for
schemes that are missing from the app, or that were renamed, changed or ended.
Every new scheme is drafted as a full record and checked against the same rules
as Data/merge_schemes.py before it is offered, so nothing the owner approves
can break the data. The result is saved as a proposal file plus the text of a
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
SEARCH_OK = True        # turned off if the key cannot use Google Search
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
            with urllib.request.urlopen(req, timeout=180) as r:
                data = json.load(r)
            cand = data["candidates"][0]
            if (cand.get("groundingMetadata") or {}).get("groundingChunks"):
                GROUNDED += 1
            return "".join(p.get("text", "") for p in cand["content"]["parts"])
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
    if not (r.get("applyUrl") or r.get("portalUrl")):
        out.append("no official link at all")
    for k, lo in (("eligibility", 2), ("documents", 3), ("demoSteps", 3)):
        if not isinstance(r.get(k), list) or len(r[k]) < lo:
            out.append(f"{k} needs {lo}+ entries")
    f = r.get("demoFields")
    if not isinstance(f, list) or len(f) < 5 or any(not (x.get("label") and x.get("value")) for x in f):
        out.append("demoFields needs 5+ complete entries")
    return out


# ---- find ------------------------------------------------------------------

FIND = """Today is {today}. You help keep a free phone app accurate. The app explains Indian
government schemes that ORDINARY CITIZENS can apply for (money, pensions, health cards,
scholarships, loans, subsidies, ID cards), in plain words.

Region: {region}

Use Google Search and prefer official sources (gov.in, nic.in, PIB, the state government's
own sites, myscheme.gov.in). Find:
1. "new": schemes in this region that a citizen can apply for today and that are NOT in our
   list below. Give priority to schemes launched, renamed or reopened since {since}, then to
   important long-running schemes we are missing. Up to {per} schemes. Skip schemes that
   are only announced and cannot be applied for yet, schemes for companies or governments
   only, and anything whose official page you cannot find.
2. "changed": schemes in our list that were renamed, or whose amount or rules changed
   since {since}.
3. "ended": schemes in our list that were closed or replaced.

OUR LIST (id: title - benefit):
{ours}

Answer only with JSON inside ```json fences:
{{"new": [{{"name": "...", "state": "exact state name, or empty for a Central scheme",
  "gives": "what it gives, with the amount", "who": "who can apply",
  "official_url": "official page", "why": "launched / renamed / missing", "sources": ["url"]}}],
 "changed": [{{"id": "our id", "change": "what changed, with the new name or amount", "source": "url"}}],
 "ended": [{{"id": "our id", "evidence": "short reason", "source": "url"}}]}}
"""

DRAFT = """Write one record for a phone app that explains Indian government schemes to ordinary
citizens, many elderly or with little schooling. Use Google Search and the official page to get
every fact right as of {today}. If a fact cannot be confirmed, leave it out rather than guess.

Scheme: {name}
Region: {region}
Notes from the search: {notes}

Rules:
- Plain, short English. State amounts exactly ("Rs.1,000 a month"). No slogans.
- "level": "Central" or "State"; "state": {state_rule}.
- "category": one of {cats}.
- "mode": "online" if a citizen applies on a website (fill "applyUrl" with the official apply or
  login page, "portalName", and "applyKind": "form", "service-login", "registration" or
  "service-page"); "offline" if the form is handed in at an office (fill "submitAt" with the
  office, leave "applyUrl" empty, optionally "formUrl" for an official form PDF).
- Every URL must be an official government address you found. Never an aggregator, news or
  blog site, and never an invented address. Put the scheme's official home page in "portalUrl".
- "eligibility": 3 to 6 short lines with real age, income and land limits.
- "documents": 4 to 8 items the department actually asks for.
- "demoFields": 6 to 10 entries mirroring the real form's box labels, each with "label",
  "value" (an invented example person; Aadhaar like "9999 1234 5678") and "hint" (what to write).
- "demoSteps": 4 to 7 steps covering the whole journey, up to when the money or card arrives.
- "brief": 2 to 4 sentences: what it gives, who it is for, how to apply. Mention an old name if
  it was renamed.
- "benefit": one short line. "helpline": a phone number or office, only if confirmed.
- "emoji": one emoji. Also give "summary_gu": the brief in one simple Gujarati sentence.

Example of the style (another scheme):
{example}

Answer only with the JSON object inside ```json fences, with keys: title, department, level,
state, category, mode, brief, benefit, emoji, eligibility, documents, applyUrl, portalUrl,
applyKind, portalName, formUrl, submitAt, demoFields, demoSteps, helpline, summary_gu, sources.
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
            prefix.setdefault(r["state"], {}).setdefault(r["id"].split("-")[0], 0)
            prefix[r["state"]][r["id"].split("-")[0]] += 1
    prefix = {s: max(c, key=c.get) for s, c in prefix.items()}
    hosts = allowed_hosts(records)
    seen = load(SEEN, {"names": []})
    today = datetime.date.today()
    first = not glob.glob(os.path.join(PROPOSALS, "*.json"))
    since = (today - datetime.timedelta(days=365 if first else 120)).strftime("%B %Y")

    regions = [("Central government (all of India)", [""])]
    for i in range(0, len(states), STATES_PER_ASK):
        grp = states[i:i + STATES_PER_ASK]
        regions.append(("State governments of " + ", ".join(grp), grp))

    found, changed, ended, failed = [], [], [], []
    for label, grp in regions:
        ours = "\n".join(f"{r['id']}: {r['title']} - {r.get('benefit', '')[:70]}"
                         for r in records if (r.get("state") or "") in grp)
        print(f"asking: {label}")
        ans = ask_json(FIND.format(today=today.strftime("%d %B %Y"), region=label,
                                         since=since, per=MAX_PER_REGION, ours=ours))
        if not isinstance(ans, dict):
            print("  no usable answer")
            failed.append(label)
            continue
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
            c["name"], c["state"] = name, st
            found.append(c)
        for c in ans.get("changed") or []:
            if c.get("id") in by_id:
                changed.append(c)
        for c in ans.get("ended") or []:
            if c.get("id") in by_id:
                ended.append(c)

    items, rejected = [], []
    for c in found[:MAX_NEW]:
        st = c["state"]
        example = next((r for r in records if r.get("category") and r.get("demoFields")
                        and (r.get("state") or "") == st), records[0])
        ex = {k: example.get(k) for k in ("title", "brief", "benefit", "eligibility", "documents",
                                           "demoFields", "demoSteps")}
        print(f"drafting: {c['name']}")
        rec = ask_json(DRAFT.format(
            today=today.strftime("%d %B %Y"), name=c["name"],
            region=st or "Central government (all of India)",
            notes=json.dumps(c, ensure_ascii=False),
            state_rule=f'exactly "{st}"' if st else 'empty ""',
            cats=", ".join(CATEGORIES), example=json.dumps(ex, ensure_ascii=False, indent=1)))
        if not isinstance(rec, dict):
            rejected.append((c["name"], st, "no usable draft"))
            continue
        summary_gu = rec.pop("summary_gu", "")
        sources = rec.pop("sources", []) or c.get("sources") or []
        rec["level"] = "State" if st else "Central"
        rec["state"] = st
        base = re.sub(r"[^a-z0-9]+", "-", norm_name(rec.get("title") or c["name"])).strip("-")[:40] or "scheme"
        rid = first_id = (prefix.get(st, "") + "-" + base) if st else base
        n = 2
        while rid in by_id or any(it["record"]["id"] == rid for it in items):
            rid, n = f"{first_id}-{n}", n + 1
        rec["id"] = rid
        rec.setdefault("emoji", "\U0001F4CB")
        rec["colorHex"] = {"Agriculture": "#2E7D32", "Health": "#C62828", "Education": "#2B52E0",
                           "Women": "#AD1457", "Housing": "#FF6B35", "Employment": "#E65100",
                           "Pension": "#5D4037", "Identity": "#0097A7", "Utilities": "#28A745",
                           "Business": "#6A1B9A"}.get(rec.get("category"), "#455A64")
        rec["lastVerified"] = today.strftime("%B %Y")
        for k in ("applyUrl", "formUrl", "submitAt", "portalName", "helpline", "portalUrl"):
            rec[k] = rec.get(k) or ""
        if rec["mode"] == "offline":
            rec["applyUrl"] = ""
        bad = problems(rec, states, hosts)
        if bad:
            rejected.append((c["name"], st, "; ".join(bad[:3])))
            continue
        link = rec.get("applyUrl") or rec.get("portalUrl")
        items.append({"n": len(items) + 1, "record": rec, "summary_gu": summary_gu,
                      "sources": sources[:4], "link_check": url_status(link)})

    if len(failed) == len(regions):
        # Not one answer: say so loudly (the workflow fails and GitHub
        # e-mails the owner) rather than open an issue that says "nothing new".
        print("Gemini gave no usable answer for any region; no list this time")
        return 2
    month = today.strftime("%Y-%m")
    prop = {"failed_regions": failed, "created": today.isoformat(), "model": AU.MODEL, "search_used": SEARCH_OK and GROUNDED > 0,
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
    if not prop["search_used"]:
        L += ["> ⚠️ Aa vakhte Google Search chalu na hatu, etle list AI ni jaankari parthi chhe. "
              "Darek link kholi ne tapasjo.", ""]
    if prop.get("failed_regions"):
        L += ["> ⚠️ Aa bhaag mate AI e jawab na aapyo, etle tyani yojanao aa list ma nathi: "
              + "; ".join(prop["failed_regions"]), ""]
    L += [f"## Navi yojanao ({len(prop['items'])})", ""]
    if not prop["items"] and not prop.get("failed_regions"):
        L += ["Aa vakhte kai navu na malyu — badhu app ma chhe. 👍", ""]
    for it in prop["items"]:
        r = it["record"]
        where = r["state"] or "Central (aakha India mate)"
        link = r.get("applyUrl") or r.get("portalUrl")
        L += [f"**{it['n']}. {r['title']}** — {where}"]
        if it.get("summary_gu"):
            L += [f"> {it['summary_gu']}"]
        L += [f"- Shu male: {r['benefit']}",
              f"- Kone male: {r['eligibility'][0]}",
              f"- Link: {link} ({it['link_check']})"]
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
