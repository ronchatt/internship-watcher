#!/usr/bin/env python3
"""
Internship watcher
==================
Polls Greenhouse + Lever + Workday job boards for a configurable list of firms,
remembers every relevant posting it has already seen, and emails you the moment
a NEW relevant internship appears.

- First run  -> silently remembers open roles (baseline email is opt-in).
- Later runs -> email ONLY postings that weren't there last time.

Public source configuration lives in config.json. Personal preferences can be
supplied through an ignored runtime overlay. Notification state and generated
reports live under state/. Email uses credentials from environment variables.
"""

import argparse
import base64
import binascii
import hashlib
import json
import os
import re
import smtplib
import ssl
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from email.utils import parsedate_to_datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape, unescape
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import requests

import fall_2027

CONFIG_FILE = os.environ.get("CONFIG_FILE", "config.json")
PRIVATE_CONFIG_FILE = os.environ.get("PRIVATE_CONFIG_FILE", "config.private.json")
SEEN_FILE = os.environ.get("SEEN_FILE", "state/seen_jobs.json")
TIMEOUT = 15
OUTBOX_KEY = "__watcher_mail_outbox_v1__"
MAX_SENDS_PER_RUN = 10
MAX_UNCERTAIN_ATTEMPTS = 2
# A browser-like User-Agent reduces the chance Workday's bot filter blocks us.
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json",
}


# ----------------------------- small helpers ------------------------------- #
def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return default


def save_json(path, data):
    """Publish a complete JSON state atomically, never a partial write."""
    _ensure_parent(path)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                         dir=os.path.dirname(path) or ".",
                                         delete=False) as output:
            tmp = output.name
            json.dump(data, output, indent=2, ensure_ascii=False)
            output.flush()
            os.fsync(output.fileno())
        os.replace(tmp, path)
    finally:
        if tmp is not None and os.path.exists(tmp):
            os.unlink(tmp)


def load_seen_state():
    """Missing legacy state is normal; corrupted notification state is not."""
    try:
        with open(SEEN_FILE, encoding="utf-8") as source:
            seen = json.load(source)
    except FileNotFoundError:
        return {}
    if not isinstance(seen, dict):
        raise ValueError("Watcher state must be a JSON object")
    pending_mail(seen)  # Fail closed rather than silently dropping an invalid queue.
    return seen


def _ensure_parent(path):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)


def merge_config(base, override):
    """Recursively merge a private runtime overlay into the public config."""
    result = dict(base or {})
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge_config(result[key], value)
        else:
            result[key] = value
    return result


def load_config():
    config = load_json(CONFIG_FILE, None)
    if not config:
        return None
    private = load_json(PRIVATE_CONFIG_FILE, {})
    config = merge_config(config, private)
    encoded_fall = os.environ.get("FALL_PRIVATE_CONFIG_B64")
    if not encoded_fall:
        return config
    try:
        overlay = json.loads(base64.b64decode(encoded_fall, validate=True))
        if not isinstance(overlay, dict) or not isinstance(overlay.get("fall_2027"), dict):
            raise ValueError("Missing Fall 2027 configuration")
    except (binascii.Error, ValueError):
        print("Warning: invalid Fall 2027 private profile; using the existing configuration.",
              file=sys.stderr)
        return config
    print("Fall 2027 private configuration loaded.")
    return merge_config(config, {"fall_2027": overlay["fall_2027"]})


# ----------------------------- board fetchers ------------------------------ #
# Each fetcher takes the firm dict from config and returns a list of normalized
# jobs: {id, title, location, url, content(lowercased)}.

def fetch_greenhouse(firm):
    token = firm["token"]
    url = f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true"
    r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        out.append({
            "id": str(j.get("id")),
            "title": j.get("title", "") or "",
            "location": (j.get("location") or {}).get("name", "") or "",
            "url": j.get("absolute_url", "") or "",
            "content": (j.get("content", "") or "").lower(),
            "req_id": j.get("requisition_id"),
        })
    return out


def fetch_lever(firm):
    token = firm["token"]
    url = f"https://api.lever.co/v0/postings/{token}?mode=json"
    r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    out = []
    for j in r.json():
        cats = j.get("categories", {}) or {}
        out.append({
            "id": str(j.get("id", "")),
            "title": j.get("text", "") or "",
            "location": cats.get("location", "") or "",
            "url": j.get("hostedUrl", "") or "",
            "apply_url": j.get("applyUrl"),
            "content": (j.get("descriptionPlain", "") or "").lower(),
        })
    return out


def _is_generic_internship_title(title):
    """True when a title establishes an internship but not its technical area."""
    normalized = re.sub(r"\b20\d{2}\b", " ", title or "", flags=re.I)
    normalized = re.sub(r"\b(?:spring|summer|fall|winter)\b", " ", normalized, flags=re.I)
    normalized = re.sub(r"[^a-z]+", " ", normalized.lower()).strip()
    return bool(re.fullmatch(
        r"(?:(?:university|college|student|engineering|technical)\s+)?"
        r"(?:intern|internship|co op)(?:\s+(?:program|programme|opportunities))?",
        normalized,
    ))


def _workday_retry_seconds(response, now=None):
    """Return a bounded wait; never retry before Workday's Retry-After."""
    if getattr(response, "status_code", None) not in (429, 503):
        return None
    header = (response.headers.get("Retry-After") or "").strip()
    if not header:
        return 2
    try:
        if header.isascii() and header.isdecimal():
            wait = int(header)
        else:
            deadline = parsedate_to_datetime(header)
            if deadline.tzinfo is None:
                return None
            wait = deadline.timestamp() - (time.time() if now is None else now)
    except (ValueError, TypeError, OverflowError):
        return None
    # No immediate loop, and don't occupy this sweep for a long provider cooldown.
    return max(1, wait) if wait <= 10 else None


def _workday_request(*, retry_available, request, **kwargs):
    """One retry across a board's read-only requests, not one per page."""
    response = request(**kwargs)
    wait = _workday_retry_seconds(response) if retry_available[0] else None
    if wait is not None:
        retry_available[0] = False
        time.sleep(wait)
        response = request(**kwargs)
    response.raise_for_status()
    return response


def _workday_job_description(host, tenant, site, path, retry_available):
    """Read one public Workday detail record and reduce its HTML description."""
    detail_url = f"https://{host}/wday/cxs/{tenant}/{site}{path}"
    r = _workday_request(retry_available=retry_available, request=requests.get,
                         url=detail_url, headers=HEADERS, timeout=TIMEOUT)
    info = r.json().get("jobPostingInfo", {}) or {}
    raw = info.get("jobDescription", "") or ""
    content = re.sub(r"\s+", " ", unescape(re.sub(r"(?s)<[^>]+>", " ", raw))).strip()
    return content, info.get("location", "") or ""


def fetch_workday(firm):
    """
    Poll a Workday tenant's public CXS feed.
    Required config fields: host, tenant, site. Optional: locale (default en-US).
    Find these in DevTools: the careers page POSTs to
    https://{host}/wday/cxs/{tenant}/{site}/jobs
    where host = {tenant}.wd{N}.myworkdayjobs.com
    """
    host = firm["host"]
    tenant = firm["tenant"]
    site = firm["site"]
    locale = firm.get("locale", "en-US")
    api = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"

    out = []
    offset, limit = 0, 20
    total = None
    max_pages = int(firm.get("max_pages", 25))
    hydrated = 0
    retry_available = [True]
    max_hydrated = int(firm.get("max_hydrated_descriptions", 25))
    for _ in range(max_pages):
        r = _workday_request(
            retry_available=retry_available, request=requests.post, url=api,
            json={"appliedFacets": {}, "limit": limit, "offset": offset,
                  "searchText": firm.get("search_text", "")},
            headers=HEADERS,
            timeout=TIMEOUT,
        )
        data = r.json()
        postings = data.get("jobPostings")
        if not isinstance(postings, list):
            raise ValueError("invalid Workday listing schema")
        if total is None:
            total = data.get("total", 0)
        for p in postings:
            path = p.get("externalPath", "") or ""
            link = f"https://{host}/{locale}/{site}{path}" if path else f"https://{host}/{locale}/{site}"
            title = p.get("title", "") or ""
            location = p.get("locationsText", "") or ""
            content = ""
            broad_program = _is_generic_internship_title(title)
            if path and broad_program and hydrated < max_hydrated:
                try:
                    hydrated += 1
                    content, detail_location = _workday_job_description(
                        host, tenant, site, path, retry_available)
                    location = detail_location or location
                except Exception as e:  # one detail must not kill a board
                    response = getattr(e, "response", None)
                    if getattr(response, "status_code", None) in (429, 503):
                        max_hydrated = hydrated  # stop issuing optional detail requests
                        if getattr(response, "status_code", None) == 429:
                            # Stop polling this board rather than ignore a detail throttle.
                            raise
                    print(f"    {firm.get('name', host)} detail skipped: {e}")
            out.append({
                "id": path or (p.get("title", "") or ""),
                "title": title,
                "location": location,
                "url": link,
                "content": content,
                "broad_program": broad_program,
                "req_id": (p.get("bulletFields") or [None])[0],
            })
        offset += limit
        if not postings or (total is not None and offset >= total):
            break
    return out


def fetch_github_json(firm):
    """
    Poll a community internship-tracker repo that publishes a machine-readable
    listings.json (the Simplify / Pitt CSC / vanshb03 family format). One source
    can cover hundreds of companies.
    Config fields: url (raw listings.json). Optional: cycle_year (e.g. "2027",
    injected so repo-scoped listings pass the year filter even when the title has
    no year), seasons (e.g. ["Summer"] to drop Winter/Fall entries).
    """
    url = firm["url"]
    cycle_year = str(firm.get("cycle_year", ""))
    seasons = [s.lower() for s in firm.get("seasons", [])]
    r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    out = []
    data = r.json()
    if not isinstance(data, list):
        raise ValueError("tracker JSON must be a listings array")
    for j in data:
        if not isinstance(j, dict):
            continue
        if j.get("active") is False or j.get("is_visible") is False or str(j.get("status", "")).lower() in ("closed", "inactive"):
            continue
        title = (j.get("title") or "").strip()
        company = (j.get("company_name") or j.get("company") or "").strip()
        locs = j.get("locations") or j.get("location") or []
        location = ", ".join(str(x) for x in locs) if isinstance(locs, list) else str(locs)
        links = [j.get(k) for k in ("application_link", "url") if j.get(k)]
        link = next((u for u in links if 'simplify.jobs' not in (urlsplit(u).hostname or '')),
                    links[0] if links else '')
        if not title or not company or not link.startswith(("https://", "http://")):
            continue
        jid = str(j.get("id") or link or f"{company}|{title}")
        terms = j.get("terms") or []
        season_text = ((" ".join(terms) if isinstance(terms, list) else str(terms))
                       + " " + str(j.get("season") or "")).lower()
        if seasons and not any(s in season_text for s in seasons):
            continue
        out.append({
            "id": jid,
            "title": title,
            "company": company,
            "location": location,
            "url": link,
            "content": "",
            "sponsorship": (j.get("sponsorship") or ""),
            "year_text": f"{title} {season_text} {cycle_year}",
        })
    return out


