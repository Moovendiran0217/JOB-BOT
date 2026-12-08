"""JOB-BOT job alert bot.
Every few minutes: read public job-board feeds, keep the roles in roles.txt at the locations in locations.txt,
and send each new one to WhatsApp exactly once.
Uses only the Python standard library plus boto3, which the AWS Lambda runtime already includes.
"""
import json, os, re, time, urllib.error, urllib.request, urllib.parse
from concurrent.futures import ThreadPoolExecutor
import email_bridge

# ---------- What counts as a match ----------
# Roles and locations live in roles.txt and locations.txt next to this file (one per line).
# Titles containing these words are always skipped, even if a role matches.
TITLE_EXCLUDE = re.compile(r"\b(intern|internship|principal|staff|director|manager|head|vp|vice president)\b", re.I)
HERE = os.path.dirname(os.path.abspath(__file__))


def read_list(name):
    path = os.path.join(HERE, name)
    with open(path, encoding="utf-8") as f:
        return [line.strip().lower() for line in f if line.strip() and not line.strip().startswith("#")]


ROLES = read_list("roles.txt")
LOCATIONS = read_list("locations.txt")
# whole-word match: "Cloud Engineer" matches "Senior Cloud Engineer II" but not "Cloud Engineering Lead"
ROLE_PATTERNS = [re.compile(r"(?<![a-z])" + r"\s+".join(map(re.escape, r.split())) + r"(?![a-z])") for r in ROLES]

TABLE = os.environ.get("TABLE_NAME", "")
WHATSAPP_PHONE_NUMBER_ID = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "")
WHATSAPP_ACCESS_TOKEN = os.environ.get("WHATSAPP_ACCESS_TOKEN", "")
WHATSAPP_TO = os.environ.get("WHATSAPP_TO", "")
WHATSAPP_TEMPLATE_NAME = os.environ.get("WHATSAPP_TEMPLATE_NAME", "job_alert")
WHATSAPP_LANG_CODE = os.environ.get("WHATSAPP_LANG_CODE", "en_US")
WHATSAPP_API_VERSION = os.environ.get("WHATSAPP_API_VERSION", "v27.0")
ADZUNA_APP_ID = os.environ.get("ADZUNA_APP_ID", "")      # optional: free key from developer.adzuna.com
ADZUNA_APP_KEY = os.environ.get("ADZUNA_APP_KEY", "")
ADZUNA_EVERY_MINUTES = int(os.environ.get("ADZUNA_EVERY_MINUTES", "15"))
SCHEDULE_MINUTES = int(os.environ.get("SCHEDULE_MINUTES", "5"))
WORKDAY_EVERY_MINUTES = int(os.environ.get("WORKDAY_EVERY_MINUTES", "15"))   # Workday rate-limits bursts   # how often EventBridge runs the bot
MAX_AGE_DAYS = int(os.environ.get("MAX_AGE_DAYS", "1"))   # skip reposts and old jobs
WORKDAY_WORKERS = int(os.environ.get("WORKDAY_WORKERS", "6"))   # Workday sites searched in parallel (each site still one at a time)
DEADLINE = [float("inf")]   # stop starting new searches after this time, so the run always finishes and logs its summary
UA = {"User-Agent": "JOB-BOT/1.0"}


def get_json(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=12) as r:
        return json.loads(r.read().decode())


# ---------- One reader per job-board system ----------
def greenhouse(c):
    d = get_json(f"https://boards-api.greenhouse.io/v1/boards/{c['slug']}/jobs")
    return [dict(id=f"gh:{c['slug']}:{j['id']}", title=j["title"],
                 location=(j.get("location") or {}).get("name", ""),
                 url=j["absolute_url"], posted=(j.get("first_published") or j.get("updated_at") or "")[:10])
            for j in d.get("jobs", [])]


def lever(c):
    d = get_json(f"https://api.lever.co/v0/postings/{c['slug']}?mode=json")
    out = []
    for j in d:
        cat = j.get("categories") or {}
        loc = ", ".join(dict.fromkeys(filter(None, [cat.get("location", "")] + (cat.get("allLocations") or []))))
        out.append(dict(id=f"lv:{c['slug']}:{j['id']}", title=j["text"], location=loc, url=j["hostedUrl"],
                        posted=time.strftime("%Y-%m-%d", time.gmtime(j.get("createdAt", 0) / 1000))))
    return out


