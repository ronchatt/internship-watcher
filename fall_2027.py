"""Fall 2027 term verification, selection and manual-application digest."""

import re
from datetime import date
from html import escape, unescape
from urllib.parse import urlsplit

STATE_KEY = "__watcher_fall_2027_v1__"
SUBJECT = "[Internship Watcher] Fall 2027 Internships"
OFFICIAL_FEEDS = {
    "greenhouse", "lever", "ashby", "workday", "workable", "smartrecruiters",
    "amazon", "roblox", "capitalone", "autodiscover", "usajobs",
}
ROLE = r"\b(?:intern(?:ship)?s?|co[ -]?ops?|off[ -]cycle)\b"
FALL = r"(?:fall|autumn)"
TERM = re.compile(rf"\b(?:{FALL}[ -]+2027|2027[ -]+{FALL})\b", re.I)
OTHER_TERM = re.compile(r"\b(?:spring|summer|winter)(?:[ -]+(20\d{2}))?\b", re.I)
MULTI = re.compile(
    rf"\b(?:(?:spring|summer|winter)\s*(?:/|,|and|or|&)\s*{FALL}|"
    rf"{FALL}\s*(?:/|,|and|or|&)\s*(?:spring|summer|winter))[ -]+2027\b", re.I)
RECRUITING = re.compile(r"\b(?:recruit(?:ing|ment)|applications?|interviews?|career fair|deadlines?)\b", re.I)
TERM_CONTEXT = re.compile(
    rf"{ROLE}|\b(?:term|semester|starts?|start date|runs?|duration|work period|"
    r"available|offered|cohort|placement)\b", re.I)
MONTH = r"(?:aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|jan(?:uary)?)"
DATE = rf"(?:20\d{{2}}-\d{{2}}-\d{{2}}|{MONTH}(?:\.?\s+\d{{1,2}},?)?\.?\s*20\d{{2}})"
DATE_RANGE = re.compile(
    rf"\b({DATE}|{MONTH}(?:\s+\d{{1,2}})?)\s*(?:[-–—]|to|through)\s*({DATE})\b", re.I)
WORK_DATES = re.compile(
    r"\b(?:start(?:s|ing)?(?: date)?|runs? from|internship dates?|"
    r"internship period|work (?:from|period)|term dates?|co[ -]?op dates?)\s*[:\-]?\s*", re.I)
DURATION = re.compile(r"\b\d{1,2}(?:\s*(?:[-–]|to)\s*\d{1,2})?\s*[- ]?\s*(?:weeks?|months?)\b", re.I)
EXCLUDED = re.compile(
    r"\b(?:help[ -]?desk|desktop support|it support|information technology intern|"
    r"human resources|hr intern|it intern|sales|marketing|technical recruiter|"
    r"quantitative (?:research|trader)|unpaid)\b", re.I)

# Domain, technical depth indicators, and fallback fit explanation.
LANES = (
    ("software", r"software|backend|back.end|platform|infrastructure|distributed systems|developer tools|devops|site reliability",
     r"distributed systems|kubernetes|observability|backend|data pipelines|developer tools|infrastructure|ci/cd"),
    ("applied_ai", r"machine learning|artificial intelligence|applied ai|\bai\b|\bml\b|\bllm\b|computer vision",
     r"model serving|inference|agents?|\bllm\b|computer vision|mlops|model evaluation|machine learning"),
    ("embedded", r"embedded|firmware|flight software|\brtos\b|avionics",
     r"firmware|\brtos\b|device drivers|embedded linux|hardware.in.the.loop|microcontrollers"),
    ("digital_design", r"\bfpga\b|\basic\b|\brtl\b|digital design|computer architecture|silicon|design verification",
     r"\bfpga\b|\bverilog\b|\bsystemverilog\b|\bvhdl\b|\brtl\b|computer architecture|digital design"),
    ("autonomy", r"robotics|autonom|controls?|guidance|\bgnc\b|\badcs\b",
     r"sensor fusion|kalman|perception|motion planning|controls?|robotics|hardware.in.the.loop"),
    ("signals", r"signal processing|\bsdr\b|\brf\b|radio frequency|wireless|communications engineer",
     r"signal processing|\bsdr\b|\brf\b|modulation|wireless|waveform|communications engineer"),
    ("systems", r"systems engineer|systems integration|hardware/software|test engineering",
     r"systems integration|hardware.in.the.loop|simulation|test automation"),
)
PAY = re.compile(
    r"(?:USD\s*)?\$\s*\d[\d,.]*(?:\s*(?:[-–—]|to)\s*\$?\s*\d[\d,.]*)?"
    r"\s*(?:/\s*|per\s+)(?:hours?|hrs?|years?|yr|months?|mo)\b", re.I)