def fetch_nuft(firm):
    """
    Meta-source: read the NUFT quant-internships README (markdown), extract every
    firm's Greenhouse/Lever/Workday board link, and poll each one. As NUFT adds
    apply links when firms open roles, this picks them up automatically.
    Note: firms whose only NUFT link is a plain marketing site (Jane Street, DE
    Shaw, SIG, etc.) can't be polled until a real board link appears for them.
    """
    r = requests.get(firm["url"], headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    text = r.text
    # split into firm sections by markdown headers
    sections, name, buf = [], None, []
    for ln in text.splitlines():
        h = re.match(r"^#{1,4}\s+(.*\S)\s*$", ln)
        if h:
            if name:
                sections.append((name, "\n".join(buf)))
            name = re.sub(r"[#*`]", "", h.group(1)).strip()
            buf = []
        else:
            buf.append(ln)
    if name:
        sections.append((name, "\n".join(buf)))

    skip = {"table of contents", "contributing", "license", "resources", "faq"}
    boards, seen = [], set()
    for sect_name, body in sections:
        if sect_name.lower() in skip:
            continue
        for u in re.findall(r"\((https?://[^)]+)\)", body):
            c = _classify_board_url(u)
            if not c:
                continue
            key = (c["ats"], c.get("token") or c.get("host"))
            if key in seen:
                continue
            seen.add(key)
            c["name"] = sect_name
            boards.append(c)

    out = []
    for b in boards:
        sub = FETCHERS.get(b["ats"])
        if not sub:
            continue
        try:
            jobs = sub(b)
        except Exception as e:  # noqa: BLE001 -- skip a bad board, keep going
            print(f"    NUFT/{b['name']} ({b['ats']}) skipped: {e}")
            continue
        for j in jobs:
            j["company"] = b["name"]
            out.append(j)
    print(f"    NUFT: discovered {len(boards)} pollable boards")
    return out


# Pagewatch state keys embed the page's content hash so a CHANGED page counts
# as new. A dedicated prefix + separator keeps this from colliding with real
# job URLs, which legitimately contain "#" fragments.
PW_PREFIX = "pw::"
PW_SEP = "::#"
SOURCE_PREFIX = "source::"


def _pw_key(url, digest):
    return f"{PW_PREFIX}{url}{PW_SEP}{digest}"


def _pw_url(key):
    return key[len(PW_PREFIX):].rsplit(PW_SEP, 1)[0]


def fetch_pagewatch(firm):
    """
    Change-detector for feed-less pages (REUs, NASA OSTEM, lab portals). Fetches
    the page, reduces it to text, and alerts when it changes. With watch_keywords
    (e.g. ["2027","apply"]), it alerts specifically when those words appear/change
    on the page -- i.e. "tell me when applications open." Always bypasses the
    intern/domain/year filters.
    """
    import hashlib
    r = requests.get(firm["url"], headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    html = re.sub(r"(?is)<(script|style).*?</\1>", " ", r.text)
    text = re.sub(r"\s+", " ", re.sub(r"(?s)<[^>]+>", " ", html)).strip().lower()
    kws = [k.lower() for k in firm.get("watch_keywords", [])]
    signal = ",".join(sorted(k for k in kws if k in text)) if kws else text
    digest = hashlib.sha256(signal.encode("utf-8")).hexdigest()[:16]
    return [{
        "id": digest,
        "title": f"Page changed - check {firm.get('name', 'page')} (may mean applications opened)",
        "location": "",
        "url": firm["url"],
        "content": "",
        "bypass_filters": True,
        "pagewatch": True,   # keyed by url+digest so a CHANGED page re-alerts
    }]


def fetch_ashby(firm):
    """
    Ashby's public job-board API. Used by many AI labs / top startups (OpenAI etc).
    Token = the slug in jobs.ashbyhq.com/{token}
    """
    token = firm["token"]
    url = f"https://api.ashbyhq.com/posting-api/job-board/{token}?includeCompensation=false"
    r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        out.append({
            "id": str(j.get("id", "")),
            "title": j.get("title", "") or "",
            "location": j.get("location", "") or "",
            "url": j.get("jobUrl") or j.get("applyUrl") or "",
            "apply_url": j.get("applyUrl"),
            "content": (j.get("descriptionPlain", "") or "").lower(),
        })
    return out


def fetch_amazon(firm):
    """
    Amazon publishes no official jobs API; this calls the same undocumented
    endpoint amazon.jobs itself uses. Best-effort: if Amazon changes or blocks it,
    this source is simply skipped and logged (never crashes the run).
    Covers AWS, Amazon Robotics, Leo, etc. -- all under one board.
    """
    base = "https://www.amazon.jobs/en/search.json"
    query = firm.get("query", "intern")
    out, offset, limit = [], 0, 100
    for _ in range(8):  # page cap
        r = requests.get(base, params={
            "base_query": query, "offset": offset,
            "result_limit": limit, "sort": "recent",
        }, headers=HEADERS, timeout=TIMEOUT)
        r.raise_for_status()
        data = r.json()
        jobs = data.get("jobs", []) or []
        for j in jobs:
            path = j.get("job_path", "") or ""
            out.append({
                "id": str(j.get("id_icims") or j.get("id") or path),
                "title": j.get("title", "") or "",
                "location": (j.get("normalized_location") or j.get("location") or ""),
                "url": f"https://www.amazon.jobs{path}" if path else base,
                "content": (j.get("description", "") or "").lower(),
            })
        total = data.get("hits", 0) or 0
        offset += limit
        if not jobs or offset >= total:
            break
        time.sleep(0.3)
    return out


def fetch_github_md(firm):
    r = requests.get(firm["url"], headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    return parse_github_table(r.text, firm)


def parse_github_table(text, firm):
    """
    Parse a tracker repo whose data lives in a markdown TABLE (not listings.json).
    Handles both common shapes:
      | Company | Role | Location | [apply](url) | Added |          (sndsh404)
      | <a href=co><b>Co</b></a> | Position | Loc | $/hr | <a href=url><img></a> | Age |  (speedyapply)
    Config: url (raw README). Optional: cycle_year (injected so year-less titles
    still pass the year filter, since the whole repo is one cycle).
    """
    cycle_year = str(firm.get("cycle_year", ""))

    def clean(cell):
        cell = re.sub(r"<[^>]+>", " ", cell)                 # strip html tags
        cell = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", cell)  # md links -> text
        cell = re.sub(r"[*`|]", " ", cell)
        return re.sub(r"\s+", " ", unescape(cell)).strip()

    out, last_company = [], ""
    rows = []
    for table in re.findall(r"(?is)<table\b[^>]*>(.*?)</table>", text):
        rows.append(None)
        for row in re.findall(r"(?is)<tr\b[^>]*>(.*?)</tr>", table):
            cells = re.findall(r"(?is)<t[dh]\b[^>]*>(.*?)</t[dh]>", row)
            if cells:
                rows.append(cells)
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#"):
            rows.append(None)
        if not line.startswith("|") or line.count("|") < 4:
            continue
        if re.match(r"^\|[\s\-:|]+\|$", line):               # separator row
            continue
        cells = [c for c in line.strip("|").split("|")]
        rows.append(cells)
    parsed = closed = 0
    application_index = 3
    for cells in rows:
        if cells is None:
            last_company = ""
            application_index = 3
            continue
        if len(cells) < 3:
            continue

        company = clean(cells[0])
        title = clean(cells[1])
        location = clean(cells[2]) if len(cells) > 2 else ""
        if company.lower() == "company":
            application_index = next((i for i, c in enumerate(cells)
                                      if re.search(r"apply|application|link", clean(c), re.I)), 3)
            continue
        if not title or title.lower() in ("position", "role"):
            continue                                          # header row
        if company in ("↳", "->", "") and last_company:       # "same as above" marker
            company = last_company
        last_company = company or last_company
        parsed += 1
        application = cells[application_index] if len(cells) > application_index else ""
        if "🔒" in application or re.search(r"\b(closed|inactive)\b", clean(application), re.I):
            closed += 1
            continue

        # Application column only; cell 0 is the company homepage.
        urls = re.findall(r'''href\s*=\s*["'](https?://[^"']+)["']''', application, re.I)
        urls += re.findall(r"\]\((https?://[^\s)]+)\)", application)
        if not urls:
            continue
        # Anchor targets only: image badges and company homepages are not applications.
        urls = [unescape(u) for u in urls]
        link = next((u for u in urls if (urlsplit(u).hostname or '') != 'simplify.jobs'
                     and not (urlsplit(u).hostname or '').endswith('.simplify.jobs')), urls[0])

        out.append({
            "id": link,
            "title": title,
            "company": company,
            "location": location,
            "url": link,
            "content": "",
            "year_text": f"{title} {firm.get('season', '')} {cycle_year}",
        })
    print(f"    tracker: {parsed} rows parsed, {closed} closed, {len(out)} actionable")
    if parsed == 0 or (parsed > closed and not out):
        raise ValueError("tracker table schema missing or no listing rows; source not baselined")
    return out


def fetch_smartrecruiters(firm):
    token = firm["token"]
    url = f"https://api.smartrecruiters.com/v1/companies/{token}/postings?limit=100"
    r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    out = []
    for j in r.json().get("content", []):
        loc = j.get("location", {}) or {}
        out.append({
            "id": str(j.get("id", "")),
            "title": j.get("name", "") or "",
            "location": ", ".join(x for x in [loc.get("city"), loc.get("region"),
                                              loc.get("country")] if x),
            "url": f"https://jobs.smartrecruiters.com/{token}/{j.get('id','')}",
            "content": "",
        })
    return out


def fetch_workable(firm):
    token = firm["token"]
    url = f"https://apply.workable.com/api/v1/widget/accounts/{token}?details=true"
    r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        out.append({
            "id": str(j.get("shortcode") or j.get("id") or ""),
            "title": j.get("title", "") or "",
            "location": ", ".join(x for x in [j.get("city"), j.get("state"),
                                              j.get("country")] if x),
            "url": j.get("url") or j.get("application_url") or "",
            "content": (j.get("description", "") or "").lower(),
        })
    return out


def _clean_html_text(value):
    """Reduce a small server-rendered HTML fragment to readable text."""
    return re.sub(r"\s+", " ", unescape(re.sub(r"(?s)<[^>]+>", " ", value or ""))).strip()


def fetch_roblox(firm):
    """Parse Roblox's server-rendered careers catalog (no private API needed)."""
    r = requests.get(firm.get("url", "https://careers.roblox.com/jobs?page=1&pageSize=100"),
                     headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    out = []
    card_re = re.compile(
        r'<a[^>]+href="(?P<path>/jobs/(?P<id>\d+))"[^>]*>.*?'
        r'<p[^>]*>(?P<title>.*?)</p>.*?'
        r'<span[^>]*class="caption"[^>]*>(?P<location>.*?)</span>',
        re.I | re.S,
    )
    for m in card_re.finditer(r.text):
        out.append({
            "id": m.group("id"),
            "title": _clean_html_text(m.group("title")),
            "location": _clean_html_text(m.group("location")),
            "url": urljoin("https://careers.roblox.com", m.group("path")),
            "content": "",
        })
    if not out:
        raise RuntimeError("Roblox careers page returned no parseable job cards")
    return out


def fetch_capitalone(firm):
    """Parse Capital One's server-rendered search results and all result pages."""
    base = firm.get("url", "https://www.capitalonecareers.com/search-jobs/intern")
    out, seen_ids = [], set()
    max_pages = int(firm.get("max_pages", 10))
    card_re = re.compile(
        r'<a[^>]+href="(?P<path>/job/[^"#?]+)"[^>]+data-job-id="(?P<id>\d+)"[^>]*>.*?'
        r'<h2[^>]*>(?P<title>.*?)</h2>.*?'
        r'<span[^>]*class="job-location"[^>]*>(?P<location>.*?)</span>',
        re.I | re.S,
    )
    for page in range(1, max_pages + 1):
        sep = "&" if "?" in base else "?"
        url = base if page == 1 else f"{base}{sep}p={page}"
        r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
        r.raise_for_status()
        matches = list(card_re.finditer(r.text))
        new_on_page = 0
        for m in matches:
            jid = m.group("id")
            if jid in seen_ids:
                continue
            seen_ids.add(jid)
            new_on_page += 1
            out.append({
                "id": jid,
                "title": _clean_html_text(m.group("title")),
                "location": _clean_html_text(m.group("location")),
                "url": urljoin("https://www.capitalonecareers.com", m.group("path")),
                "content": "",
            })
        if not matches or not new_on_page:
            break
    if not out:
        raise RuntimeError("Capital One careers search returned no parseable job cards")
    return out


def _classify_board_url(u):
    """Turn any apply URL into a pollable board spec, or None."""
    if "jobs.lever.co/" in u:
        m = re.search(r"lever\.co/([A-Za-z0-9\-_.]+)", u)
        return {"ats": "lever", "token": m.group(1)} if m else None
    if "greenhouse.io" in u:
        m = (re.search(r"[?&]for=([A-Za-z0-9\-_.]+)", u)
             or re.search(r"greenhouse\.io/([A-Za-z0-9\-_.]+)", u))
        if m and m.group(1) not in ("embed", "job_board", "v1", "boards"):
            return {"ats": "greenhouse", "token": m.group(1)}
        return None
    if "jobs.ashbyhq.com/" in u:
        m = re.search(r"jobs\.ashbyhq\.com/([A-Za-z0-9\-_.]+)", u)
        return {"ats": "ashby", "token": m.group(1)} if m else None
    if "myworkdayjobs.com" in u:
        m = re.search(r"https?://([^/]*myworkdayjobs\.com)/(?:[a-z]{2}-[A-Z]{2}/)?([^/?#]+)", u)
        if m:
            host = m.group(1)
            site = m.group(2)
            if site.lower() in ("job", "jobs"):
                return None
            return {"ats": "workday", "host": host, "tenant": host.split(".")[0],
                    "site": site, "locale": "en-US", "search_text": "intern"}
        return None
    if "smartrecruiters.com/" in u and "/api" not in u:
        m = re.search(r"smartrecruiters\.com/([A-Za-z0-9\-_.]+)", u)
        if m and m.group(1) not in ("api",):
            return {"ats": "smartrecruiters", "token": m.group(1)}
        return None
    if "apply.workable.com/" in u:
        m = re.search(r"apply\.workable\.com/([A-Za-z0-9\-_.]+)", u)
        if m and m.group(1) not in ("api", "j"):
            return {"ats": "workable", "token": m.group(1)}
    return None


def fetch_autodiscover(firm):
    """
    THE self-expanding source. Reads the tracker repos, harvests every apply URL,
    works out which ATS board each one belongs to, then polls that company's FULL
    board directly. Two big wins over reading the trackers alone:
      1. you see ALL of a company's intern roles, not just the one row a tracker listed
      2. you see them the hour they post, instead of waiting for a maintainer
    It grows by itself: any company a tracker ever adds gets polled from then on.
    """
    boards, out = {}, []
    for src in firm.get("sources", []):
        try:
            r = requests.get(src, headers=HEADERS, timeout=TIMEOUT)
            r.raise_for_status()
            text = r.text
        except Exception as e:  # noqa: BLE001
            print(f"    autodiscover: source failed ({e}) {src[:60]}")
            continue
        for u in re.findall(r"https?://[^\s\"'<>)\]\\]+", text):
            c = _classify_board_url(u)
            if not c:
                continue
            key = (c["ats"], c.get("token") or c.get("host"))
            if key not in boards:
                c["name"] = (c.get("token") or c.get("tenant") or "board")
                boards[key] = c

    print(f"    autodiscover: {len(boards)} boards found across trackers")

    # Poll boards in PARALLEL with a hard time budget -- sequentially this would
    # take hours (Workday tenants paginate), and a single slow board must never
    # be able to hang the whole run.
    budget = float(firm.get("budget_seconds", 600))
    deadline = time.time() + budget
    max_workers = int(firm.get("max_workers", 10))

    def poll(b):
        if time.time() > deadline:
            return []
        sub = FETCHERS.get(b["ats"])
        if not sub:
            return []
        if b["ats"] == "workday":
            b.setdefault("max_pages", 3)      # searchText=intern -> 60 hits is plenty
        try:
            jobs = sub(b)
        except Exception:  # noqa: BLE001 -- dead/renamed/blocked boards are expected
            return []
        for j in jobs:
            j.setdefault("company", b["name"])
        return jobs

    ok = 0
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(poll, b) for b in boards.values()]
        for fut in as_completed(futures):
            try:
                jobs = fut.result()
            except Exception:  # noqa: BLE001
                continue
            if jobs:
                ok += 1
                out.extend(jobs)

    elapsed = int(budget - max(0, deadline - time.time()))
    print(f"    autodiscover: {ok}/{len(boards)} boards returned postings, "
          f"{len(out)} raw, {elapsed}s")
    if not boards or not ok:
        raise RuntimeError("autodiscovery returned no healthy ATS boards")
    return out


def fetch_usajobs(firm):
    """
    USAJOBS = every federal internship & research opening in one API: NASA, DOE
    national labs, NSA, Army/Navy research labs, Pathways. Needs a FREE API key
    (https://developer.usajobs.gov/apirequest/), stored as repo secrets
    USAJOBS_API_KEY and USAJOBS_EMAIL. Skipped with a note if unset.
    """
    key = os.environ.get("USAJOBS_API_KEY")
    email = os.environ.get("USAJOBS_EMAIL")
    if not (key and email):
        raise RuntimeError(
            "no USAJOBS_API_KEY/USAJOBS_EMAIL secret set -- get a free key at "
            "developer.usajobs.gov/apirequest to enable federal + NASA/DOE roles")
    h = {"Host": "data.usajobs.gov", "User-Agent": email, "Authorization-Key": key}
    out, seen_ids = [], set()
    for kw in firm.get("keywords", ["student intern software"]):
        try:
            r = requests.get("https://data.usajobs.gov/api/search",
                             params={"Keyword": kw, "ResultsPerPage": 250},
                             headers=h, timeout=TIMEOUT)
            r.raise_for_status()
        except Exception as e:  # noqa: BLE001
            print(f"    usajobs '{kw}' failed: {e}")
            continue
        for it in r.json().get("SearchResult", {}).get("SearchResultItems", []):
            d = it.get("MatchedObjectDescriptor", {}) or {}
            jid = str(it.get("MatchedObjectId") or d.get("PositionID") or "")
            if jid in seen_ids:
                continue
            seen_ids.add(jid)
            locs = d.get("PositionLocation", []) or []
            out.append({
                "id": jid,
                "title": d.get("PositionTitle", "") or "",
                "company": (d.get("OrganizationName") or "Federal"),
                "location": "; ".join(l.get("LocationName", "") for l in locs[:3]),
                "url": d.get("PositionURI", "") or "",
                "content": (d.get("QualificationSummary", "") or "").lower(),
            })
        time.sleep(0.3)
    return out


def _plain_html(value):
    """Small dependency-free HTML-to-text helper for the YC public page."""
    value = re.sub(r"<script\b[^>]*>.*?</script>|<style\b[^>]*>.*?</style>",
                   " ", value or "", flags=re.I | re.S)
    value = re.sub(r"<[^>]+>", " ", value)
    return re.sub(r"\s+", " ", unescape(value)).strip()


def _parse_yc_internships_html(page, base_url="https://www.ycombinator.com"):
    """Parse public YC company-job links without requiring a YC account.

    The landing page is server-rendered today, but the deliberately loose parser
    tolerates layout/class-name changes. The page-wide cycle label is attached to
    every result so an old Summer 2026 collection cannot leak into a 2027 alert.
    """
    cycle = " ".join(dict.fromkeys(re.findall(
        r"\b(?:spring|summer|fall|winter)\s+20\d{2}\b", _plain_html(page), re.I)))
    link_re = re.compile(
        r"<a\b[^>]*href=[\"'](?P<href>(?:https?://(?:www\.)?ycombinator\.com)?"
        r"/companies/(?P<slug>[^/\"'#?]+)/jobs/(?P<job>[^\"'#?]+))[^>]*>"
        r"(?P<label>.*?)</a>", re.I | re.S)
    matches = list(link_re.finditer(page or ""))
    out, seen = [], set()
    for i, match in enumerate(matches):
        href = match.group("href")
        if href in seen:
            continue
        seen.add(href)
        title = _plain_html(match.group("label"))
        if not title:
            title = re.sub(r"[-_]", " ", match.group("job")).strip()
        # Keep a bounded slice of the card for domain/year/compensation evidence.
        end = matches[i + 1].start() if i + 1 < len(matches) else match.end() + 2500
        card_text = _plain_html(page[max(0, match.start() - 1000):min(len(page), end)])
        company = re.sub(r"[-_]", " ", match.group("slug")).title()
        out.append({
            "id": f"yc:{match.group('slug')}:{match.group('job')}",
            "title": title,
            "company": company,
            "location": "",
            "url": href if href.startswith("http") else base_url.rstrip("/") + href,
            "content": card_text.lower(),
            "year_text": f"{title} {cycle}",
            "is_internship": True,
            "startup": True,
            "startup_source": "Y Combinator",
        })
    return out


def fetch_yc_internships(firm):
    """Fetch YC's official public internship collection; no login or paid API."""
    url = firm.get("url", "https://www.ycombinator.com/internships")
    headers = dict(HEADERS)
    headers["Accept"] = "text/html,application/xhtml+xml"
    r = requests.get(url, headers=headers, timeout=TIMEOUT)
    r.raise_for_status()
    return _parse_yc_internships_html(r.text)


FETCHERS = {
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "workday": fetch_workday,
    "ashby": fetch_ashby,
    "smartrecruiters": fetch_smartrecruiters,
    "workable": fetch_workable,
    "amazon": fetch_amazon,
    "usajobs": fetch_usajobs,
    "github_json": fetch_github_json,
    "github_md": fetch_github_md,
    "autodiscover": fetch_autodiscover,
    "nuft": fetch_nuft,
    "pagewatch": fetch_pagewatch,
    "yc_internships": fetch_yc_internships,
    "roblox": fetch_roblox,
    "capitalone": fetch_capitalone,
}


US_STATE_RE = re.compile(
    r",\s*(al|ak|az|ar|ca|co|ct|dc|de|fl|ga|hi|ia|id|il|in|ks|ky|la|ma|md|me|mi|mn|"
    r"mo|ms|mt|nc|nd|ne|nh|nj|nm|nv|ny|oh|ok|or|pa|ri|sc|sd|tn|tx|ut|va|vt|wa|wi|wv|wy)\b"
)


# ----------------------------- filtering ----------------------------------- #
# Every drop is counted (and sampled) so filters can never silently eat roles
# again -- see gotcha #2 in CLAUDE.md. Printed at the end of each run.
DROP_COUNTS = {}
DROP_SAMPLES = {}


def _drop(reason, title):
    DROP_COUNTS[reason] = DROP_COUNTS.get(reason, 0) + 1
    samples = DROP_SAMPLES.setdefault(reason, [])
    if len(samples) < 3:
        samples.append(title)
    return False


_KW_RES = {}


def _title_is_internship(title, keywords):
    """Word-boundary match: 'intern' matches Intern / Interns / Internship(s)
    but NOT Internal / International / Internals / Internet. Plain substring
    matching here once flooded an email with 'Internal Audit' directors and
    'International Sales' managers."""
    for k in keywords:
        k = k.lower()
        rx = _KW_RES.get(k)
        if rx is None:
            rx = re.compile(r"\b" + re.escape(k) + r"(s|ship|ships)?\b")
            _KW_RES[k] = rx
        if rx.search(title):
            return True
    return False


def _has_term(title, term):
    """Whole-word match for short abbreviations (ai, ml, cv) so they don't match
    inside words like 'training' or 'email'. Longer terms must START at a word
    boundary -- prefix matching keeps 'develop'->development and
    'quant'->quantitative, while 'systems' no longer matches 'ecosystems'."""
    term = term.lower()
    if len(term) <= 3:
        return re.search(r"\b" + re.escape(term) + r"\b", title) is not None
    return re.search(r"\b" + re.escape(term), title) is not None


def is_relevant(job, filters):
    title = job["title"].lower()

    # 1) must look like an internship (word-boundary: 'intern' != 'internal')
    keywords = filters.get("title_keywords", [])
    if keywords and not job.get("is_internship") and not _title_is_internship(title, keywords):
        return _drop("no-intern-word", title)

    # Never recommend explicitly unpaid work. Missing compensation remains neutral.
    pay_text = " ".join([job.get("compensation", "") or "",
                         (job.get("content", "") or "")[:4000]]).lower()
    if re.search(r"\b(?:unpaid|no compensation|without compensation)\b", pay_text):
        return _drop("unpaid", title)

    minimum_pay = filters.get("minimum_hourly_compensation")
    pay_range = _hourly_compensation_range(job)
    company = (job.get("company") or "").strip().lower()
    exempt = job.get("startup") or any(re.search(r"\b" + re.escape(c.lower()) + r"\b", company)
                 for c in filters.get("compensation_exempt_companies", []))
    if minimum_pay is not None and pay_range and not exempt:
        if pay_range[1] < float(minimum_pay):
            return _drop("below-minimum-pay", title)

    # Trading firms are useful only as a selective engineering stretch lane.
    # Researcher/trader internships remain out of scope, while software,
    # infrastructure, systems, and FPGA roles at the same firms can qualify.
    if any(phrase.lower() in title for phrase in filters.get("quant_role_exclude", [])):
        return _drop("pure-quant-role", title)

    # 2) must be in a domain you care about. Prefer title evidence, but retain a
    #    generic internship title when its description clearly establishes fit.
    require = filters.get("title_require_any", [])
    if require and not any(_has_term(title, t) for t in require):
        description = (job.get("content") or "")[:10000].lower()
        if not description or not any(_has_term(description, t) for t in require):
            return _drop("no-domain-match", title)

    # 3) drop anything explicitly excluded (PhD / Masters / etc.)
    for bad in filters.get("title_exclude", []):
        if bad.lower() in title:
            return _drop(f"excluded:{bad}", title)

    # 4) CYCLE CHECK.
    #    Recruiting runs ~a year ahead, so a LIVE intern posting that states no year
    #    is almost always the current (2027) cycle -- most companies never put the
    #    year in the title (e.g. Palantir's "... - Internship - Intel"). So:
    #      a) if the TITLE names any year(s), one of them must be ours
    #      b) otherwise check the description/tracker text; if it names another
    #         cycle, drop -- if it names nothing, keep.
    years = [str(y) for y in filters.get("years", [])]
    title_years = set(re.findall(r"\b(20\d{2})\b", title))
    if years and title_years:
        if not (title_years & set(years)):
            return _drop("wrong-year-in-title", title)
    elif years:
        url_years = set(re.findall(r"\b(20\d{2})\b", job.get("url", "") or ""))
        if url_years and not (url_years & set(years)):
            return _drop("wrong-year-in-url", title)
        hay = " ".join([
            (job.get("year_text") or ""),
            title,
            (job.get("content") or "")[:4000],
        ]).lower()
        if not any(y in hay for y in years):
            if any(p.lower() in hay for p in filters.get("reject_cycle_phrases", [])):
                return _drop("wrong-cycle-phrase", title)

    # 5) location: drop foreign-only postings, but KEEP anything that also lists a
    #    US location (e.g. "Chicago; London" stays, "Amsterdam; Mumbai" goes)
    location = (job.get("location") or "").lower()
    excl = filters.get("location_exclude", [])
    if location and excl and any(b.lower() in location for b in excl):
        us = filters.get("location_us_markers", [])
        has_us = any(m.lower() in location for m in us) or bool(US_STATE_RE.search(location))
        if not has_us:
            return _drop("excluded-location", title)

    return True


def is_clearance(job, filters):
    """
    True if a role requires U.S. citizenship or a security clearance -- i.e. roles
    most applicants are ineligible for. These get their own priority section in
    the email. Checks the tracker's sponsorship field, the title, and (where the
    ATS gives us one) the job description.
    """
    kws = [k.lower() for k in filters.get("clearance_keywords", [])]
    if not kws:
        return False
    hay = " ".join([
        job.get("title", "") or "",
        job.get("sponsorship", "") or "",
        (job.get("content", "") or "")[:6000],
    ]).lower()
    return any(k in hay for k in kws)


def classify_season(job):
    """Return a conservative target-cycle label without rejecting ambiguity."""
    hay = " ".join([
        job.get("title", "") or "",
        job.get("year_text", "") or "",
        job.get("url", "") or "",
        (job.get("content", "") or "")[:6000],
    ]).lower()
    if re.search(r"\bsummer\s+2027\b|\b2027\s+summer\b", hay):
        return "summer_2027"
    if re.search(r"\bspring\s+2027\b|\b2027\s+spring\b", hay):
        return "spring_2027"
    if "2027" in hay:
        return "ambiguous_2027"
    return "unknown"


def job_signature(job):
    return "|".join(re.sub(r"\s+", " ", str(job.get(k) or "")).lower().strip()
                    for k in ("company", "title", "location"))


def canonical_job_key(source_name, job):
    """Normalize equivalent ATS URLs so direct and discovered feeds deduplicate."""
    url = (job.get("url") or "").strip().lower()
    greenhouse_id = re.search(r"(?:greenhouse\.io|greenhouse\.com)/[^?#]*/jobs/(\d+)", url)
    if greenhouse_id:
        return f"greenhouse:{greenhouse_id.group(1)}"
    lever_id = re.search(r"jobs\.lever\.co/[^/]+/([a-f0-9-]{20,})", url)
    if lever_id:
        return f"lever:{lever_id.group(1)}"
    ashby_id = re.search(r"jobs\.ashbyhq\.com/([^/]+)/([a-f0-9-]{20,})", url)
    if ashby_id:
        return f"ashby:{ashby_id.group(1)}:{ashby_id.group(2)}"
    # Workday commonly exposes the same requisition through en-US/fr-CA and
    # public/private site variants. The requisition suffix is the stable part.
    if "myworkdayjobs.com" in url:
        workday_host = re.search(r"https?://([^/]+)", url)
        path = url.split("?", 1)[0].rstrip("/")
        last_segment = path.rsplit("/", 1)[-1]
        workday_id = re.search(r"(?:^|_)([a-z]+-?\d+(?:-\d+)*)$", last_segment, re.I)
        if workday_id and workday_host:
            host = workday_host.group(1).lower()
            req = workday_id.group(1).lower().replace("-", "")
            return f"workday:{host}:{req}"
    if url:
        parts = urlsplit(url)
        query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                 if not k.startswith('utm_') and k not in ('ref', 'source')]
        return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip('/'), urlencode(sorted(query)), ''))
    return f"{source_name}:{job['id']}"