def ashby(c):
    d = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{c['slug']}")
    out = []
    for j in d.get("jobs", []):
        locs = [j.get("location", "")] + [s.get("location", "") for s in j.get("secondaryLocations", [])]
        out.append(dict(id=f"ab:{c['slug']}:{j['id']}", title=j["title"], location=", ".join(filter(None, locs)),
                        url=j.get("jobUrl", ""), posted=(j.get("publishedAt") or "")[:10]))
    return out


def smartrecruiters(c):
    out, offset = [], 0
    while True:
        d = get_json(f"https://api.smartrecruiters.com/v1/companies/{c['slug']}/postings?limit=100&offset={offset}")
        for j in d.get("content", []):
            l = j.get("location") or {}
            loc = ", ".join(filter(None, [l.get("city", ""), l.get("region", "")]))
            if (l.get("country") or "").lower() == "in":
                loc = (loc + ", India").lstrip(", ")
            out.append(dict(id=f"sr:{c['slug']}:{j['id']}", title=j["name"], location=loc,
                            url=f"https://jobs.smartrecruiters.com/{c['slug']}/{j['id']}",
                            posted=(j.get("releasedDate") or "")[:10]))
        offset += 100
        if offset >= d.get("totalFound", 0) or offset >= 1000:
            return out


def due(every, now=None):
    minute = int((time.time() if now is None else now) // 60)
    return minute % every < SCHEDULE_MINUTES


def workday_post(url, body):
    """POST to Workday, waiting and retrying when it is busy (429 too many requests, 5xx gateway errors)."""
    for attempt in range(3):
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers=dict(UA, **{"Content-Type": "application/json", "Accept": "application/json"}))
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < 2 and time.time() < DEADLINE[0]:
                time.sleep(3 * (attempt + 1))     # wait 3 s, then 6 s
                continue
            raise


def adzuna_due(now=None):
    """Adzuna's free tier is rate-limited, so search it less often than the company feeds."""
    if not (ADZUNA_APP_ID and ADZUNA_APP_KEY):
        return False
    minute = int((time.time() if now is None else now) // 60)
    return minute % ADZUNA_EVERY_MINUTES < SCHEDULE_MINUTES


def adzuna():
    """Search Adzuna India: one request per location, newest first, last 2 days."""
    words = " ".join(sorted({w for r in ROLES for w in r.split() if w not in ("engineer", "associate")}))
    out = []
    for loc in LOCATIONS:
        q = urllib.parse.urlencode({
            "app_id": ADZUNA_APP_ID, "app_key": ADZUNA_APP_KEY, "results_per_page": 50,
            "what_or": words, "where": loc, "max_days_old": MAX_AGE_DAYS, "sort_by": "date",
        })
        d = get_json(f"https://api.adzuna.com/v1/api/jobs/in/search/1?{q}")
        for j in d.get("results", []):
            out.append(dict(
                id=f"az:{j['id']}",
                title=re.sub(r"<[^>]+>", "", j.get("title", "")),
                location=(j.get("location") or {}).get("display_name", ""),
                url=j.get("redirect_url", ""),
                posted=(j.get("created") or "")[:10],
                company=(j.get("company") or {}).get("display_name", "Unknown company"),
            ))
    seen_ids, unique = set(), []
    for j in out:                     # Bangalore and Bengaluru can return the same job twice
        if j["id"] not in seen_ids:
            seen_ids.add(j["id"])
            unique.append(j)
    return unique


def workday_age_date(posted_on):
    """Turn Workday's 'Posted 3 Days Ago' into a YYYY-MM-DD date."""
    t = (posted_on or "").lower()
    if "today" in t:
        days = 0
    elif "yesterday" in t:
        days = 1
    else:
        m = re.search(r"(\d+)\+?\s+day", t)
        days = int(m.group(1)) + (1 if "+" in t else 0) if m else 0
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() - days * 86400))


