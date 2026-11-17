#!/usr/bin/env python3
"""triage - turn the pile of jobwatch leads into a short apply queue, with tips and a tracker.

Reads every jobs_*.md that jobwatch saved, drops duplicates and configured unavailable platforms,
ranks what is left, and keeps a queue of at most N open leads (default 5). Queue items stay until you
mark them, so nothing is repeated or lost. Everything it writes goes in <input_dir>/triage/.

    python triage.py                          # refill the queue, write triage/apply-today.md
    python triage.py --include platform-name  # show a platform hidden by configuration
    python triage.py --include-unavailable    # show all hidden platforms
    python triage.py --top 8 --per-platform 1 --min-pay 25
    python triage.py mark 12 13 applied       # you applied to #12 and #13 (follow-up in 7 days)
    python triage.py mark 14 skip --note "needs a PhD"
    python triage.py tips 12 [--refresh]      # show what lead #12 asks for (re-reads the role page)
    python triage.py status                   # pipeline counts + follow-ups that are due

Statuses: to-apply, applied, assessment, interview, active, rejected, skip
Tick a lead's box ([x]) in a jobs_*.md file to make triage ignore it. Settings live in triage.yaml.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib import robotparser
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import requests
import yaml
from bs4 import BeautifulSoup

UA = "Mozilla/5.0 (compatible; jobwatch-triage/1.0)"
STATUSES = ("to-apply", "applied", "assessment", "interview", "active", "rejected", "skip")
IN_PIPELINE = {"applied", "assessment", "interview", "active"}
FIELDS = ["id", "status", "added", "platform", "title", "company", "profile", "cv", "pay", "posted",
          "score", "why", "link", "apply_link", "key", "tkey", "applied", "follow_up", "notes"]

DEFAULTS = {
    "input_dir": "~/job-leads",   # where jobwatch saves jobs_*.md
    "triage_dir": "triage",       # sub-directory of input_dir for everything triage writes
    "glob": "jobs*.md",
    "lookback_days": 30,          # only read files saved within this many days
    "top": 5,                     # max open items in the queue
    "per_platform": 2,            # max queued per platform
    "min_hourly_pay": 0,          # drop leads whose stated hourly pay tops out below this (unknown pay is kept)
    "in_pipeline_penalty": 4,     # score penalty for platforms where you already have an application going
    "follow_up_days": 7,
    "keep_history": True,         # also save a timestamped copy of apply-today.md whenever new leads are queued
    "exclude_platforms": [],      # hidden always
    # Hidden unless you pass --include NAME (or list NAME under include_platforms).
    # Names are matched ignoring case/punctuation, as a prefix: "handshake" also hides "Handshake AI".
    "unavailable_platforms": [],
    "include_platforms": [],
    "priority_platforms": {},     # optional score bonus per platform
    # Score bonus by the jobwatch profile a lead matched (a lead's other matching profiles count too).
    "profile_weights": {},
    "tips": True,                 # read each queued role's page for requirements and hiring steps
    "tips_hosts": ["aitrainer.work"],
    "tips_cache_days": 7,
    "me": {                       # optional details used to flag mismatches in tips
        "education": "",
        "years_experience": None,
        "languages": [],
        "skills": [],
    },
    "bring_by_profile": {},       # optional items to bring, keyed by jobwatch profile name
    "portfolio": [],              # links to mention everywhere, e.g. ["github.com/you", "medium.com/@you"]
}
ME_DEFAULT = DEFAULTS["me"]


# --------------------------------------------------------------------------- model
@dataclass
class Lead:
    title: str
    company: str = ""
    location: str = ""
    link: str = ""
    apply_link: str = ""
    pay: str = ""
    profile: str = ""
    also: list[str] = field(default_factory=list)
    cv: str = ""
    platform: str = ""
    matched: list[str] = field(default_factory=list)
    posted: date | None = None
    saved: date | None = None
    ticked: bool = False
    score: float = 0.0
    why: str = ""

    @property
    def key(self) -> str:
        return _h(norm_link(self.link))

    @property
    def tkey(self) -> str:
        return _h("t:" + norm_text(self.platform) + norm_text(self.title))


def _h(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:12]


def norm_text(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def plat_in(platform: str, names) -> bool:
    p = norm_text(platform)
    return any(n and p.startswith(norm_text(n)) for n in names)


def norm_link(u: str) -> str:
    p = urlparse(u)
    q = [(k, v) for k, v in parse_qsl(p.query)
         if not k.lower().startswith("utm_") and k.lower() not in {"ref", "source", "fbclid", "gclid"}]
    return urlunparse((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), "", urlencode(q), ""))


# --------------------------------------------------------------------------- parsing jobwatch output
LEAD_RE = re.compile(r"^- \[([ xX])\] \*\*((?:\\.|[^\\*])*)\*\*(.*)$")
FILE_TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}-\d{2})")


def unesc(s: str) -> str:
    return re.sub(r"\\(.)", r"\1", s)


def split_company_loc(rest: str) -> tuple[str, str]:
    """' - Company (Remote (worldwide))' -> ('Company', 'Remote (worldwide)')."""
    rest, loc = rest.strip(), ""
    if rest.endswith(")"):
        depth = 0
        for i in range(len(rest) - 1, -1, -1):
            if rest[i] == ")":
                depth += 1
            elif rest[i] == "(":
                depth -= 1
                if depth == 0:
                    loc, rest = rest[i + 1:-1], rest[:i].rstrip()
                    break
    company = rest[2:] if rest.startswith("- ") else rest
    return unesc(company.strip()), unesc(loc.strip())


def to_date(s: str) -> date | None:
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def file_date(path: Path) -> date:
    m = FILE_TS_RE.search(path.name)
    return to_date(m.group(1)) if m and to_date(m.group(1)) else date.fromtimestamp(path.stat().st_mtime)


def parse_file(path: Path) -> list[Lead]:
    saved, leads, cur = file_date(path), [], None
    for line in path.read_text(encoding="utf-8").splitlines():
        m = LEAD_RE.match(line)
        if m:
            if cur:
                leads.append(cur)
            company, loc = split_company_loc(m.group(3))
            cur = Lead(unesc(m.group(2)), company, loc, ticked=m.group(1) in "xX", saved=saved)
            continue
        if cur is None:
            continue
        s = line.strip()
        if s.startswith("- Link:"):
            mm = re.search(r"<([^>]*)>", s)
            cur.link = mm.group(1) if mm else ""
        elif s.startswith("- Apply link in post:"):
            mm = re.search(r"<([^>]*)>", s)
            cur.apply_link = mm.group(1) if mm else ""
        elif s.startswith("- Pay:"):
            cur.pay = unesc(s[len("- Pay:"):].strip())
        elif s.startswith("- Fits:"):
            mm = re.match(r"- Fits: (.*?)(?: -> send `([^`]*)`)?(?: \(also: (.*)\))?$", s)
            if mm:
                cur.profile, cur.cv = unesc(mm.group(1)), mm.group(2) or ""
                cur.also = [unesc(a.strip()) for a in (mm.group(3) or "").split(", ") if a.strip()]
        elif s.startswith("- Source:"):
            mm = re.match(r"- Source: (.*?) \| Posted: (\S+) \| Matched: (.*)$", s)
            if mm:
                cur.platform = re.sub(r"\s*\(via [^)]*\)\s*$", "", unesc(mm.group(1)))
                cur.posted = to_date(mm.group(2))
                cur.matched = re.findall(r"`([^`]*)`", mm.group(3))
    if cur:
        leads.append(cur)
    return [l for l in leads if l.link]


def read_leads(cfg: dict) -> list[Lead]:
    d = Path(cfg["input_dir"])
    cutoff = date.today() - timedelta(days=int(cfg["lookback_days"]))
    files = [f for f in d.glob(cfg["glob"]) if f.is_file() and file_date(f) >= cutoff]
    files.sort(key=lambda f: f.name, reverse=True)  # newest first, so the freshest copy of a lead wins
    return [l for f in files for l in parse_file(f)]


# --------------------------------------------------------------------------- scoring
def hourly(pay: str) -> tuple[float, float] | None:
    if not pay or not re.search(r"/\s*h(ou)?r|per hour|hourly", pay, re.I):
        return None
    nums = [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*\.?\d*", pay) if n.strip(",.")]
    if not nums:
        return None
    return nums[0], (nums[1] if len(nums) > 1 else nums[0])


def profile_weight(lead: Lead, cfg: dict) -> int:
    w = {norm_text(k): v for k, v in cfg["profile_weights"].items()}
    return max([w.get(norm_text(p), 0) for p in [lead.profile, *lead.also] if p] or [0])


def score(lead: Lead, cfg: dict, in_pipeline: set[str], today: date) -> None:
    kw = min(len(lead.matched), 4) * 2
    days = (today - lead.posted).days if lead.posted else None
    fresh = max(0, 10 - days) if days is not None else 3
    hr = hourly(lead.pay)
    pay_pts = max(0.0, min(10.0, ((hr[0] + hr[1]) / 2 - 20) / 10)) if hr else 2
    prio = next((v for k, v in cfg["priority_platforms"].items() if plat_in(lead.platform, [k])), 0)
    pen = cfg["in_pipeline_penalty"] if norm_text(lead.platform) in in_pipeline else 0
    pw = profile_weight(lead, cfg)
    lead.score = round(kw + fresh + pay_pts + prio + pw - pen, 1)
    bits = [f"{len(lead.matched)} keyword{'s' if len(lead.matched) != 1 else ''}",
            f"{days}d old" if days is not None else "age unknown", lead.pay or "pay unknown"]
    if prio:
        bits.append("priority platform")
    if pw:
        bits.append(f"favoured profile (+{pw})")
    if pen:
        bits.append("already applied on this platform")
    lead.why = ", ".join(bits)


# --------------------------------------------------------------------------- tracker
def load_tracker(p: Path) -> list[dict]:
    if not p.exists():
        return []
    with p.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def save_tracker(p: Path, rows: list[dict]) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") or "" for k in FIELDS})
    tmp.replace(p)


def next_id(rows: list[dict]) -> int:
    return max([int(r["id"]) for r in rows if str(r.get("id", "")).isdigit()] + [0]) + 1


# --------------------------------------------------------------------------- tips: read the role page
_robots: dict[str, robotparser.RobotFileParser] = {}
_last_fetch = [0.0]


def robots_ok(url: str) -> bool:
    p = urlparse(url)
    base = f"{p.scheme}://{p.netloc}"
    rp = _robots.get(base)
    if rp is None:
        rp = robotparser.RobotFileParser()
        try:
            r = requests.get(base + "/robots.txt", headers={"User-Agent": UA}, timeout=10)
            rp.parse(r.text.splitlines() if r.status_code == 200 else [])
        except requests.RequestException:
            rp.parse([])
        _robots[base] = rp
    return rp.can_fetch("jobwatch-triage", url)


def fetch_page(url: str) -> str:
    if not robots_ok(url):
        raise PermissionError("robots.txt disallows this page")
    wait = _last_fetch[0] + 3.0 - time.monotonic()  # be gentle: a few seconds between page loads
    if wait > 0:
        time.sleep(wait)
    try:
        r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en"}, timeout=30)
    finally:
        _last_fetch[0] = time.monotonic()
    r.raise_for_status()
    return r.text


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def section_list(soup, title: str) -> list[str]:
    """Items of the first <ul>/<ol> that follows the heading called `title`."""
    head = soup.find(lambda t: t.name and re.fullmatch(r"h[1-6]", t.name)
                     and t.get_text(" ", strip=True).lower() == title.lower())
    if not head:
        return []
    for el in head.find_all_next():
        if el.name and re.fullmatch(r"h[1-6]", el.name):
            return []  # reached the next heading without finding a list
        if el.name in ("ul", "ol"):
            lis = el.find_all("li", recursive=False) or el.find_all("li")
            return [_clean(li.get_text(" ")) for li in lis if _clean(li.get_text(" "))]
    return []


def field_value(soup, label: str) -> str:
    node = soup.find(string=lambda s: s and s.strip().lower() == label.lower())
    nxt = node.find_next(string=lambda s: s and s.strip()) if node else None
    return _clean(str(nxt)) if nxt else ""


def parse_job_page(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    full = soup.get_text("\n")
    a = full.find("About this role")
    a = max(a, 0)
    ends = [i for i in (full.find(m, a) for m in ("Related jobs", "Common questions", "Verified reviews")) if i > 0]
    role_text = _clean(full[a:min(ends) if ends else a + 5000])[:6000]
    apply_url = ""
    for link in soup.find_all("a", href=True):
        if re.search(r"apply", link.get_text(" "), re.I) and link["href"].startswith("http") \
                and "aitrainer.work" not in link["href"]:
            apply_url = link["href"]
            break
    process = [re.sub(r"^(?:step\s*)?\d+[.)]?\s*", "", s, flags=re.I) for s in section_list(soup, "Hiring process")]
    return {"ok": True, "requirements": section_list(soup, "Requirements"), "education": field_value(soup, "Education"),
            "process": process, "apply_url": apply_url, "role_text": role_text}


def get_info(row: dict, cfg: dict, allow_fetch: bool = True, refresh: bool = False) -> dict | None:
    cache = Path(cfg["cache_dir"]) / f"{row['key']}.json"
    if cache.exists() and not refresh:
        try:
            d = json.loads(cache.read_text(encoding="utf-8"))
            age = (datetime.now() - datetime.fromisoformat(d["fetched"])).days
            if age <= int(cfg["tips_cache_days"]) and (d.get("ok") or age < 1):
                return d
        except (ValueError, KeyError, OSError):
            pass
    host = urlparse(row["link"]).netloc.lower()
    if not allow_fetch or not any(host == h or host.endswith("." + h) for h in cfg["tips_hosts"]):
        return None
    try:
        info = parse_job_page(fetch_page(row["link"]))
    except Exception as e:  # tips are a bonus; never break the run
        info = {"ok": False, "error": f"{type(e).__name__}: {e}"[:200]}
    info["fetched"] = datetime.now().isoformat(timespec="seconds")
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(info), encoding="utf-8")
    return info


# --------------------------------------------------------------------------- tips: turn page data into advice
EDU_RANK = {"none": 0, "bachelor-in-progress": 1, "bachelor": 2, "master": 3, "phd": 4}
DEGREES = [(4, "a PhD", r"\b(?:ph\.?d|doctorate|doctoral)\b"),
           (3, "a Master's degree", r"\bmaster'?s\b|\bmsc\b|\bm\.s\.(?!\w)"),
           (2, "a Bachelor's degree", r"\bbachelor'?s\b|\bbsc\b|\bb\.s\.(?!\w)|\bundergraduate degree\b")]
SOFT_RE = re.compile(r"or equivalent|equivalent (?:professional |work )?experience|or relevant experience|"
                     r"currently (?:enrolled|pursuing)|students? (?:are )?(?:welcome|eligible)", re.I)
YEARS_RE = re.compile(r"(\d{1,2})\s*\+?\s*(?:-\s*\d{1,2}\s*)?(?:years?|yrs?)\b[^.\n]{0,40}?experience|"
                      r"experience[^.\n]{0,40}?(\d{1,2})\s*\+?\s*(?:years?|yrs?)\b", re.I)
HOURS_RE = re.compile(r"(\d{1,2})\s*(?:-|\u2013|to)?\s*(\d{1,2})?\s*\+?\s*(?:hours?|hrs?)\s*(?:/|per|a|each)\s*(?:week|wk)", re.I)
LANGS = ["spanish", "french", "german", "portuguese", "arabic", "hindi", "mandarin", "chinese", "japanese",
         "korean", "russian", "italian", "swahili", "turkish", "vietnamese", "indonesian", "dutch", "polish"]
GEAR = [("high-speed internet", r"high[- ]speed|reliable internet|stable internet"),
        ("laptop/desktop", r"\blaptop\b|\bdesktop\b|\bcomputer\b"),
        ("microphone/headset/webcam", r"microphone|headset|headphones|webcam|\bcamera\b"),
        ("quiet room", r"quiet (?:room|space|environment)")]
# (label, regex, case_sensitive)
VOCAB = [(l, p, cs) for l, p, cs in [
    ("python", "python", 0), ("javascript", "javascript", 0), ("typescript", "typescript", 0), ("java", "java", 0),
    ("c++", r"c\+\+", 0), ("c#", "c#", 0), ("golang", "golang", 0), ("rust", "rust", 0), ("ruby", "ruby", 0),
    ("php", "php", 0), ("swift", "swift", 0), ("kotlin", "kotlin", 0), ("sql", "sql", 0), ("react", "react", 0),
    ("next.js", r"next\.js", 0), ("node.js", r"node\.js", 0), ("django", "django", 0), ("flask", "flask", 0),
    ("fastapi", "fastapi", 0), ("docker", "docker", 0), ("kubernetes", "kubernetes", 0), ("aws", "aws", 0),
    ("gcp", "gcp", 0), ("azure", "azure", 0), ("linux", "linux", 0), ("git", "git", 0), ("bash", "bash", 0),
    ("terraform", "terraform", 0), ("pytorch", "pytorch", 0), ("tensorflow", "tensorflow", 0),
    ("matlab", "matlab", 0), ("verilog", "verilog", 0), ("vhdl", "vhdl", 0), ("fpga", "fpga", 0),
    ("rtos", "rtos", 0), ("stm32", "stm32", 0), ("esp32", "esp32", 0), ("ARM", "ARM", 1),
    ("altium", "altium", 0), ("kicad", "kicad", 0), ("labview", "labview", 0), ("simulink", "simulink", 0),
    ("semgrep", "semgrep", 0), ("codeql", "codeql", 0), ("burp suite", r"burp(?: suite)?", 0),
    ("penetration testing", r"penetration testing|pentesting", 0), ("reverse engineering", "reverse engineering", 0),
    ("embedded c", "embedded c", 0), ("pcb design", r"pcb design|pcb layout", 0), ("SPI", "SPI", 1),
    ("I2C", "I2C", 1), ("UART", "UART", 1), ("JTAG", "JTAG", 1), ("excel", "excel", 0), ("jira", "jira", 0),
    ("figma", "figma", 0), ("latex", "latex", 0)]]


def short(s: str, n: int = 110) -> str:
    return s if len(s) <= n else s[: n - 1].rstrip() + "..."


def detect_skills(text: str) -> list[str]:
    found = []
    for label, pat, cs in VOCAB:
        if re.search(r"(?<![A-Za-z0-9])(?:" + pat + r")(?![A-Za-z0-9])", text, 0 if cs else re.I):
            found.append(label)
    return found


def build_tips(info: dict | None, row: dict, cfg: dict) -> list[tuple[str, str]]:
    me = {**ME_DEFAULT, **(cfg.get("me") or {})}
    tips: list[tuple[str, str]] = []
    if not info or not info.get("ok"):
        why = "role page not read" if not info else "role page couldn't be read"
        tips.append(("Needs", f"{why} - open the link and check its Requirements, Education and Hiring process"))
    else:
        reqs = info.get("requirements") or []
        edu = info.get("education") or ""
        scope = " ".join(reqs + [edu]) if reqs else info.get("role_text", "")
        if reqs:
            tips.append(("Needs", "; ".join(short(r, 90) for r in reqs[:6])))
        elif info.get("role_text"):
            tips.append(("Needs", "no requirements list on the page - read the description"))
        if edu and edu.lower() not in ("not stated", "none"):
            tips.append(("Education", edu))
        # --- heads-up flags
        flags = []
        need = next(((r, lab) for r, lab, pat in DEGREES if re.search(pat, scope, re.I)), None)
        education = str(me.get("education") or "").lower()
        mine = EDU_RANK.get(education)
        if need and mine is not None and need[0] > mine:
            soft = bool(SOFT_RE.search(scope))
            if need[0] == 2 and education == "bachelor-in-progress":
                flags.append(f"asks for {need[1]} and you're still studying - "
                             + ("it says equivalent experience/students are OK, so lead with practical work"
                                if soft else "borderline; apply only if students are accepted"))
            else:
                flags.append(f"asks for {need[1]}; you list {me['education']} - unlikely unless equivalent "
                             "experience is accepted" + (" (it mentions that)" if soft else ""))
        yrs = [int(g) for m in YEARS_RE.finditer(scope) for g in m.groups() if g]
        experience = me.get("years_experience")
        if yrs and experience is not None and max(yrs) > int(experience):
            flags.append(f"asks for {max(yrs)}+ years of experience; you list ~{me['years_experience']} - "
                         "point to projects and field work")
        mine_langs = {str(l).lower() for l in me["languages"]}
        langs = [l for l in LANGS if re.search(rf"\b{l}\b", scope, re.I) and l not in mine_langs] if mine_langs else []
        if langs:
            flags.append(f"mentions {', '.join(l.title() for l in langs)} - not in your languages")
        tips += [("Heads-up", f) for f in flags]
        # --- time, gear, skills
        hm = HOURS_RE.search(info.get("role_text", "") + " " + scope)
        if hm:
            lo, hi = hm.group(1), hm.group(2)
            tips.append(("Time", f"{lo}-{hi} hours/week" if hi else f"about {lo} hours/week"))
        gear = [label for label, pat in GEAR if re.search(pat, scope, re.I)]
        if gear:
            tips.append(("Gear", ", ".join(gear)))
        have_set = {norm_text(s) for s in me["skills"]}
        named = detect_skills(scope + " " + info.get("role_text", "")[:2500])
        if named:
            skills = (f"{s} {'(yours)' if norm_text(s) in have_set else '(not on your list)'}"
                      for s in named[:10]) if have_set else named[:10]
            tips.append(("Skills named", " | ".join(skills)))
        if info.get("process"):
            tips.append(("How it works", " \u2192 ".join(short(s, 70) for s in info["process"][:6])))
        if info.get("apply_url"):
            tips.append(("Apply at", f"<{info['apply_url']}> (the listing site's referral link)"))
    bring = [f"`{row['cv']}`"] if row.get("cv") else []
    bring += [b for k, b in cfg["bring_by_profile"].items() if norm_text(k) == norm_text(row.get("profile", ""))]
    bring += list(cfg.get("portfolio") or [])
    if bring:
        tips.append(("Bring", "; ".join(bring)))
    return tips


# --------------------------------------------------------------------------- pick
def esc(s: str) -> str:
    return re.sub(r"([\\`*_\[\]<>])", r"\\\1", s)


def cmd_pick(cfg: dict, args) -> None:
    today = date.today()
    tracker_path, out_path = Path(cfg["tracker"]), Path(cfg["output"])
    rows = load_tracker(tracker_path)
    known = {r["key"] for r in rows if r.get("key")} | {r["tkey"] for r in rows if r.get("tkey")}
    in_pipeline = {norm_text(r["platform"]) for r in rows if r.get("status") in IN_PIPELINE}
    queue = [r for r in rows if r.get("status") == "to-apply"]

    include = list(cfg["include_platforms"]) + [x for s in (getattr(args, "include", None) or [])
                                                for x in s.split(",") if x.strip()]
    if getattr(args, "include_unavailable", False):
        hidden_names = []
    else:
        hidden_names = [n for n in cfg["unavailable_platforms"] if not plat_in(n, include)
                        and not any(plat_in(i, [n]) for i in include)]

    skipped, hidden, pool, batch = Counter(), Counter(), [], set()
    for lead in read_leads(cfg):
        if lead.ticked:
            skipped["ticked in your files"] += 1
        elif lead.key in known or lead.tkey in known:
            skipped["already in tracker"] += 1
        elif plat_in(lead.platform, cfg["exclude_platforms"]):
            skipped["on an excluded platform"] += 1
        elif plat_in(lead.platform, hidden_names):
            hidden[lead.platform] += 1
        elif lead.key in batch or lead.tkey in batch:
            skipped["duplicate"] += 1
        else:
            batch |= {lead.key, lead.tkey}
            hr = hourly(lead.pay)
            if cfg["min_hourly_pay"] and hr and hr[1] < cfg["min_hourly_pay"]:
                skipped["below your pay floor"] += 1
                continue
            score(lead, cfg, in_pipeline, today)
            pool.append(lead)
    pool.sort(key=lambda l: -l.score)

    per_plat = Counter(norm_text(r["platform"]) for r in queue)
    slots, picked = max(0, int(cfg["top"]) - len(queue)), []
    for lead in pool:
        if len(picked) >= slots:
            break
        p = norm_text(lead.platform)
        if per_plat[p] >= int(cfg["per_platform"]):
            continue
        per_plat[p] += 1
        picked.append(lead)

    nid = next_id(rows)
    for lead in picked:
        rows.append({"id": nid, "status": "to-apply", "added": today.isoformat(), "platform": lead.platform,
                     "title": lead.title, "company": lead.company, "profile": lead.profile, "cv": lead.cv,
                     "pay": lead.pay, "posted": lead.posted.isoformat() if lead.posted else "",
                     "score": lead.score, "why": lead.why, "link": lead.link, "apply_link": lead.apply_link,
                     "key": lead.key, "tkey": lead.tkey})
        nid += 1
    save_tracker(tracker_path, rows)

    open_items = [r for r in rows if r["status"] == "to-apply"]
    tips = {}
    if cfg["tips"] and not getattr(args, "no_tips", False):
        for r in open_items:
            tips[r["id"]] = build_tips(get_info(r, cfg, refresh=getattr(args, "refresh_tips", False)), r, cfg)
    picked_keys = {p.key for p in picked}
    leftover = [l for l in pool if l.key not in picked_keys]
    text = render(open_items, rows, leftover, skipped, hidden, tips, today, len(queue), len(picked))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text, encoding="utf-8")
    if picked and cfg["keep_history"]:
        hist = Path(cfg["history_dir"])
        hist.mkdir(parents=True, exist_ok=True)
        (hist / datetime.now().strftime("apply_%Y-%m-%d_%H-%M-%S.md")).write_text(text, encoding="utf-8")
    print(f"queue: {len(open_items)} open ({len(queue)} carried over, {len(picked)} new)  "
          f"pool left: {len(leftover)}  hidden by configuration: {sum(hidden.values())}  ->  {out_path}")


def render(open_items, rows, leftover, skipped, hidden, tips, today, carried, new) -> str:
    L = [f"# Apply today - {today.isoformat()}", "",
         f"**{len(open_items)} open** ({carried} carried over, {new} new). "
         f"{len(leftover)} other leads are waiting in the pool; they move up as you clear this list.", ""]
    by_cv: dict[str, list[dict]] = defaultdict(list)
    for r in sorted(open_items, key=lambda r: -float(r.get("score") or 0)):
        by_cv[r.get("cv") or "(no CV matched)"].append(r)
    for i, (cv, items) in enumerate(sorted(by_cv.items(), key=lambda kv: -float(kv[1][0].get("score") or 0)), 1):
        L += [f"## Sitting {i}: `{cv}`", ""]
        for r in items:
            carry = f" (carried over from {r['added']})" if r["added"] != today.isoformat() else ""
            who = f" - {esc(r['company'])}" if r["company"] and r["company"] != r["platform"] else ""
            L += [f"- [ ] **#{r['id']}** {esc(r['title'])}{who} | {esc(r['platform'])}{carry}",
                  f"  - Open: <{r['link']}>"]
            if r.get("apply_link"):
                L.append(f"  - Apply link in post: <{r['apply_link']}>")
            L.append(f"  - Pay: {esc(r['pay']) if r['pay'] else 'unknown'} | Posted: {r['posted'] or 'unknown'} "
                     f"| Score: {r['score']}" + (f" ({esc(r['why'])})" if r.get("why") else ""))
            L += [f"  - {label}: {text if label in ('Apply at', 'Bring') else esc(text)}"
                  for label, text in tips.get(r["id"], [])]
            L.append(f"  - Done? `python triage.py mark {r['id']} applied` (or `skip`)")
        L.append("")

    due = [r for r in rows if r.get("status") in IN_PIPELINE and r.get("follow_up")
           and (to_date(r["follow_up"]) or today) <= today]
    if due:
        L += ["## Follow-ups due", ""]
        L += [f"- **#{r['id']}** {esc(r['title'])} | {esc(r['platform'])} | {r['status']}, "
              f"follow up was due {r['follow_up']}" for r in due]
        L.append("")

    plat = defaultdict(Counter)
    for l in leftover:
        plat[l.platform]["pool"] += 1
    for r in rows:
        plat[r["platform"]][r["status"]] += 1
    if plat:
        L += ["## Platforms", "", "| Platform | In pool | Queued | Pipeline |", "|---|---|---|---|"]
        for name, c in sorted(plat.items(), key=lambda kv: -(kv[1]["pool"] + kv[1]["to-apply"]))[:12]:
            pipe = ", ".join(f"{k} {v}" for k, v in c.items() if k not in ("pool", "to-apply", "skip"))
            L.append(f"| {esc(name)} | {c['pool']} | {c['to-apply']} | {pipe or '-'} |")
        L.append("")
    if skipped or hidden:
        L += ["## Left out this run", ""] + [f"- {n} {why}" for why, n in skipped.most_common()]
        if hidden:
            L.append(f"- {sum(hidden.values())} on configured unavailable platforms: "
                     + ", ".join(f"{esc(k)} {v}" for k, v in hidden.most_common())
                     + " (show with `--include NAME` or `--include-unavailable`)")
        L.append("")
    L += ["_On platforms that onboard you once and then match you to projects, finish one platform's "
          "onboarding before opening another._", ""]
    return "\n".join(L)


# --------------------------------------------------------------------------- mark / tips / status
def cmd_mark(cfg: dict, ids: list[str], note: str, follow_up: int | None) -> None:
    *id_args, status = ids
    if status not in STATUSES:
        sys.exit(f"status must be one of: {', '.join(STATUSES)}")
    try:
        wanted = {str(int(i)) for i in id_args}
    except ValueError:
        sys.exit("usage: triage.py mark ID [ID ...] STATUS")
    if not wanted:
        sys.exit("usage: triage.py mark ID [ID ...] STATUS")
    path = Path(cfg["tracker"])
    rows, today, hit = load_tracker(path), date.today(), set()
    for r in rows:
        if str(r["id"]) not in wanted:
            continue
        hit.add(str(r["id"]))
        r["status"] = status
        if status == "applied":
            r["applied"] = today.isoformat()
        if status in IN_PIPELINE and status != "active":
            days = follow_up if follow_up is not None else int(cfg["follow_up_days"])
            r["follow_up"] = (today + timedelta(days=days)).isoformat()
        else:
            r["follow_up"] = ""
        if note:
            r["notes"] = (r.get("notes", "") + " | " if r.get("notes") else "") + f"{today}: {note}"
    for missing in sorted(wanted - hit, key=int):
        print(f"no lead with id {missing}")
    save_tracker(path, rows)
    print(f"marked {len(hit)} as {status}")


def cmd_tips(cfg: dict, lead_id: str, refresh: bool) -> None:
    row = next((r for r in load_tracker(Path(cfg["tracker"])) if str(r["id"]) == str(lead_id)), None)
    if not row:
        sys.exit(f"no lead with id {lead_id}")
    info = get_info(row, cfg, refresh=refresh)
    print(f"#{row['id']} {row['title']} | {row['platform']}\n  {row['link']}")
    if info and not info.get("ok"):
        print(f"  (page read failed: {info.get('error', 'unknown error')})")
    for label, text in build_tips(info, row, cfg):
        print(f"  {label}: {text}")


def cmd_status(cfg: dict) -> None:
    rows, today = load_tracker(Path(cfg["tracker"])), date.today()
    if not rows:
        print("tracker is empty - run `python triage.py` first")
        return
    c = Counter(r["status"] for r in rows)
    print("pipeline: " + ", ".join(f"{s} {c[s]}" for s in STATUSES if c[s]))
    due = [r for r in rows if r["status"] in IN_PIPELINE and r.get("follow_up")
           and (to_date(r["follow_up"]) or today) <= today]
    if due:
        print("\nfollow-ups due:")
        for r in due:
            print(f"  #{r['id']:>3} {r['title'][:55]} | {r['platform']} | {r['status']} | due {r['follow_up']}")
    else:
        print("\nno follow-ups due")


# --------------------------------------------------------------------------- main
def resolve(p, base: Path) -> Path:
    q = Path(str(p)).expanduser()
    return q if q.is_absolute() else base / q


def load_config(path: str | None, args) -> dict:
    cfg = {k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v)
           for k, v in DEFAULTS.items()}
    p = Path(path) if path else Path(__file__).resolve().parent / "triage.yaml"
    base = p.resolve().parent if p.exists() else Path.cwd()
    if p.exists():
        for k, v in (yaml.safe_load(p.read_text(encoding="utf-8")) or {}).items():
            cfg[k] = {**DEFAULTS["me"], **v} if k == "me" and isinstance(v, dict) else v
    elif path:
        sys.exit(f"config not found: {path}")
    for opt, key in (("top", "top"), ("per_platform", "per_platform"), ("min_pay", "min_hourly_pay"),
                     ("input_dir", "input_dir")):
        if getattr(args, opt, None) is not None:
            cfg[key] = getattr(args, opt)
    inp = resolve(cfg["input_dir"], base)
    tri = resolve(cfg["triage_dir"], inp)   # relative -> inside the input dir
    cfg.update(input_dir=str(inp), triage_dir=str(tri), tracker=str(tri / "tracker.csv"),
               output=str(tri / "apply-today.md"), history_dir=str(tri / "history"), cache_dir=str(tri / "cache"))
    return cfg


def main() -> None:
    common = argparse.ArgumentParser(add_help=False)
    d = argparse.SUPPRESS
    common.add_argument("--input-dir", default=d, help="folder with jobs_*.md files (triage output goes in its triage/ sub-folder)")
    common.add_argument("--top", type=int, default=d, help="max open items in the queue")
    common.add_argument("--per-platform", type=int, default=d, help="max queued items per platform")
    common.add_argument("--min-pay", type=float, default=d, help="drop leads whose stated hourly pay is below this")
    common.add_argument("--include", action="append", default=d, metavar="NAME",
                        help="show a platform hidden by configuration (repeatable, or comma-separated)")
    common.add_argument("--include-unavailable", action="store_true", default=d,
                        help="show every platform that is normally hidden")
    common.add_argument("--no-tips", action="store_true", default=d, help="don't read role pages for tips")
    common.add_argument("--refresh-tips", action="store_true", default=d, help="re-read role pages instead of using the cache")

    ap = argparse.ArgumentParser(description="Triage jobwatch leads into a small daily apply queue.", parents=[common])
    ap.add_argument("-c", "--config", help="path to triage.yaml (default: next to this script)")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("pick", parents=[common], help="refill the queue and write apply-today.md (default)")
    m = sub.add_parser("mark", help="mark lead ids: mark 12 13 applied")
    m.add_argument("ids", nargs="+", help="one or more ids followed by a status")
    m.add_argument("--note", default="")
    m.add_argument("--follow-up", type=int, metavar="DAYS", help="days until follow-up (default from config)")
    t = sub.add_parser("tips", help="show what a queued lead asks for")
    t.add_argument("id")
    t.add_argument("--refresh", action="store_true", help="re-read the role page")
    sub.add_parser("status", help="pipeline counts and follow-ups due")
    args = ap.parse_args()
    cfg = load_config(args.config, args)

    if args.cmd == "mark":
        cmd_mark(cfg, args.ids, args.note, args.follow_up)
    elif args.cmd == "tips":
        cmd_tips(cfg, args.id, args.refresh)
    elif args.cmd == "status":
        cmd_status(cfg)
    else:
        cmd_pick(cfg, args)


if __name__ == "__main__":
    main()