def canonicalize_seen_state(seen):
    """Migrate legacy URL keys without making existing roles look newly opened."""
    migrated = {}
    for key, record in seen.items():
        if key == fall_2027.STATE_KEY or key.startswith(PW_PREFIX) or not isinstance(record, dict):
            migrated[key] = record
            continue
        url = record.get("url") or (key if key.startswith("http") else "")
        if url:
            new_key = canonical_job_key("seen", {"id": key, "url": url})
            migrated.setdefault(new_key, record)
        else:
            migrated[key] = record
    return migrated


def _legacy_hourly_compensation(job):
    """Extract only explicitly hourly USD compensation; never guess conversions."""
    hay = " ".join([job.get("compensation", "") or "",
                    (job.get("content", "") or "")[:12000]])
    range_values = []
    patterns = (
        r"\$\s*(\d{2,3}(?:\.\d+)?)\s*(?:-|–|—|to)\s*\$?\s*(\d{2,3}(?:\.\d+)?)\s*(?:/|per\s+)\s*(?:hour|hr)\b",
        r"\$\s*(\d{2,3}(?:\.\d+)?)\s*(?:/|per\s+)\s*(?:hour|hr)\b",
    )
    for match in re.finditer(patterns[0], hay, re.I):
        range_values.append((float(match.group(1)) + float(match.group(2))) / 2)
    if range_values:
        return max(range_values)
    values = []
    for match in re.finditer(patterns[1], hay, re.I):
        values.append(float(match.group(1)))
    return max(values) if values else None