def workday(c):
    """Workday careers sites: search each role, newest results first."""
    base = f"https://{c['host']}/wday/cxs/{c['tenant']}/{c['site']}"
    if "myworkdaysite.com" in c["host"]:
        page = f"https://{c['host']}/en-US/recruiting/{c['tenant']}/{c['site']}"
    else:
        page = f"https://{c['host']}/en-US/{c['site']}"
    out, seen_paths = [], set()
    for role in ROLES:
        if time.time() > DEADLINE[0]:
            break                             # out of time: keep what we have, the next run continues
        body = json.dumps({"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": role}).encode()
        d = workday_post(f"{base}/jobs", body)
        time.sleep(0.5)                       # space out searches to the same site
        for j in d.get("jobPostings", []):
            path = j.get("externalPath", "")
            if not path or path in seen_paths:
                continue
            seen_paths.add(path)
            loc = j.get("locationsText", "")
            if re.search(r"\d+\s+locations", loc, re.I) and any(x in j.get("title", "").lower() for x in ROLES):
                try:   # several locations: read the job page to see which ones
                    with urllib.request.urlopen(urllib.request.Request(base + path, headers=dict(UA, Accept="application/json")), timeout=15) as r2:
                        info = json.loads(r2.read().decode()).get("jobPostingInfo", {})
                    loc = ", ".join(filter(None, [info.get("location", "")] + info.get("additionalLocations", [])))
                except Exception:
                    pass
            ref = (j.get("bulletFields") or [path])[0]
            out.append(dict(id=f"wd:{c['tenant']}:{ref}", title=j.get("title", ""), location=loc,
                            url=page + path, posted=workday_age_date(j.get("postedOn"))))
    return out


READERS = {"greenhouse": greenhouse, "workday": workday, "lever": lever, "ashby": ashby, "smartrecruiters": smartrecruiters}


def fresh(job):
    """True when the job was first posted within MAX_AGE_DAYS (or has no date to check)."""
    d = (job.get("posted") or "")[:10]
    if len(d) != 10:
        return True
    try:
        age = time.time() - time.mktime(time.strptime(d, "%Y-%m-%d"))
    except ValueError:
        return True
    return age <= (MAX_AGE_DAYS + 1) * 86400


def matches(job):
    if not fresh(job):
        return False
    title = " ".join(job["title"].lower().split())
    location = (job["location"] or "").lower()
    return (any(p.search(title) for p in ROLE_PATTERNS)
            and not TITLE_EXCLUDE.search(title)
            and any(l in location for l in LOCATIONS))


def fetch_company(c):
    try:
        if c["ats"] == "adzuna":
            return c, [j for j in adzuna() if matches(j)], None
        jobs = READERS[c["ats"]](c)
        return c, [dict(j, company=c["name"]) for j in jobs if matches(j)], None
    except Exception as e:          # one broken feed must not stop the others
        return c, [], f"{type(e).__name__}: {e}"


# ---------- Memory of jobs already sent (DynamoDB) ----------
def table():
    import boto3
    return boto3.resource("dynamodb").Table(TABLE)


def seen(t, key):
    return "Item" in t.get_item(Key={"id": key})


def remember(t, key):
    t.put_item(Item={"id": key, "expires": int(time.time()) + 120 * 86400})


