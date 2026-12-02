"""
Email bridge: turns LinkedIn, Naukri, Indeed, Foundit and Instahyre job-alert emails into jobs.

Reads Gmail over IMAP with an App Password (read-only: messages are fetched with BODY.PEEK,
so nothing is marked as read, moved or deleted). Only emails from the portals below are searched.
"""
import email, imaplib, os, re, time
from email.header import decode_header, make_header
from html import unescape
from urllib.parse import urlparse, parse_qs

GMAIL_ADDRESS = os.environ.get("GMAIL_ADDRESS", "")
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "")
LOOKBACK_DAYS = int(os.environ.get("EMAIL_LOOKBACK_DAYS", "2"))

PORTAL_SENDERS = ["linkedin.com", "naukri.com", "indeed.com", "foundit.in", "instahyre.com"]


def enabled():
    return bool(GMAIL_ADDRESS and GMAIL_APP_PASSWORD)


# ---------- Job links inside the emails ----------
def normalise(url):
    """Return (portal, job_id, clean_url) for a job link, or None if it isn't one."""
    url = unescape(url)
    u = urlparse(url)
    host, path = u.netloc.lower(), u.path
    m = re.search(r"/jobs/view/(\d+)", path)
    if "linkedin.com" in host and m:
        return "LinkedIn", m.group(1), f"https://www.linkedin.com/jobs/view/{m.group(1)}/"
    if "naukri.com" in host and "job-listings" in path:
        m = re.search(r"-(\d{9,})/?$", path)
        if m:
            return "Naukri", m.group(1), f"https://www.naukri.com{path.split('?')[0]}"
    if "indeed" in host:
        jk = (parse_qs(u.query).get("jk") or parse_qs(u.query).get("vjk") or [""])[0]
        if jk:
            return "Indeed", jk, f"https://in.indeed.com/viewjob?jk={jk}"
    if "foundit.in" in host and "/job/" in path:
        m = re.search(r"-(\d{5,})/?$", path)
        if m:
            return "Foundit", m.group(1), f"https://www.foundit.in{path}"
    if "instahyre.com" in host and "/job-" in path:
        m = re.search(r"/job-(\d+)", path)
        if m:
            return "Instahyre", m.group(1), f"https://www.instahyre.com{path}"
    return None


def naukri_posted(job_id):
    """Naukri job ids usually start with the posting date as DDMMYY. Return YYYY-MM-DD or ''."""
    if len(job_id) < 12:
        return ""
    try:
        t = time.strptime(job_id[:6], "%d%m%y")
    except ValueError:
        return ""
    age_days = (time.time() - time.mktime(t)) / 86400
    return time.strftime("%Y-%m-%d", t) if age_days >= -2 else ""   # old dates are kept so the age filter drops them


def text_of(html):
    html = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
    html = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|td|li|h\d)>", "\n", html)
    return re.sub(r"[ \t\xa0]+", " ", unescape(re.sub(r"<[^>]+>", " ", html)))


def jobs_from_html(html, received):
    """Find job links. Title = link text. Context = text between this job's link and the next job's link."""
    links = []
    for m in re.finditer(r'(?is)<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', html):
        info = normalise(m.group(1))
        if info:
            links.append((m, info))
    out, by_key = [], {}
    for i, (m, (portal, job_id, url)) in enumerate(links):
        title = " ".join(text_of(m.group(2)).split())
        if len(title) < 4 or title.lower() in ("view job", "apply now", "view", "apply", "see job", "see more jobs"):
            title = ""
        key = f"{portal}:{job_id}"
        nxt = next((links[k][0].start() for k in range(i + 1, len(links)) if f"{links[k][1][0]}:{links[k][1][1]}" != key), len(html))
        context = " ".join(text_of(html[m.end():min(nxt, m.end() + 1500)]).split())[:300]
        if key in by_key:                      # same job linked twice (logo + title): fill gaps
            j = by_key[key]
            j["title"] = j["title"] or title
            j["location"] = j["location"] if len(j["location"]) > len(context) else context
            continue
        j = dict(id=f"mail:{key}", title=title, company=f"via {portal} alert", location=context, url=url,
                 posted=naukri_posted(job_id) if portal == "Naukri" else received, portal=portal)
        by_key[key] = j
        out.append(j)
    return [j for j in out if j["title"]]


def body_html(msg):
    parts = msg.walk() if msg.is_multipart() else [msg]
    html, text = "", ""
    for p in parts:
        ctype = p.get_content_type()
        if ctype not in ("text/html", "text/plain"):
            continue
        try:
            payload = p.get_payload(decode=True).decode(p.get_content_charset() or "utf-8", errors="ignore")
        except Exception:
            continue
        if ctype == "text/html":
            html += payload
        else:
            text += payload
    if html:
        return html
    # plain-text emails: wrap bare links so the same parser works
    return re.sub(r"(https?://\S+)", r'<a href="\1">\1</a>', text)


# ---------- Gmail ----------
def fetch_alert_emails(already_seen):
    """Yield (message_id, received_date, html) for recent portal emails not handled before."""
    imap = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=20)
    try:
        imap.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
        imap.select("INBOX", readonly=True)
        query = "from:(" + " OR ".join(PORTAL_SENDERS) + f") newer_than:{LOOKBACK_DAYS}d"
        typ, data = imap.search(None, "X-GM-RAW", f'"{query}"')
        ids = (data[0] or b"").split()[-40:]          # newest 40 at most per run
        for num in reversed(ids):
            typ, hdr = imap.fetch(num, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID DATE)])")
            head = email.message_from_bytes(hdr[0][1])
            mid = (head.get("Message-ID") or num.decode()).strip()
            if already_seen(f"msg:{mid}"):
                continue
            typ, raw = imap.fetch(num, "(BODY.PEEK[])")
            msg = email.message_from_bytes(raw[0][1])
            try:
                received = time.strftime("%Y-%m-%d", email.utils.parsedate(msg.get("Date")))
            except Exception:
                received = time.strftime("%Y-%m-%d")
            subject = str(make_header(decode_header(msg.get("Subject", ""))))
            yield mid, received, subject, body_html(msg)
    finally:
        try:
            imap.logout()
        except Exception:
            pass