def _hourly_compensation_range(job):
    """Return disclosed USD hourly bounds, including annualized salary bands."""
    hay = " ".join([job.get("compensation", "") or "",
                    (job.get("content", "") or "")[:12000]])
    separator = r"(?:-|\u2013|\u2014|to)"
    hourly_range = (
        r"\$\s*(\d{1,3}(?:\.\d+)?)\s*" + separator +
        r"\s*\$?\s*(\d{1,3}(?:\.\d+)?)\s*(?:/|per\s+)(?:hour|hr)\b"
    )
    ranges = [(float(m.group(1)), float(m.group(2)))
              for m in re.finditer(hourly_range, hay, re.I)]
    if ranges:
        return max(ranges, key=lambda values: values[1])

    hourly_single = r"\$\s*(\d{1,3}(?:\.\d+)?)\s*(?:/|per\s+)(?:hour|hr)\b"
    values = [float(m.group(1)) for m in re.finditer(hourly_single, hay, re.I)]
    if values:
        value = max(values)
        return value, value

    annual_range = (
        r"(?:\$\s*)?(\d{2,3}(?:,\d{3})(?:\.\d+)?)\s*(?:USD\s*)?" +
        separator +
        r"\s*(?:\$\s*)?(\d{2,3}(?:,\d{3})(?:\.\d+)?)"
        r"(?:\s*USD)?(?:\s*(?:per\s+year|annually|annual|/\s*year))?"
    )
    annual = [(float(m.group(1).replace(",", "")) / 2080,
               float(m.group(2).replace(",", "")) / 2080)
              for m in re.finditer(annual_range, hay, re.I)
              if "$" in m.group(0) or "usd" in m.group(0).lower()]
    return max(annual, key=lambda values: values[1]) if annual else None


def _hourly_compensation(job):
    """Return the disclosed range midpoint for soft ranking."""
    pay_range = _hourly_compensation_range(job)
    return sum(pay_range) / 2 if pay_range else None


def assess_eligibility(job, candidate):
    """Explain clear eligibility evidence and concerns without filtering a role."""
    hay = " ".join([job.get("title", "") or "",
                    (job.get("content", "") or "")[:16000]]).lower()
    notes, concerns = [], []

    if candidate.get("us_citizen") and re.search(
            r"u\.s\. citizenship|required to be a u\.s\. citizen|us citizen|itar", hay):
        notes.append("US-citizenship requirement appears compatible")

    active_clearance = re.search(
        r"active (?:secret|top secret|ts/sci)|current(?:ly)? (?:hold|possess).{0,30}clearance|"
        r"must (?:hold|possess|have).{0,30}(?:secret|top secret|ts/sci) clearance", hay)
    obtainable = re.search(
        r"(?:ability|able|eligible) to obtain.{0,40}(?:clearance|secret|top secret)|"
        r"obtain and maintain.{0,40}(?:clearance|secret|top secret)", hay)
    if active_clearance and not candidate.get("holds_security_clearance"):
        concerns.append("posting appears to require an active clearance")
    elif obtainable and candidate.get("open_to_clearance"):
        notes.append("ability-to-obtain-clearance requirement appears compatible")

    gpa = candidate.get("gpa")
    gpa_matches = re.findall(
        r"(?:minimum|required|at least).{0,20}(?:gpa|grade point average).{0,10}(\d\.\d)|"
        r"(?:gpa|grade point average).{0,10}(?:of|:)?\s*(\d\.\d).{0,20}(?:minimum|required)", hay)
    gpa_requirements = [float(value) for pair in gpa_matches for value in pair if value]
    if gpa is not None and gpa_requirements:
        required = max(gpa_requirements)
        if float(gpa) >= required:
            notes.append(f"meets listed {required:.1f} GPA minimum")
        else:
            concerns.append(f"listed {required:.1f} GPA minimum exceeds current {float(gpa):.1f}")

    relevant_grad_years = {str(y) for y in candidate.get(
        "graduation_years_considered_relevant", [])}
    grad_mentions = set(re.findall(
        r"(?:graduat(?:e|es|ing|ion)|class of).{0,45}\b(20\d{2})\b", hay))
    if grad_mentions:
        if grad_mentions & relevant_grad_years:
            notes.append("graduation-year wording appears compatible")
        elif relevant_grad_years:
            concerns.append("graduation-year wording may be incompatible")

    if re.search(r"(?:must|required to) (?:be |have |hold )?.{0,20}(?:master'?s|ph\.?d|doctoral)", hay):
        concerns.append("posting may require a graduate degree")

    if concerns:
        status = "REVIEW ELIGIBILITY"
    elif notes:
        status = "LIKELY ELIGIBLE"
    else:
        status = "ELIGIBILITY UNKNOWN"
    return {"status": status, "notes": notes, "concerns": concerns}