# ---------- Notifications ----------
def send_whatsapp(job):
    """Send a WhatsApp-approved template with title, company, location, date and apply URL variables."""
    payload = {
        "messaging_product": "whatsapp",
        "to": WHATSAPP_TO,
        "type": "template",
        "template": {
            "name": WHATSAPP_TEMPLATE_NAME,
            "language": {"code": WHATSAPP_LANG_CODE},
            "components": [{"type": "body", "parameters": [
                {"type": "text", "text": str(job.get("title", "Job"))[:200]},
                {"type": "text", "text": str(job.get("company", "Unknown company"))[:200]},
                {"type": "text", "text": str(job.get("location", "Not specified"))[:200]},
                {"type": "text", "text": str(job.get("posted", "Not specified"))[:100]},
                {"type": "text", "text": str(job.get("url", ""))[:1000]},
            ]}],
        },
    }
    req = urllib.request.Request(
        f"https://graph.facebook.com/{WHATSAPP_API_VERSION}/{WHATSAPP_PHONE_NUMBER_ID}/messages",
        data=json.dumps(payload).encode(), method="POST",
        headers={"Authorization": f"Bearer {WHATSAPP_ACCESS_TOKEN}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            response.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"WhatsApp API HTTP {e.code}: {detail}") from e


def notify(job, errors):
    """Send one job to WhatsApp. Returns True when the API accepts it."""
    try:
        send_whatsapp(job)
        return True
    except Exception as e:
        errors.append(f"whatsapp: {type(e).__name__}: {e}")
        return False


# ---------- Portal alert emails (LinkedIn, Naukri, Indeed, Foundit, Instahyre) ----------
def email_job_matches(job):
    """Role and freshness must match. Location must appear near the job in the email."""
    title = " ".join(job["title"].lower().split())
    if not any(p.search(title) for p in ROLE_PATTERNS) or TITLE_EXCLUDE.search(title) or not fresh(job):
        return False
    context = job["location"].lower()
    hits = [l for l in LOCATIONS if l in context]
    if not hits:
        return False
    job["location"] = ", ".join(dict.fromkeys(h.title() for h in hits))
    return True


EMAIL_STATS = {}


def process_emails(t, errors):
    first_run = not seen(t, "seeded:email")
    sent = matched = 0
    stats = {"new_emails": 0, "jobs_in_emails": 0, "matched": 0, "sent": 0, "first_run": first_run}
    for mid, received, subject, html in email_bridge.fetch_alert_emails(lambda k: seen(t, k)):
        stats["new_emails"] += 1
        found = email_bridge.jobs_from_html(html, received)
        stats["jobs_in_emails"] += len(found)
        print(json.dumps({"email": subject[:80], "jobs_found": len(found)}))
        for j in found:
            if not email_job_matches(j):
                continue
            matched += 1
            if seen(t, j["id"]):
                continue
            if not first_run:
                if not notify(j, errors):
                    continue
                sent += 1
            remember(t, j["id"])
        remember(t, f"msg:{mid}")
    if first_run:
        remember(t, "seeded:email")
    stats["matched"], stats["sent"] = matched, sent
    EMAIL_STATS.clear()
    EMAIL_STATS.update(stats)
    return sent, matched


# ---------- Entry point ----------
def lambda_handler(event=None, context=None, dry_run=False):
    if context is not None and hasattr(context, "get_remaining_time_in_millis"):
        # leave 40 s for DynamoDB, WhatsApp, Gmail and the summary line
        DEADLINE[0] = time.time() + context.get_remaining_time_in_millis() / 1000 - 40
    companies = json.load(open(os.path.join(HERE, "companies.json")))["companies"]
    if adzuna_due():
        companies = companies + [{"name": "Adzuna (job boards and company sites)", "ats": "adzuna", "slug": "in"}]
    workday_cos = [c for c in companies if c["ats"] == "workday"]
    other_cos = [c for c in companies if c["ats"] != "workday"]
    if not dry_run and not due(WORKDAY_EVERY_MINUTES):
        workday_cos = []                      # Workday only every WORKDAY_EVERY_MINUTES
    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(fetch_company, other_cos))
    with ThreadPoolExecutor(max_workers=WORKDAY_WORKERS) as pool:
        results += list(pool.map(fetch_company, workday_cos))

    t = None if dry_run else table()
    sent, errors, matched = 0, [], 0
    for c, jobs, err in results:
        if err:
            errors.append(f"{c['name']}: {err}")
            continue
        matched += len(jobs)
        if dry_run:
            for j in jobs:
                print(f"[match] {j['company']} | {j['title']} | {j['location']} | {j['url']}")
            continue
        marker = f"seeded:{c['ats']}:{c.get('slug') or c.get('tenant') or c['name']}"
        first_run = not seen(t, marker)
        for j in jobs:
            if seen(t, j["id"]):
                continue
            if not first_run:          # on the very first run, remember existing jobs without flooding the chat
                if not notify(j, errors):
                    continue           # every channel failed: don't remember it, try again next run
                sent += 1
            remember(t, j["id"])
        if first_run:
            remember(t, marker)

    if email_bridge.enabled() and not dry_run:
        try:
            s_mail, m_mail = process_emails(t, errors)
            sent += s_mail
            matched += m_mail
        except Exception as e:
            errors.append(f"email: {type(e).__name__}: {e}")

    summary = {"companies": len(results), "matched": matched, "sent": sent, "errors": errors}
    if email_bridge.enabled():
        summary["email"] = dict(EMAIL_STATS) if EMAIL_STATS else "not run"
    else:
        summary["email"] = "off (GMAIL_ADDRESS or GMAIL_APP_PASSWORD not set)"
    print(json.dumps(summary))
    return summary


if __name__ == "__main__":
    lambda_handler(dry_run=True)
