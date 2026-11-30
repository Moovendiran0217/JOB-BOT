"""
Find how a company publishes its jobs, and print the line to paste into bot/companies.json.

  python3 tools/find_company.py stripe razorpay "pure storage"
  python3 tools/find_company.py https://hitachi.wd1.myworkdayjobs.com/hitachi     # Workday careers link

For names, it tries Greenhouse, Lever, Ashby and SmartRecruiters and reports India openings.
For a Workday link, open the company's careers page, click into the job list, and copy the URL.
"""
import json, re, sys, urllib.request, urllib.parse

UA = {"User-Agent": "devops-job-alert-bot/1.0"}
INDIA = re.compile(r"india|bengaluru|bangalore|chennai|coimbatore|hyderabad|pune|mumbai|gurugram|gurgaon|noida|delhi", re.I)


def get(url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, headers=dict(UA, **(headers or {})), method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode())
    except Exception:
        return None


def try_name(name):
    slug = re.sub(r"[^a-z0-9]", "", name.lower())
    checks = [
        ("greenhouse", slug, lambda d: [(j.get("location") or {}).get("name", "") for j in (d or {}).get("jobs", [])],
         f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"),
        ("lever", slug, lambda d: [(j.get("categories") or {}).get("location", "") or "" for j in (d if isinstance(d, list) else [])],
         f"https://api.lever.co/v0/postings/{slug}?mode=json"),
        ("ashby", slug, lambda d: [j.get("location", "") for j in (d or {}).get("jobs", [])],
         f"https://api.ashbyhq.com/posting-api/job-board/{slug}"),
        ("smartrecruiters", slug.capitalize(), lambda d: ["India"] * len((d or {}).get("content", [])),
         f"https://api.smartrecruiters.com/v1/companies/{slug.capitalize()}/postings?limit=100&country=in"),
    ]
    found = False
    for ats, s, locs, url in checks:
        jobs = locs(get(url))
        india = sum(1 for l in jobs if INDIA.search(l or ""))
        if jobs and (ats != "smartrecruiters" or india):
            found = True
            line = json.dumps({"name": name.title(), "ats": ats, "slug": s})
            print(f"✅ {name}: {ats}, {len(jobs)} jobs, {india} in India\n   {line},")
    if not found:
        print(f"❌ {name}: not on Greenhouse, Lever, Ashby or SmartRecruiters under '{slug}'. "
              "Open its careers page; if the link contains myworkdayjobs.com, run this tool with that link.")


def try_workday(link):
    u = urllib.parse.urlparse(link)
    parts = [p for p in u.path.split("/") if p and p.lower() not in ("en-us", "details")]
    if "myworkdaysite.com" in u.netloc and "recruiting" in parts:
        i = parts.index("recruiting")
        tenant, site = parts[i + 1], parts[i + 2]
    else:
        tenant, site = u.netloc.split(".")[0], parts[0]
    body = json.dumps({"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": "devops"}).encode()
    d = get(f"https://{u.netloc}/wday/cxs/{tenant}/{site}/jobs", data=body,
            headers={"Content-Type": "application/json", "Accept": "application/json"})
    if d is None:
        print(f"❌ {link}: couldn't read this Workday site. Copy the link from the page that lists the jobs.")
        return
    line = json.dumps({"name": tenant.title(), "ats": "workday", "host": u.netloc, "tenant": tenant, "site": site})
    print(f"✅ Workday: {d.get('total', 0)} jobs match 'devops'\n   {line},")


for arg in sys.argv[1:] or ["stripe"]:
    try_workday(arg) if "myworkday" in arg else try_name(arg)