def score_job(job, profile, candidate=None):
    """Attach an explainable fit score. Unknown fields are neutral, never negative."""
    title = job.get("title", "") or ""
    content = (job.get("content", "") or "")[:10000]
    company = job.get("company", "") or ""
    location = job.get("location", "") or ""
    title_l, hay = title.lower(), f"{title} {content}".lower()
    reasons = []

    matches = []
    role_profiles = profile.get("role_profiles", {})
    mix = profile.get("fit_growth_mix", {})
    for family, keywords in profile.get("role_keywords", {}).items():
        title_match = any(_has_term(title_l, k) for k in keywords)
        description_match = not title_match and any(_has_term(hay, k) for k in keywords)
        if title_match or description_match:
            if family in role_profiles:
                rp = role_profiles[family]
                demonstrated = float(rp.get("demonstrated_fit", 0))
                strategic = float(rp.get("strategic_value", 0))
                blended = (float(mix.get("demonstrated", 0.6)) * demonstrated
                           + float(mix.get("strategic_growth", 0.4)) * strategic)
                base = round(float(mix.get("technical_points", 40)) * blended / 100)
                if strategic - demonstrated >= 25:
                    match_type = "high-value stretch"
                elif demonstrated >= 75:
                    match_type = "strong current fit"
                else:
                    match_type = "balanced growth"
            else:
                base = int(profile.get("role_weights", {}).get(family, 0))
                demonstrated = strategic = None
                match_type = "technical fit"
            points = base if title_match else max(1, int(base * 0.75))
            matches.append((points, family, "title" if title_match else "description",
                            match_type, demonstrated, strategic))
    matches.sort(reverse=True)
    score = matches[0][0] if matches else 0
    if matches:
        points, family, evidence, match_type, demonstrated, strategic = matches[0]
        reasons.append(f"+{points} {family.replace('_', ' ')}: {match_type} ({evidence})")
        job["role_family"] = family
        job["match_type"] = match_type.upper()
        if demonstrated is not None:
            job["fit_profile"] = {"demonstrated": demonstrated, "strategic": strategic}
    else:
        job["role_family"] = "other_technical"

    preferred = [c.lower() for c in profile.get("preferred_companies", [])]
    elite_company = next((c for c in preferred
                          if re.search(r"\b" + re.escape(c) + r"\b", company.lower())), None)
    if elite_company:
        bonus = int(profile.get("preferred_company_bonus", 0))
        score += bonus
        reasons.append(f"+{bonus} elite/strategic company")

    if job.get("startup"):
        startup_cfg = profile.get("startup", {})
        bonus = int(startup_cfg.get("base_bonus", 0))
        score += bonus
        if bonus:
            reasons.append(f"+{bonus} YC startup exposure")
        if any(_has_term(hay, term) for term in startup_cfg.get("strategic_domain_keywords", [])):
            domain_bonus = int(startup_cfg.get("strategic_domain_bonus", 0))
            score += domain_bonus
            if domain_bonus:
                reasons.append(f"+{domain_bonus} strategic startup domain")

    if job.get("broad_program"):
        broad_penalty = int(profile.get("broad_program_uncertainty_penalty", 0))
        score -= broad_penalty
        reasons.append(
            f"-{broad_penalty} broad technical program; exact team/assignment unknown")

    ownership_terms = profile.get("ownership_keywords", [])
    ownership_hits = [term for term in ownership_terms if _has_term(hay, term)]
    if ownership_hits:
        ownership_bonus = int(profile.get("ownership_bonus", 0))
        score += ownership_bonus
        if ownership_bonus:
            reasons.append(f"+{ownership_bonus} ownership/production-work signal")

    season = classify_season(job)
    season_bonus = int(profile.get("season_weights", {}).get(season, 0))
    score += season_bonus
    if season_bonus:
        reasons.append(f"+{season_bonus} {season.replace('_', ' ')}")

    preferred_locs = [x.lower() for x in profile.get("preferred_locations", [])]
    if any(x in location.lower() for x in preferred_locs):
        loc_bonus = int(profile.get("location_weights", {}).get("preferred_hub", 0))
        score += loc_bonus
        reasons.append(f"+{loc_bonus} preferred engineering hub")

    hourly = _hourly_compensation(job)
    pay_range = _hourly_compensation_range(job)
    if hourly is not None:
        bonus = 0
        for threshold, points in sorted(
                ((float(k), int(v)) for k, v in profile.get("compensation_hourly_bonuses", {}).items())):
            if hourly >= threshold:
                bonus = points
        score += bonus
        job["hourly_compensation"] = hourly
        reasons.append(f"+{bonus} listed compensation (~${hourly:.2f}/hr)")

    value_routes = []
    if elite_company:
        value_routes.append("ELITE COMPANY")
    if pay_range and pay_range[1] >= float(profile.get("high_compensation_threshold", 45)):
        value_routes.append("HIGH COMPENSATION")
    if job.get("startup") and (ownership_hits or job.get("role_family") in
                               set(profile.get("strategic_role_families", []))):
        value_routes.append("HIGH-UPSIDE STARTUP")
    if job.get("broad_program"):
        value_routes.append("BROAD TECHNICAL PROGRAM")
    elif job.get("role_family") in set(profile.get("current_fit_role_families", [])):
        value_routes.append("STRONG CURRENT FIT")
    elif job.get("role_family") in set(profile.get("strategic_role_families", [])):
        value_routes.append("HIGH-VALUE TECHNICAL STRETCH")
    trading_firms = [name.lower() for name in profile.get("trading_firms", [])]
    trading_stretch = any(re.search(r"\b" + re.escape(name) + r"\b", company.lower())
                          for name in trading_firms)
    if trading_stretch:
        value_routes.append("TRADING-FIRM ENGINEERING — STRETCH")
        readiness_penalty = int(profile.get("trading_readiness_penalty", 0))
        score -= readiness_penalty
        if readiness_penalty:
            reasons.append(f"-{readiness_penalty} current interview-readiness adjustment")
    if not value_routes:
        value_routes.append("BALANCED UPGRADE CANDIDATE")
    reasons.insert(0, "Why included: " + " / ".join(value_routes))

    thresholds = profile.get("tier_thresholds", {})
    if trading_stretch:
        tier = "QUANT ENGINEERING STRETCH"
    elif score >= int(thresholds.get("high_priority", 45)):
        tier = "HIGH PRIORITY"
    elif score >= int(thresholds.get("good_match", 25)):
        tier = "GOOD MATCH"
    else:
        tier = "POSSIBLE MATCH"
    eligibility = assess_eligibility(job, candidate or {})
    for note in eligibility["notes"]:
        reasons.append(f"Eligibility: {note}")
    for concern in eligibility["concerns"]:
        reasons.append(f"Eligibility check: {concern}")
    job.update({"score": score, "tier": tier, "reasons": reasons,
                "value_routes": value_routes, "trading_stretch": trading_stretch,
                "season": season,
                "eligibility": eligibility})
    return job


# ----------------------------- email --------------------------------------- #
def _collapse_locations(jobs):
    """One line per role: the same company+title posted in N locations becomes
    a single entry ('New York, Palo Alto +2 more') linking to the first URL.
    Display-only -- every posting is still tracked individually in seen state."""
    merged, order = {}, []
    for j in jobs:
        key = ((j.get("company") or "").lower(), j["title"].strip().lower())
        if key not in merged:
            m = dict(j)
            m["_locs"] = []
            merged[key] = m
            order.append(key)
        loc = (j.get("location") or "").strip()
        if loc and loc not in merged[key]["_locs"]:
            merged[key]["_locs"].append(loc)
    out = []
    for key in order:
        m = merged[key]
        locs = m.pop("_locs")
        if len(locs) > 3:
            m["location"] = " · ".join(locs[:3]) + f" +{len(locs) - 3} more"
        else:
            m["location"] = " · ".join(locs)
        out.append(m)
    return out


def _job_li(job, with_company=True):
    company = job.get("company") if with_company else None
    pin = "&#128205; " if job.get("_ploc") else ""
    label = pin + (f"{escape(company)} &mdash; {escape(job['title'])}"
             if company else escape(job["title"]))
    loc = f" &mdash; {escape(job['location'])}" if job["location"] else ""
    reasons = "; ".join(job.get("reasons", []))
    why = f"<br><small style='color:#666'>Score {job.get('score', 0)}: {escape(reasons)}</small>" if reasons else ""
    return f"<li><a href='{escape(job['url'])}'>{label}</a>{loc}{why}</li>"


def build_email_html(grouped, baseline=False, filters=None, max_roles=None):
    intro = (
        "Baseline of currently-open roles. Future emails will contain only "
        "<b>newly discovered</b> postings."
        if baseline
        else "These internship postings were newly discovered since the previous check:"
    )
    parts = [f"<p>{intro}</p>"]

    all_jobs = []
    for firm in grouped:
        for j in grouped[firm]:
            j = dict(j)
            j.setdefault("company", firm)
            all_jobs.append(j)

    all_jobs.sort(key=lambda j: (bool(j.get("trading_stretch")),
                                 -j.get("score", 0),
                                 (j.get("company") or "").lower(),
                                 (j.get("title") or "").lower()))
    total = len(all_jobs)
    if max_roles and total > max_roles:
        all_jobs = all_jobs[:max_roles]
        parts.append(
            f"<p style='padding:8px 12px;background:#fff7ed;border-left:4px solid #ea580c'>"
            f"Showing the top {max_roles} of {total} new matches. The remaining "
            f"{total - max_roles} matches are retained in the generated reports.</p>"
        )

    tiers = {"HIGH PRIORITY": [], "GOOD MATCH": [], "POSSIBLE MATCH": [],
             "QUANT ENGINEERING STRETCH": []}
    for j in all_jobs:
        tiers.setdefault(j.get("tier", "POSSIBLE MATCH"), []).append(j)

    meta = [
        ("HIGH PRIORITY", "&#9889; HIGH PRIORITY", "#b42318", "Exceptional fit; review and apply quickly."),
        ("GOOD MATCH", "&#9989; GOOD MATCH", "#2f6f4f", "Clearly relevant and worth reviewing."),
        ("POSSIBLE MATCH", "POSSIBLE MATCH", "#777", "Potentially relevant; retained because coverage matters."),
        ("QUANT ENGINEERING STRETCH", "QUANT-FIRM ENGINEERING — STRETCH", "#6b5b95",
         "High upside, but currently lower priority because interview preparation is substantial."),
    ]
    for tier, header, color, sub in meta:
        jobs = _collapse_locations(tiers[tier])
        if not jobs:
            continue
        jobs.sort(key=lambda j: (-j.get("score", 0), (j.get("company") or "").lower()))
        parts.append(
            f"<div style='border-left:4px solid {color};padding:4px 12px;margin:16px 0'>"
            f"<h3 style='margin:4px 0'>{header} &mdash; {len(jobs)} role(s)</h3>"
            + (f"<p style='margin:2px 0;color:#888;font-size:12px'>{sub}</p>" if sub else "")
            + "<ul>"
        )
        for j in jobs:
            parts.append(_job_li(j))
        parts.append("</ul></div>")

    parts.append(
        "<p style='color:#888;font-size:12px'>Sent automatically by your "
        "internship watcher.</p>"
    )
    return "\n".join(parts)


def build_new_match_email_batches(grouped, lower_tier_limit=25, batch_size=50):
    """Return email-sized groups while never dropping a HIGH PRIORITY match.

    Lower tiers remain capped across the sweep. High-priority results are split
    across as many messages as necessary, protecting deliverability without
    hiding the strongest opportunities.
    """
    jobs = []
    for firm, firm_jobs in grouped.items():
        for job in firm_jobs:
            item = dict(job)
            item.setdefault("company", firm)
            jobs.append(item)
    jobs.sort(key=lambda j: (-j.get("score", 0),
                             (j.get("company") or "").lower(),
                             (j.get("title") or "").lower()))
    high = [j for j in jobs if j.get("tier") == "HIGH PRIORITY"]
    lower = [j for j in jobs if j.get("tier") != "HIGH PRIORITY"]
    if lower_tier_limit is not None:
        lower = lower[:max(0, int(lower_tier_limit))]

    selected = high + lower
    size = max(1, int(batch_size))
    batches = []
    for start in range(0, len(selected), size):
        batch = {}
        for job in selected[start:start + size]:
            batch.setdefault(job.get("company") or "Unknown", []).append(job)
        batches.append(batch)
    return batches


class MailDeliveryError(RuntimeError):
    """Sanitized SMTP failure: do not log response bodies or addresses."""

    def __init__(self, reason, *, uncertain=False):
        super().__init__(reason)
        self.uncertain = uncertain


def _notification_id(subject, html):
    return hashlib.sha256(json.dumps([subject, html], ensure_ascii=False).encode()).hexdigest()


def pending_mail(state):
    queue = state.get(OUTBOX_KEY, [])
    if not isinstance(queue, list):
        raise ValueError("Invalid watcher outbox")
    ids = set()
    for item in queue:
        if (not isinstance(item, dict)
                or not isinstance(item.get("subject"), str)
                or not isinstance(item.get("html"), str)
                or item.get("id") != _notification_id(item["subject"], item["html"])
                or type(item.get("uncertain_attempts", 0)) is not int
                or item.get("uncertain_attempts", 0) < 0
                or item["id"] in ids):
            raise ValueError("Invalid watcher outbox entry")
        ids.add(item["id"])
    return queue


def stage_state(state, messages):
    """Watch history and every intended notification share one checkpoint."""
    queue = list(pending_mail(state))
    ids = {item["id"] for item in queue}
    for subject, html in messages:
        ident = _notification_id(subject, html)
        if ident not in ids:
            queue.append({"id": ident, "subject": subject, "html": html})
            ids.add(ident)
    if queue:
        state[OUTBOX_KEY] = queue
    else:
        state.pop(OUTBOX_KEY, None)
    save_json(SEEN_FILE, state)
    print(f"Pending notification batches: {len(queue)}")


def _pre_delivery_transient(err):
    if isinstance(err, ssl.SSLCertVerificationError):
        return False
    if isinstance(err, smtplib.SMTPResponseException):
        return 400 <= err.smtp_code < 500
    return isinstance(err, (smtplib.SMTPServerDisconnected, OSError))