def description(job):
    raw = unescape(job.get("content") or "")
    raw = re.sub(r"</(?:p|div|li|h[1-6])\s*>|<br\s*/?>", "\n", raw, flags=re.I)
    return re.sub(r"<[^>]+>", " ", raw).strip()


def month_date(value, year):
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    word, *numbers = re.findall(r"[a-z]+|\d+", value.lower())
    months = {"aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12, "jan": 1}
    month = months[word[:3]]
    if numbers and len(numbers[-1]) == 4:
        year = int(numbers.pop())
    try:
        return date(year, month, int(numbers[0]) if numbers else 1)
    except ValueError:
        return None


def dated_term(text, *, title=False):
    for match in DATE_RANGE.finditer(text):
        start = month_date(match[1], 2027)
        end = month_date(match[2], 2027)
        if (start and end and date(2027, 8, 1) <= start <= date(2027, 11, 30)
                and date(2027, 10, 1) <= end <= date(2028, 1, 31)
                and 42 <= (end - start).days <= 183
                and (title or WORK_DATES.search(text[:match.start()]))):
            return match[0]
    for match in WORK_DATES.finditer(text):
        start_match = re.match(DATE, text[match.end():], re.I)
        if start_match:
            start = month_date(start_match[0], 2027)
            duration = DURATION.search(text)
            if start and date(2027, 8, 1) <= start <= date(2027, 10, 31) and duration:
                weeks = int(re.search(r"\d+", duration[0])[0])
                if (6 <= weeks <= 24 if "week" in duration[0].lower() else 2 <= weeks <= 6):
                    return f"Starts {start_match[0]}, {duration[0]}"
    return None


def fall_term(job):
    """Return posting-level term evidence and whether another term is offered."""
    title = job["title"]
    body = description(job)
    clauses = re.split(r"\n|(?<=[.!?;])\s+", body)
    if re.search(r"\b(?:no|not available (?:in|for)|excluding)\s+(?:the\s+)?(?:fall|autumn)\s+2027\b",
                 f"{title}\n{body}", re.I):
        return None
    multi_title = MULTI.search(title)
    separately_dated = re.search(
        rf"\b(?:spring|summer|winter)\s+20\d{{2}}\s*(?:/|,|and|or|&)\s*{FALL}\s+2027\b"
        rf"|\b{FALL}\s+2027\s*(?:/|,|and|or|&)\s*(?:spring|summer|winter)\s+20\d{{2}}\b",
        title, re.I)
    if (multi_title or separately_dated) and not RECRUITING.search(title):
        return (multi_title or separately_dated)[0], True
    if not OTHER_TERM.search(title) and not RECRUITING.search(title):
        explicit = TERM.search(title)
        dates = dated_term(title, title=True)
        if explicit or dates:
            return (explicit[0] if explicit else dates), False
    title_other = bool(OTHER_TERM.search(title))
    for clause in clauses:
        if RECRUITING.search(clause):
            continue
        explicit = TERM.search(clause)
        multi = MULTI.search(clause)
        if not explicit and not multi:
            dates = dated_term(clause)
            if dates and not title_other and not OTHER_TERM.search(clause):
                return dates, False
            continue
        if not TERM_CONTEXT.search(clause) or re.search(
                r"\b(?:prior|previous|separate|follow.on|return offer|after the)\b", clause, re.I):
            continue
        if multi:
            return multi[0], True
        if OTHER_TERM.search(clause):
            if re.search(r"\b(?:terms? offered|available (?:in|for)|choose|either)\b", clause, re.I):
                return clause.strip(), True
            continue
        if not title_other:
            return explicit[0], False
        if re.search(r"\b(?:also available|also offered|also hiring)\b", clause, re.I):
            return f"{title} · {explicit[0]}", True
    return None


def has_legacy_term(term, years):
    """A mixed listing also needs a term in the existing legacy cycle."""
    if not term[1]:
        return False
    years = {str(year) for year in years}
    mentioned = list(OTHER_TERM.finditer(term[0]))
    return not years or not mentioned or any((other[1] or "2027") in years for other in mentioned)


def direct_link(job):
    for url in (job.get("apply_url"), job.get("url")):
        if not url:
            continue
        link = urlsplit(url)
        if (link.scheme == "https" and link.hostname and
                link.path.strip("/").rsplit("/", 1)[-1].lower() not in
                {"", "jobs", "careers", "search.json", "search-jobs"}):
            return url
    return None


def select(job, term, settings, eligibility, pay_range):
    title = job["title"]
    body = description(job)
    if not is_internship(job) or EXCLUDED.search(title):
        return None
    if re.search(r"\b(?:portfolio (?:is )?required|required portfolio|must (?:submit|provide|include) (?:a |your )?portfolio|"
                 r"unpaid internship|ph\.?d\.? intern|doctoral intern)\b", f"{title}\n{body}", re.I):
        return None
    if any("may be incompatible" not in reason for reason in eligibility["concerns"]):
        return None

    title_lanes = [lane for lane in LANES if re.search(lane[1], title, re.I)]
    # Grow a general engineering intern into a technical match only with role detail.
    lanes = title_lanes
    if not lanes and re.search(r"\b(?:engineering|technical|research)\b", title, re.I):
        lanes = [lane for lane in LANES if re.search(lane[1], body, re.I)
                 and re.search(lane[2], body, re.I)]
    if not lanes:
        return None
    lane = max(lanes, key=lambda entry: len(set(re.findall(entry[2], f"{title} {body}".lower()))))
    signals = list(dict.fromkeys(match[0].lower() for match in re.finditer(lane[2], f"{title}\n{body}", re.I)))
    employer = re.sub(r"\W+", "", job["company"].casefold())
    brand = employer in {re.sub(r"\W+", "", name.casefold()) for name in settings["preferred_companies"]}
    pay = sum(pay_range) / 2 if pay_range else 0
    pay_tier = 2 if pay >= 50 else int(pay >= 40)
    high_value_work = bool(signals) if title_lanes else len(signals) >= 2
    if not (pay_tier or brand or high_value_work):
        return None
    preferred = any(hub.casefold() in (job.get("location") or "").casefold()
                    for hub in settings["preferred_locations"])
    fit = settings.get("fit_notes", {}).get(lane[0], lane[0].replace("_", " ").capitalize())
    if signals:
        fit += f" · Posting emphasizes {', '.join(signals[:3])}"
    return {
        "job": job, "term": term[0], "fit": fit, "eligibility": eligibility,
        "rank": (pay_tier, bool(signals), brand, min(len(signals), 4), preferred, pay),
    }


def digest(matches):
    roles = []
    for match in matches:
        job = match["job"]
        body = description(job)
        duration = DURATION.search(job["title"] + " " + body)
        dates = next((dates for clause in re.split(r"\n|(?<=[.!?;])\s+", body)
                      if not RECRUITING.search(clause) and (dates := dated_term(clause))), None)
        timing = match["term"]
        if dates and dates not in timing:
            timing += f" · {dates}"
        if duration and duration[0] not in timing:
            timing += f" · {duration[0]}"
        pay = PAY.search(body)
        posted_range = re.search(
            r"\$\s*\d[\d,.]*\s*(?:[-–—]|to)\s*\$?\s*\d[\d,.]*",
            body, re.I)
        disclosed = job.get("compensation") or (pay[0] if pay else
                                                posted_range[0] if posted_range else "")
        eligibility = match["eligibility"]
        details = [
            ("Location", job.get("location") or "Confirm with employer"),
            ("Requisition or posting ID", job.get("req_id") or job.get("id") or "Not published"),
            ("Fall timing", timing),
            ("Compensation", disclosed or "Not published in source"),
            ("Eligibility", "; ".join(eligibility["notes"] + eligibility["concerns"])
             or "Confirm degree, enrollment and graduation requirements"),
            ("Fit", match["fit"]),
        ]
        roles.append(
            f'<li><b>{escape(job["company"])} · {escape(job["title"])}</b>'
            + "".join(f"<br><b>{label}</b> {escape(str(value))}" for label, value in details)
            + f'<br><a href="{escape(direct_link(job), quote=True)}">Official application</a></li>')
    return ("<h2>Fall 2027 internships and co-ops</h2>"
            "<p>Manual applications only. Use the December 2026 resume. "
            "Fall availability is unconfirmed. Check start and end dates with the employer.</p>"
            "<ol>" + "".join(roles) + "</ol>")

def is_internship(job):
    return bool(re.search(ROLE, job["title"], re.I) or job.get("is_internship"))


def needs_workday_detail(job):
    return (is_internship(job) and not OTHER_TERM.search(job["title"])
            and bool(re.search(r"fall|autumn|co[ -]?op|off[ -]cycle", job["title"], re.I)))


def assess_candidate(job, profile, assess_eligibility):
    result = assess_eligibility(job, profile)
    body = job["content"]
    if profile.get("degree_level") == "bachelor" and re.search(
            r"\b(?:graduate students only|graduate internship|enrolled in (?:an? )?"
            r"(?:master['’]?s|doctoral|ph\.?d\.?) program)\b", job["title"] + " " + body, re.I):
        result["concerns"].append("Graduate enrollment appears required")
    if profile.get("major") and re.search(
            r"\b(?:major|degree|enrolled)\b[^.;\n]{0,70}\b"
            + re.escape(profile["major"]) + r"\b", body, re.I):
        result["notes"].append(f"Listed degree includes {profile['major']}")
    graduation = re.search(
        r"graduat(?:e|ion|ing|ion date)(?:\s+date)?\s+(?:between|from)\s+"
        r"([a-z]+)\s+(20\d{2})\s+(?:and|to|through)\s+([a-z]+)\s+(20\d{2})",
        body, re.I)
    candidate_date = profile.get("graduation_month")
    if graduation and candidate_date:
        months = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
        start, start_year, end, end_year = graduation.groups()
        start, end = start[:3].lower(), end[:3].lower()
        if start in months and end in months:
            lower = f"{start_year}-{months.index(start) + 1:02d}"
            upper = f"{end_year}-{months.index(end) + 1:02d}"
            if not lower <= candidate_date <= upper:
                result["concerns"].append("Published graduation window excludes expected graduation")
    if candidate_date and not graduation and "graduation-year wording may be incompatible" in result["concerns"]:
        exact = re.search(
            r"\b(?:must (?:be )?(?:graduat\w+)|graduation (?:date required|required)|class of)"
            r"[^.;\n]{0,24}\b(20\d{2})\b", body, re.I)
        if exact and exact[1] != candidate_date[:4]:
            result["concerns"].append("Required graduation year excludes expected graduation")
    return result
