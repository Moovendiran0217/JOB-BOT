"""
DevOps job alert bot.
Every few minutes: read public job-board feeds, keep the roles in roles.txt at the locations in locations.txt,
and send each new one to Telegram exactly once.
Uses only the Python standard library plus boto3, which the AWS Lambda runtime already includes.
"""
import json, os, re, time, urllib.request, urllib.parse
from concurrent.futures import ThreadPoolExecutor

# ---------- What counts as a match ----------
# Roles and locations live in roles.txt and locations.txt next to this file (one per line).
# Titles containing these words are always skipped, even if a role matches.
TITLE_EXCLUDE = re.compile(r"\b(intern|internship|principal|staff|director|manager|head|vp)\b", re.I)
HERE = os.path.dirname(os.path.abspath(__file__))


def read_list(name):
    path = os.path.join(HERE, name)
    with open(path, encoding="utf-8") as f:
        return [line.strip().lower() for line in f if line.strip() and not line.strip().startswith("#")]


ROLES = read_list("roles.txt")
LOCATIONS = read_list("locations.txt")

TABLE = os.environ.get("TABLE_NAME", "")
BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
UA = {"User-Agent": "devops-job-alert-bot/1.0"}


def get_json(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=12) as r:
        return json.loads(r.read().decode())


# ---------- One reader per job-board system ----------
def greenhouse(c):
    d = get_json(f"https://boards-api.greenhouse.io/v1/boards/{c['slug']}/jobs")
    return [dict(id=f"gh:{c['slug']}:{j['id']}", title=j["title"],
                 location=(j.get("location") or {}).get("name", ""),
                 url=j["absolute_url"], posted=j.get("updated_at", "")[:10])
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


READERS = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby, "smartrecruiters": smartrecruiters}


def matches(job):
    title = " ".join(job["title"].lower().split())
    location = (job["location"] or "").lower()
    return (any(r in title for r in ROLES)
            and not TITLE_EXCLUDE.search(title)
            and any(l in location for l in LOCATIONS))


def fetch_company(c):
    try:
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
def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def send_telegram(job):
    text = (f"🚀 <b>{esc(job['title'])}</b>\n"
            f"🏢 {esc(job['company'])}\n"
            f"📍 {esc(job['location'])}\n"
            f"🗓 {esc(job['posted'])}\n"
            f"🔗 {job['url']}")
    data = urllib.parse.urlencode({"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
                                   "disable_web_page_preview": "true"}).encode()
    urllib.request.urlopen(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage", data=data, timeout=10)


def notify(job, errors):
    """Send one job to Telegram. Returns True when it was delivered."""
    try:
        send_telegram(job)
        return True
    except Exception as e:
        errors.append(f"telegram: {type(e).__name__}: {e}")
        return False


# ---------- Entry point ----------
def lambda_handler(event=None, context=None, dry_run=False):
    companies = json.load(open(os.path.join(HERE, "companies.json")))["companies"]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(fetch_company, companies))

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
        marker = f"seeded:{c['ats']}:{c['slug']}"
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

    summary = {"companies": len(companies), "matched": matched, "sent": sent, "errors": errors}
    print(json.dumps(summary))
    return summary


if __name__ == "__main__":
    lambda_handler(dry_run=True)