def send_email(subject, html, *, message_id=None):
    host = os.environ.get("SMTP_HOST") or "smtp.gmail.com"
    user = os.environ.get("SMTP_USERNAME")
    password = os.environ.get("SMTP_PASSWORD")
    to_addr = os.environ.get("EMAIL_TO") or user
    if not (user and password and to_addr):
        raise MailDeliveryError("SMTP settings incomplete")
    try:
        port = int(os.environ.get("SMTP_PORT") or "465")
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise MailDeliveryError("Invalid SMTP port") from None

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = to_addr
    if message_id:
        msg["Message-ID"] = f"<{message_id}@internship-watcher.invalid>"
    msg.attach(MIMEText(html, "html", "utf-8"))
    wire = msg.as_string()
    tls = ssl.create_default_context()

    for attempt in range(2):
        server = None
        phase = "connect"
        try:
            server = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT, context=tls)
            phase = "login"
            server.login(user, password)
            phase = "send"
            refused = server.sendmail(user, [to_addr], wire)
            if refused:
                raise MailDeliveryError("SMTP refused the configured recipient")
        except (smtplib.SMTPException, OSError) as e:
            if phase in ("connect", "login") and attempt == 0 and _pre_delivery_transient(e):
                print(f"Transient SMTP {phase} failure before delivery; retrying once.")
                time.sleep(2)
                continue
            code = getattr(e, "smtp_code", None)
            suffix = f", status {code}" if isinstance(code, int) else ""
            uncertain = phase == "send" and not isinstance(e, (
                smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused,
                smtplib.SMTPNotSupportedError))
            note = "; acceptance may be unknown" if uncertain else ""
            raise MailDeliveryError(f"SMTP {phase} failed ({type(e).__name__}{suffix}{note})",
                                    uncertain=uncertain) from None
        finally:
            if server is not None:
                # The DATA response, not a subsequent QUIT, determines acceptance.
                try:
                    server.close()
                except (smtplib.SMTPException, OSError):
                    pass
        break
    print("Notification accepted by the SMTP server.")


def deliver_pending_mail(*, retry_uncertain=False):
    state = load_seen_state()
    queued = pending_mail(state)
    needs_review = [m for m in queued if m.get("uncertain_attempts", 0) >= MAX_UNCERTAIN_ATTEMPTS]
    eligible = queued if retry_uncertain else [m for m in queued if m not in needs_review]
    if needs_review and not retry_uncertain:
        print(f"::warning title=Notification delivery needs review::{len(needs_review)} "
              "batches retained after repeated uncertain SMTP outcomes. "
              "Check the dedicated inbox before choosing manual retry.")
    for item in eligible[:MAX_SENDS_PER_RUN]:
        try:
            send_email(item["subject"], item["html"], message_id=item["id"])
        except MailDeliveryError as error:
            if error.uncertain:
                item["uncertain_attempts"] = item.get("uncertain_attempts", 0) + 1
                save_json(SEEN_FILE, state)
                if item["uncertain_attempts"] >= MAX_UNCERTAIN_ATTEMPTS:
                    print("::warning title=Notification quarantined::One batch is retained "
                          "for manual review after repeated uncertain SMTP outcomes.")
            raise
        remaining = [m for m in pending_mail(state) if m["id"] != item["id"]]
        if remaining:
            state[OUTBOX_KEY] = remaining
        else:
            state.pop(OUTBOX_KEY, None)
        save_json(SEEN_FILE, state)
    remaining_count = len(pending_mail(state))
    print(f"Pending notification batches after delivery: {remaining_count}")
    if remaining_count and os.environ.get("GITHUB_ACTIONS") == "true":
        print("::warning title=Pending notification backlog::More staged batches remain.")


# ----------------------------- open-roles report --------------------------- #
OPEN_ROLES_FILE = os.environ.get("OPEN_ROLES_FILE", "state/OPEN_ROLES.md")


def write_open_roles(current):
    """Regenerate OPEN_ROLES.md every run: a browsable snapshot of every
    relevant role open right now (not just the new ones that get emailed).
    Committed alongside personal seen state, so it's always live on GitHub."""
    by_src = {}
    for rec in current.values():
        j = dict(rec["job"])
        j.setdefault("company", rec["src"])
        by_src.setdefault(rec["src"], []).append(j)

    def md_line(j):
        title = j["title"].replace("[", "(").replace("]", ")")
        company = (j.get("company") or "").replace("[", "(").replace("]", ")")
        loc = f" — {j['location']}" if j.get("location") else ""
        return f"- [{company} — {title}]({j.get('url', '')}){loc}"

    stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    lines = [
        "# Open roles right now",
        "",
        f"_Auto-generated each run; do not hand-edit. Last update: {stamp}. "
        f"{len(current)} posting(s) currently open and matching filters._",
        "",
    ]
    for src in sorted(by_src):
        collapsed = _collapse_locations(by_src[src])
        lines += [f"## {src} ({len(collapsed)})", ""]
        lines += [md_line(j) for j in collapsed]
        lines.append("")

    _ensure_parent(OPEN_ROLES_FILE)
    with open(OPEN_ROLES_FILE, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    print(f"{OPEN_ROLES_FILE} written: {len(current)} open role(s).")


# ----------------------------- top picks ----------------------------------- #
TOP_PICKS_FILE = os.environ.get("TOP_PICKS_FILE", "state/TOP_PICKS.md")

# Legacy location matchers retained only for compatibility with older generated
# reports. Current ranking reads preferred locations from config.json.
GOOD_LOC_RE = re.compile(
    # --- United States (cities) ---
    r"new york|nyc|manhattan|brooklyn|"
    r"san francisco|sf|bay area|palo alto|menlo|mountain view|sunnyvale|"
    r"santa clara|san jose|redwood|cupertino|"
    r"boston|cambridge, ma|somerville|"
    r"chicago|evanston|"
    r"austin|dallas|houston|"
    r"seattle|bellevue|redmond|kirkland|"
    r"los angeles|santa monica|el segundo|pasadena|culver city|"
    r"miami|tampa|jupiter, fl|west palm|"
    r"philadelphia|bala cynwyd|"
    r"san diego|la jolla|"
    r"washington|arlington|mclean|reston|chantilly|bethesda|d\.c\.|dc|"
    r"atlanta|denver|boulder|stamford|greenwich|"
    r"remote - us|remote, us|remote \(us|us remote|remote-us|united states|usa|"
    # --- Western Europe (cities + countries) ---
    r"dublin|ireland|london|united kingdom|uk|england|"
    r"amsterdam|netherlands|rotterdam|"
    r"zurich|geneva|switzerland|"
    r"paris|france|frankfurt|munich|berlin|germany|"
    r"madrid|barcelona|spain|milan|rome|italy|"
    r"stockholm|sweden|copenhagen|denmark|oslo|norway|helsinki|finland|"
    r"brussels|belgium|vienna|austria|luxembourg|lisbon|portugal|dublin|"
    r"sydney|melbourne|australia|brazil|sao paulo|"
    # --- US state-code fallback (last resort) ---
    r"(ny|ca|ma|il|tx|wa|fl|pa|va|md|ga|co|ct|nj|az|nc|oh|mi|mn|or)",
    re.I,
)
BAD_LOC_RE = re.compile(
    r"india|china|bangalore|hyderabad|pune|mumbai|delhi|chennai|gurgaon|noida|"
    r"shanghai|beijing|shenzhen|guangzhou|suzhou|hangzhou|wuhan|xiamen|hefei|"
    r"chengdu|zhongshan|malaysia|penang|kuala lumpur|philippines|manila|"
    r"vietnam|hanoi|ho chi minh|indonesia|jakarta|thailand|bangkok|taiwan|"
    r"taipei|hsinchu|tainan|korea|seoul|japan|tokyo|brazil|sao paulo|mexico|"
    r"guadalajara|monterrey|poland|krakow|warsaw|romania|bucharest|bulgaria|"
    r"sofia|egypt|cairo|turkey|israel|argentina|cordoba|belarus|minsk|"
    r"sri lanka|africa|dubai|riyadh|saudi|new zealand|auckland|australia|"
    r"sydney|melbourne|canada|toronto|vancouver|ottawa|montreal|"
    r"singapore|hong kong",
    re.I,
)

# US-only search scope. NON_US_RE names places clearly outside the US.
# US_LOC_RE is a positive US matcher
# used only to rescue a co-listed role ("London / New York"). A role is dropped
# only when its location clearly names a non-US place AND names no US place --
# empty/ambiguous locations are KEPT so US roles are never silently dropped.
NON_US_RE = re.compile(
    r"\bindia\b|china|bangalore|hyderabad|pune|mumbai|delhi|chennai|gurgaon|"
    r"noida|shanghai|beijing|shenzhen|guangzhou|suzhou|hangzhou|wuhan|xiamen|"
    r"hefei|chengdu|zhongshan|malaysia|penang|kuala lumpur|philippines|manila|"
    r"vietnam|hanoi|ho chi minh|indonesia|jakarta|thailand|bangkok|taiwan|"
    r"taipei|hsinchu|tainan|korea|seoul|japan|tokyo|brazil|sao paulo|"
    r"(?<!new )mexico|guadalajara|monterrey|queretaro|poland|krakow|warsaw|"
    r"romania|bucharest|bulgaria|sofia|egypt|cairo|turkey|israel|argentina|"
    r"cordoba|belarus|minsk|sri lanka|africa|dubai|riyadh|saudi|new zealand|"
    r"auckland|australia|sydney|melbourne|canada|toronto|vancouver|ottawa|"
    r"montreal|ontario|quebec|alberta|manitoba|saskatchewan|\bcad\b|"
    r"singapore|hong kong|"
    # Western Europe -- previously allowed, now excluded (US-only)
    r"united kingdom|england|scotland|wales|\buk\b|london|dublin|ireland|"
    r"amsterdam|netherlands|rotterdam|the hague|zurich|geneva, |switzerland|"
    r"paris|france|frankfurt|munich|berlin|hamburg|germany|"
    r"madrid|barcelona|spain|milan|rome|italy|"
    r"stockholm|sweden|copenhagen|denmark|oslo|norway|helsinki|finland|"
    r"brussels|belgium|vienna|austria|luxembourg|lisbon|portugal|"
    r"\beurope\b|\bemea\b|\bapac\b|\blatam\b",
    re.I,
)
NON_US_COUNTRY_CODE_RE = re.compile(
    r"(?:^|,|\s)\s*(?:de|gb|uk|fr|es|it|nl|ie|ch|at|be|pt|se|no|dk|fi|pl|"
    r"ro|bg|cz|hu|gr|tr|il|in|cn|jp|kr|sg|hk|tw|au|nz|ca|mx|br)\s*$",
    re.I,
)
US_LOC_RE = re.compile(
    r"new york|nyc|manhattan|brooklyn|new jersey|jersey city|"
    r"san francisco|\bsf\b|bay area|palo alto|menlo|mountain view|sunnyvale|"
    r"santa clara|san jose|redwood|cupertino|"
    r"boston|cambridge, ma|somerville|chicago|evanston|"
    r"austin|dallas|houston|seattle|bellevue|redmond|kirkland|"
    r"los angeles|santa monica|el segundo|pasadena|culver city|"
    r"miami|tampa|west palm|jupiter, fl|philadelphia|bala cynwyd|radnor|"
    r"san diego|la jolla|new mexico|albuquerque|santa fe|"
    r"washington|arlington|mclean|reston|chantilly|bethesda|d\.c\.|"
    r"atlanta|denver|boulder|stamford|greenwich|"
    r"united states|\busa\b|u\.s\.|remote - us|remote us|us remote|remote, us|"
    r"\b(ny|ca|ma|il|tx|wa|fl|pa|va|md|ga|co|ct|nj|az|nc|oh|mi|mn|or|nm|dc)\b",
    re.I,
)


def _is_us_location(loc):
    """True unless the location clearly names a non-US place with no US co-listing.
    Empty/unknown locations return True (kept) to avoid silent US drops."""
    s = (loc or "").strip()
    if not s:
        return True
    country_code = NON_US_COUNTRY_CODE_RE.search(s)
    if country_code:
        prefix = s[:country_code.start()]
        if not (US_LOC_RE.search(prefix) or US_STATE_RE.search(prefix)):
            return False
    clearly_foreign = NON_US_RE.search(s)
    has_us = US_LOC_RE.search(s) or US_STATE_RE.search(s)
    return not (clearly_foreign and not has_us)


def _is_us_job(job):
    """Reject explicitly foreign-only jobs, including generic-location cards."""
    location = job.get("location") or ""
    if not _is_us_location(location):
        return False

    title = job.get("title") or ""
    if NON_US_RE.search(title) and not (US_LOC_RE.search(title) or US_STATE_RE.search(title)):
        return False

    # Ignore Workday language prefixes such as /fr-CA/ and inspect the job slug.
    url = job.get("url") or ""
    slug = url.split("/job/", 1)[-1] if "/job/" in url else url.rsplit("/", 1)[-1]
    if NON_US_RE.search(slug) and not (US_LOC_RE.search(slug) or re.search(r"\bUS[-_]", slug, re.I)):
        return False

    if not location.strip() or location.lower() in {"multiple locations", "various locations", "remote"}:
        content = (job.get("content") or "")[:12000]
        based = re.search(
            r"(?:role|position|internship|job)\s+(?:is\s+)?(?:based|located)\s+in\s+([^.;\n]{2,100})",
            content, re.I,
        )
        if based and not _is_us_location(based.group(1)):
            return False
    return True


def write_top_picks(current):
    """Write every high-priority and good match, independent of US city."""
    picks = []
    for rec in current.values():
        j = rec["job"]
        if j.get("tier") not in ("HIGH PRIORITY", "GOOD MATCH"):
            continue
        picks.append(j)
    picks.sort(key=lambda j: (-j.get("score", 0),
                              (j.get("company") or "").lower(),
                              (j.get("title") or "").lower()))

    stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    lines = [
        "# Top matches (auto-generated)",
        "",
        f"_{len(picks)} of {len(current)} open roles are High Priority or Good Match. "
        f"Rebuilt every sweep: {stamp}._",
        "",
        "Ranking is explainable and coverage-first: technical fit dominates; company, "
        "season, compensation, and location are smaller signals.",
        "",
    ]
    seen_tier = None
    for j in picks:
        tier = j.get("tier", "GOOD MATCH")
        if tier != seen_tier:
            lines += [f"## {tier}", ""]
            seen_tier = tier
        title = (j.get("title") or "").replace("[", "(").replace("]", ")")
        company = (j.get("company") or "").replace("[", "(").replace("]", ")")
        location = f" — {j['location']}" if j.get("location") else ""
        reasons = "; ".join(j.get("reasons", []))
        lines.append(f"- [{company} — {title}]({j.get('url', '')}) — score {j.get('score', 0)}{location}")
        if reasons:
            lines.append(f"  - Why: {reasons}")

    _ensure_parent(TOP_PICKS_FILE)
    with open(TOP_PICKS_FILE, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    print(f"{TOP_PICKS_FILE} written: {len(picks)} pick(s).")


# ----------------------------- weekly digest -------------------------------- #
# Sources that belong in the Sunday digest: competitions, events, programs,
# scholarships, hackathons, research/abroad. Company job boards ("Quant SPA",
# "Page", "Firm SPA") are internship-hunting and stay OUT. The optional digest
# is deliberately separate from internship notifications.
DIGEST_PREFIXES = (
    "competition", "hackathon", "scholarship", "fellowship", "abroad",
    "program", "natsec", "lab", "gt", "conference", "grant",
)


def _is_digest_source(firm):
    """Explicit `digest: true/false` in config wins; otherwise fall back to the
    name prefix so newly-added Competition:/Hackathon:/... entries opt in
    automatically."""
    if "digest" in firm:
        return bool(firm["digest"])
    name = (firm.get("name") or "").strip().lower()
    return name.split(":")[0].strip().rstrip("s") in {
        p.rstrip("s") for p in DIGEST_PREFIXES}


def run_digest_sweep(config, seen):
    """Poll ONLY the competition/event/program sources and report what changed
    since last week. Returns (changed_items, updated_seen_state).

    A source's first-ever sighting is recorded silently -- otherwise the first
    digest would scream that all ~60 sources are 'new'."""
    sources = [f for f in config.get("firms", [])
               if f.get("enabled", True) and _is_digest_source(f)]
    print(f"Digest sweep: polling {len(sources)} competition/program source(s)")
    changed, new_seen = [], dict(seen)
    # Only URLs we've already fingerprinted can be judged "changed". A URL
    # present only under the OLD url-only key has no recorded content hash, so
    # its first fingerprint is a silent baseline -- otherwise the first run
    # after this change would report every source as new.
    fingerprinted = {_pw_url(k) for k in seen if k.startswith(PW_PREFIX)}

    def poll(firm):
        """Fetch one source. Returns (firm, items) -- never raises."""
        fetcher = FETCHERS.get(firm.get("ats"))
        if not fetcher:
            print(f"  - {firm.get('name','?')}: unknown ats")
            return firm, []
        try:
            return firm, fetcher(firm)
        except Exception as e:  # noqa: BLE001 -- one dead page must not kill the digest
            print(f"  x {firm.get('name','?')} skipped: {e}")
            return firm, []

    # Parallel: ~100 pages sequentially takes many minutes (same reason
    # autodiscover is threaded -- see gotcha #3 in CLAUDE.md).
    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(poll, sources))

    for firm, items in results:
        for j in items:
            url = (j.get("url") or "").strip().lower()
            key = (_pw_key(url, j["id"]) if j.get("pagewatch")
                   else (url or f"{firm.get('name')}:{j['id']}"))
            if key in new_seen:
                continue
            # Known fingerprint that moved => a real change worth emailing.
            if url in fingerprinted:
                changed.append({
                    "name": firm.get("name", "") or j.get("company", ""),
                    "url": firm.get("url") or j.get("url", ""),
                    "title": j.get("title", ""),
                })
            new_seen[key] = {"title": j.get("title", ""), "url": j.get("url", "")}

    print(f"Digest sweep: {len(changed)} source(s) changed since last week.")
    return changed, new_seen


def _digest_group(name):
    """Bucket a source name into an email section."""
    head = (name or "").split(":")[0].strip().lower()
    if head.startswith("competition") or head.startswith("hackathon"):
        return "competitions"
    if head.startswith("scholarship") or head.startswith("fellowship") or head.startswith("grant"):
        return "money"
    if head.startswith("abroad") or head.startswith("lab"):
        return "research"
    return "programs"


def stage_weekly_digest():
    """Sunday email. Two halves:
      1) LIVE -- competition/program pages that CHANGED this week (i.e. an
         application probably just opened), discovered by run_digest_sweep.
      2) The PROGRAMS.md master calendar, so nothing with a deadline slips.
    Deliberately excludes internship postings because those run through the
    normal watcher and notification state."""
    config = load_config() or {}
    seen = canonicalize_seen_state(load_seen_state())

    changed, new_seen = [], seen
    try:
        changed, new_seen = run_digest_sweep(config, seen)
    except Exception as e:  # noqa: BLE001 -- still send the calendar if polling dies
        print(f"  x digest sweep failed, sending calendar only: {e}")

    parts = [
        "<p style='font-size:15px'><b>Weekly competitions &amp; opportunities "
        "digest.</b> Trading competitions, math &amp; CS contests, hackathons, "
        "CTFs, scholarships, fellowships, research and abroad programs &mdash; "
        "everything worth chasing that isn't a job posting.</p>"
    ]

    if changed:
        buckets = {"competitions": [], "programs": [], "money": [], "research": []}
        for c in changed:
            buckets[_digest_group(c["name"])].append(c)
        labels = [
            ("competitions", "&#127942; Competitions &amp; hackathons", "#b45309"),
            ("programs", "&#128188; Programs &amp; events", "#1553b0"),
            ("money", "&#128176; Scholarships &amp; fellowships", "#2f6f4f"),
            ("research", "&#128300; Research &amp; abroad", "#5b3fa0"),
        ]
        parts.append(
            "<div style='border-left:4px solid #b45309;padding:6px 12px;margin:16px 0;"
            "background:#fffbeb'><h3 style='margin:4px 0'>&#9889; CHANGED THIS WEEK "
            f"&mdash; {len(changed)} page(s)</h3><p style='margin:2px 0;color:#666;"
            "font-size:12px'>These pages moved since last Sunday, which usually means "
            "applications just opened. Check them first.</p></div>"
        )
        for key, label, color in labels:
            if not buckets[key]:
                continue
            parts.append(f"<h3 style='margin:14px 0 4px;color:{color}'>{label}</h3><ul>")
            for c in buckets[key]:
                nm = escape(c["name"]) or "source"
                parts.append(f"<li><a href='{escape(c['url'])}'>{nm}</a></li>")
            parts.append("</ul>")
    else:
        parts.append(
            "<p style='color:#666'>No watched competition/program page changed this "
            "week. The calendar below is still the thing to work off of.</p>"
        )

    try:
        programs = open("PROGRAMS.md", encoding="utf-8").read()
        body = re.sub(r"^# (.*)$", r"<h2>\1</h2>", programs, flags=re.M)
        body = re.sub(r"^## (.*)$", r"<h3>\1</h3>", body, flags=re.M)
        body = re.sub(r"^- (.*)$", r"<li>\1</li>", body, flags=re.M)
        body = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", body)
        body = re.sub(r"\[(.+?)\]\((https?://[^)]+)\)", r"<a href='\2'>\1</a>", body)
        parts.append(f"<hr><h2>&#128197; The calendar</h2>{body}")
    except FileNotFoundError:
        parts.append("<hr><p>PROGRAMS.md not found &mdash; calendar unavailable.</p>")

    # Clickable index of everything being watched, straight from config.json so
    # it can never drift out of date. The calendar above names programs; this
    # makes every one of them one click away.
    idx = {"competitions": [], "programs": [], "money": [], "research": []}
    for f in config.get("firms", []):
        if f.get("enabled", True) and _is_digest_source(f) and f.get("url"):
            idx[_digest_group(f.get("name", ""))].append(
                (f.get("name", ""), f["url"]))
    if any(idx.values()):
        parts.append(
            "<hr><h2>&#128279; Every page being watched</h2>"
            "<p style='color:#888;font-size:12px'>Checked every Sunday. A change "
            "here is what triggers the alert at the top.</p>"
        )
        for key, label in (("competitions", "Competitions &amp; hackathons"),
                           ("programs", "Programs &amp; events"),
                           ("money", "Scholarships &amp; fellowships"),
                           ("research", "Research &amp; abroad")):
            if not idx[key]:
                continue
            parts.append(f"<h4 style='margin:12px 0 4px'>{label}</h4>"
                         "<ul style='font-size:13px'>")
            for nm, u in sorted(idx[key]):
                short = escape(re.sub(r"^[^:]+:\s*", "", nm) or nm)
                parts.append(f"<li><a href='{escape(u)}'>{short}</a></li>")
            parts.append("</ul>")

    parts.append(
        "<p style='color:#888;font-size:12px'>Sent every Sunday by your watcher. "
        "This manual digest contains competitions and programs only; internship "
        "alerts run separately.</p>"
    )

    stage_state(new_seen, [(
        "[Watcher] Weekly competitions digest"
        + (f" - {len(changed)} page(s) changed" if changed else ""),
        "\n".join(parts),
    )])


# ----------------------------- main ---------------------------------------- #
def collect_fall_match(matches, key, job, term, settings):
    if not fall_2027.direct_link(job) or not _is_us_job(job):
        return
    clean_job = dict(job, content=fall_2027.description(job))
    eligibility = fall_2027.assess_candidate(
        clean_job, settings["candidate"], assess_eligibility)
    match = fall_2027.select(clean_job, term, settings, eligibility,
                             _hourly_compensation_range(clean_job))
    if match:
        previous = matches.get(key)
        if previous is None or match["rank"] >= previous["rank"]:
            matches[key] = match


def hydrate_fall_workday(candidates):
    """Bound additional detail calls and leave existing legacy fetches untouched."""
    if not candidates:
        return []
    by_board = {}
    for _, firm, job in sorted(candidates, key=lambda candidate: candidate[0]):
        if str(job["id"]).startswith("/job/"):
            board = (firm["host"], firm["tenant"], firm["site"])
            jobs = by_board.setdefault(board, [])
            if len(jobs) < 2:
                jobs.append((firm["name"], job))

    def read_board(entry):
        (host, tenant, site), jobs = entry
        for name, job in jobs:
            try:
                content, location = _workday_job_description(
                    host, tenant, site, job["id"], [False])
            except (requests.RequestException, ValueError) as error:
                print(f"  Fall Workday detail unavailable for {name}: {error}")
                break
            yield name, dict(job, content=content, location=location or job["location"])

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = pool.map(lambda board: list(read_board(board)), list(by_board.items())[:6])
        return [record for board in results for record in board]


def stage_watcher():
    if os.environ.get("DIGEST_MODE") == "1":
        stage_weekly_digest()
        return

    config = load_config()
    if not config:
        print(f"ERROR: {CONFIG_FILE} is missing or invalid.", file=sys.stderr)
        sys.exit(1)

    filters = config.get("filters", {})
    ranking = config.get("ranking", {})
    candidate = config.get("profile", {})
    source_policy = config.get("source_policy", {})
    disabled_names = set(source_policy.get("disabled_names", []))
    enabled_names = set(source_policy.get("enabled_names", []))
    disabled_prefixes = tuple(source_policy.get("disabled_name_prefixes", []))
    # Normalize legacy/locale-variant URLs before comparing this sweep so a
    # different ATS presentation cannot masquerade as a newly opened role.
    seen = canonicalize_seen_state(load_seen_state())
    first_run = not any(key not in {OUTBOX_KEY, fall_2027.STATE_KEY} for key in seen)
    fall_settings = config.get("fall_2027", {})
    fall_enabled = fall_settings.get("enabled") is True
    fall_matches = {}
    fall_only_keys = set()
    official_legacy_keys = set()
    fall_detail_jobs = []

    current = {}        # key -> job (everything relevant right now)
    grouped_new = {}    # firm -> [jobs] (relevant AND not seen before)
    sigs_this_run = set()  # company|title|location, for cross-source dedup
    seen_signatures = {r.get("signature") for r in seen.values() if isinstance(r, dict)} - {None}
    observed_keys = {}
    warmed_sources = set()

    # Hard ceiling on the whole sweep. If we blow through it, stop polling and
    # send what we have -- an email with most of the roles beats no email.
    run_budget = int(os.environ.get("RUN_BUDGET_SECONDS", "1500"))
    started = time.time()
    sweep_complete = True
    attempted_sources = 0
    successful_sources = 0
    failed_sources = []
    critical_failures = []
    must_cover = set(source_policy.get("must_cover", []))
    must_cover_status = {name: "not attempted" for name in must_cover}

    tracker_kinds = {"github_md", "github_json"}
    # Fetch required trackers up front so a slow board cannot starve discovery.
    # Rank direct ATS records before trackers so authoritative URLs/details win.
    ordered_firms = sorted(config.get("firms", []), key=lambda f: (
        f.get("ats") in tracker_kinds, f.get("name") not in must_cover))
    prefetched = {}
    for firm in ordered_firms:
        name = firm.get("name")
        if not (name in must_cover and firm.get("ats") in tracker_kinds
                and firm.get("enabled", True) and not _is_digest_source(firm)):
            continue
        if name not in enabled_names and (name in disabled_names or name.startswith(disabled_prefixes)):
            continue
        if time.time() - started > run_budget:
            break
        try:
            prefetched[name] = FETCHERS[firm["ats"]](firm)
        except Exception as e:
            prefetched[name] = e

    for firm in ordered_firms:
        if not firm.get("enabled", True):
            continue
        # Competitions, scholarships, events, and programs belong only in the
        # manually requested digest, never the three-hour internship alerts.
        if _is_digest_source(firm):
            continue
        name = firm.get("name", "?")
        if name not in enabled_names and (name in disabled_names or name.startswith(disabled_prefixes)):
            continue
        if name not in prefetched and time.time() - started > run_budget:
            if sweep_complete:
                print("  ! run budget hit -- skipping unfetched sources this run")
            sweep_complete = False
            continue
        fetcher = FETCHERS.get(firm.get("ats"))
        if not fetcher:
            print(f"  - {name}: skipped (unknown ats '{firm.get('ats')}')")
            failed_sources.append(name)
            continue
        attempted_sources += 1
        if name in must_cover:
            must_cover_status[name] = "attempted"
        try:
            if name in prefetched:
                result = prefetched[name]
                if isinstance(result, Exception):
                    raise result
                jobs = result
            else:
                jobs = fetcher(firm)
        except Exception as e:  # noqa: BLE001 -- skip any firm that errors, never crash
            print(f"  x {name} skipped: {e}")
            failed_sources.append(name)
            if firm.get("critical", False) or name in must_cover:
                critical_failures.append(name)
            if name in must_cover:
                must_cover_status[name] = f"failed: {e}"
            continue
        successful_sources += 1
        if name in must_cover:
            minimum = int(firm.get("health_min_jobs", 1))
            must_cover_status[name] = f"healthy ({len(jobs)} raw jobs)"
            if len(jobs) < minimum:
                message = f"{name} returned {len(jobs)} jobs; expected at least {minimum}"
                print(f"  x source health check failed: {message}")
                critical_failures.append(message)
                must_cover_status[name] = f"unhealthy ({len(jobs)} raw jobs)"
                continue
        source_state_key = SOURCE_PREFIX + name.lower().strip()
        source_was_warm = source_state_key in seen

        for j in jobs:
            j.setdefault("company", name)
        if fall_enabled:
            legacy_jobs = []
            for job in jobs:
                official = firm["ats"] in fall_2027.OFFICIAL_FEEDS
                evidence = job if official else dict(job, content="")
                term = fall_2027.fall_term(evidence) if fall_2027.is_internship(job) else None
                key = canonical_job_key(name, job)
                legacy_term = term and fall_2027.has_legacy_term(term, filters.get("years", []))
                if official:
                    if (firm["ats"] == "workday" and not job.get("content")
                            and (term or fall_2027.needs_workday_detail(job))):
                        fall_detail_jobs.append((term is None, firm, job))
                    if (legacy_term or
                            (not term and fall_2027.OTHER_TERM.search(job["title"]))):
                        official_legacy_keys.add(key)
                    if term:
                        collect_fall_match(fall_matches, key, job, term, fall_settings)
                if term and not legacy_term:
                    fall_only_keys.add(key)
                    continue
                legacy_jobs.append(job)
        else:
            legacy_jobs = jobs
        relevant = [j for j in legacy_jobs if j.get("bypass_filters") or is_relevant(j, filters)]
        # US-only scope: drop clearly non-US roles from everything
        # downstream (email, TOP_PICKS, OPEN_ROLES). Keep bypass alerts as-is.
        us_relevant = [j for j in relevant
                       if j.get("bypass_filters") or _is_us_job(j)]
        n_drop = len(relevant) - len(us_relevant)
        relevant = us_relevant
        for j in relevant:
            j["clearance"] = is_clearance(j, filters)
            score_job(j, ranking, candidate)
        n_clear = sum(1 for j in relevant if j["clearance"])
        print(f"  ok {name}: {len(jobs)} jobs, {len(relevant)} relevant"
              + (f" ({n_clear} clearance/US-citizen)" if n_clear else "")
              + (f" [-{n_drop} non-US]" if n_drop else ""))
        for j in relevant:
            url = (j.get("url") or "").strip().lower()
            gkey = canonical_job_key(name, j)
            # Pagewatch is a CHANGE detector: fold the content digest into the
            # key so an edited page counts as new. Keyed by URL alone it would
            # alert exactly once ever and then go silent forever.
            if j.get("pagewatch"):
                gkey = _pw_key(url, j["id"])
            # secondary dedup: same company+title+location from a different URL
            sig = job_signature(j)
            observed_keys[gkey] = {"title": j["title"], "url": j.get("url", ""), "signature": sig}
            if gkey in current or (not j.get("bypass_filters") and sig in sigs_this_run):
                continue
            sigs_this_run.add(sig)
            current[gkey] = {"src": name, "job": j}
            # Pagewatch detects a changed landing page, not an actual job. Keep
            # its state/report signal but never present it as a newly opened role.
            if gkey not in seen and sig not in seen_signatures and source_was_warm and not j.get("pagewatch"):
                grouped_new.setdefault(name, []).append(j)
        warmed_sources.add(source_state_key)
        time.sleep(0.3)  # be polite between firms

    for name, job in hydrate_fall_workday(fall_detail_jobs):
        term = fall_2027.fall_term(job)
        key = canonical_job_key(name, job)
        if term:
            fall_matches.pop(key, None)
            collect_fall_match(fall_matches, key, job, term, fall_settings)
            if fall_2027.has_legacy_term(term, filters.get("years", [])):
                official_legacy_keys.add(key)
            else:
                fall_only_keys.add(key)
        else:
            fall_matches.pop(key, None)
    fall_only_keys.difference_update(official_legacy_keys)
    if fall_only_keys:
        for key in fall_only_keys:
            current.pop(key, None)
            observed_keys.pop(key, None)
        grouped_new = {
            name: [job for job in jobs if canonical_job_key(name, job) not in fall_only_keys]
            for name, jobs in grouped_new.items()
        }

    # Remember everything currently relevant (merge so closed roles stay "seen")
    new_seen = dict(seen)
    new_seen.update(observed_keys)
    for source_state_key in warmed_sources:
        new_seen[source_state_key] = {"warmed": True}
    for gkey, rec in current.items():
        new_seen[gkey] = {"title": rec["job"]["title"], "url": rec["job"].get("url", ""),
                          "signature": job_signature(rec["job"])}

    messages = []
    if first_run:
        grouped = {}
        for gkey, rec in current.items():
            grouped.setdefault(rec["src"], []).append(rec["job"])
        if grouped and config.get("notifications", {}).get("notify_on_first_run", False):
            messages.append((
                f"[Internship Watcher] Baseline: {len(current)} open role(s)",
                build_email_html(grouped, baseline=True, filters=filters,
                                 max_roles=config.get("notifications", {}).get("max_roles_per_email")),
            ))
        elif grouped:
            print(f"Baseline run: recorded {len(current)} current role(s) without email.")
        else:
            print("Baseline run: no relevant roles open right now.")
    else:
        total_new = sum(len(v) for v in grouped_new.values())
        if total_new:
            notifications = config.get("notifications", {})
            batches = build_new_match_email_batches(
                grouped_new,
                lower_tier_limit=notifications.get("max_lower_tier_roles_per_sweep", 25),
                batch_size=notifications.get("max_roles_per_email", 50),
            )
            for index, batch in enumerate(batches, 1):
                batch_count = sum(len(v) for v in batch.values())
                suffix = f" ({index}/{len(batches)})" if len(batches) > 1 else ""
                messages.append((
                    f"[Internship Watcher] {batch_count} newly discovered role(s){suffix}",
                    build_email_html(batch, filters=filters),
                ))
        else:
            print("No new roles this run.")

    if fall_enabled:
        fall_history = new_seen.get(fall_2027.STATE_KEY, {})
        if not isinstance(fall_history, dict):
            raise ValueError("Invalid Fall 2027 notification history")
        new_matches = sorted(
            ((key, match) for key, match in fall_matches.items() if key not in fall_history),
            key=lambda entry: (entry[1]["rank"], entry[0]), reverse=True)
        selected = new_matches[:max(0, fall_settings["max_roles_per_digest"])]
        if selected:
            messages.append((fall_2027.SUBJECT, fall_2027.digest([match for _, match in selected])))
            new_seen[fall_2027.STATE_KEY] = {
                **fall_history, **{key: match["job"]["title"] for key, match in selected},
            }

    stage_state(new_seen, messages)
    # Only rewrite authoritative snapshots after a complete, healthy sweep.
    # A failed verified ATS could otherwise make open roles appear closed.
    critical_failures.extend(
        f"{name} not attempted" for name, status in must_cover_status.items()
        if status == "not attempted")
    if critical_failures:
        sweep_complete = False
        print("  ! degraded sweep; verified source failure(s): "
              + ", ".join(critical_failures))
    if sweep_complete:
        write_open_roles(current)
        write_top_picks(current)
    else:
        print(f"{OPEN_ROLES_FILE} and {TOP_PICKS_FILE} not rewritten (partial/degraded sweep).")

    # NOTE: the weekly digest is NOT triggered from here. It runs as its own
    # scheduled job via DIGEST_MODE=1 (see send_weekly_digest). Firing it from
    # inside the sweep too would double-email on any Sunday 13:00 UTC run.

    if DROP_COUNTS:
        top = sorted(DROP_COUNTS.items(), key=lambda kv: -kv[1])
        print("Filter drops this run: "
              + ", ".join(f"{k}={v}" for k, v in top[:12]))
        for k, _ in top[:5]:
            print(f"    e.g. {k}: " + " | ".join(DROP_SAMPLES[k]))

    summary = (
        f"## Internship watcher\n\n"
        f"- Sources attempted: {attempted_sources}\n"
        f"- Sources successful: {successful_sources}\n"
        f"- Sources failed: {len(failed_sources)}\n"
        f"- Verified ATS failures: {len(critical_failures)}\n"
        f"- Matching open postings observed: {len(current)}\n"
        f"- Sweep status: {'complete' if sweep_complete else 'degraded'}\n"
    )
    if must_cover_status:
        summary += "\n### Must-cover source health\n\n" + "".join(
            f"- {name}: {status}\n" for name, status in sorted(must_cover_status.items())
        )
    if failed_sources:
        summary += "\n### Failed sources\n\n" + "".join(f"- {name}\n" for name in failed_sources)
    print(summary)
    if not sweep_complete and os.environ.get("GITHUB_ACTIONS") == "true":
        # Keep a nonfatal warning: healthy-source notifications and state still succeeded.
        print("::warning title=Partial internship coverage::One or more priority sources "
              "were unhealthy or the sweep exceeded its budget. See the run summary.")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(summary)
    print(f"State saved: {len(new_seen)} known role(s).")


def main(mode="all", *, retry_uncertain=False):
    if mode != "deliver":
        stage_watcher()
    if mode != "stage":
        deliver_pending_mail(retry_uncertain=retry_uncertain)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--mode", choices=("all", "stage", "deliver"), default="all")
    cli.add_argument("--retry-uncertain", action="store_true",
                     help="retry retained ambiguous batches after checking the recipient inbox")
    options = cli.parse_args()
    try:
        main(options.mode, retry_uncertain=options.retry_uncertain)
    except MailDeliveryError as e:
        print(f"{e}; batches without an acknowledgment remain staged.", file=sys.stderr)
        sys.exit(1)
