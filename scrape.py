#!/usr/bin/env python3
"""Event Calendar: weekly check of new events at Fuse and C12 (Brussels) and Garage Klub (Antwerp).

- Reads each club's listing page and collects the links to individual event pages.
- Garage Klub blocks GitHub's servers, so a weekly Claude scheduled task reads garageklub.be and saves
  its events to state/garage.json; Resident Advisor's data feed is a backup. Merged by date.
- Any event link not seen before counts as a newly announced event.
- New events are added to state/data.json, docs/index.html (served by GitHub Pages) is
  rebuilt from template.html, and one ntfy notification is sent. No new events -> no notification.
- An event page that cannot be loaded or read is retried next run instead of being marked as seen, and
  an unexpected error at one club does not stop the others.
- Runs when state/garage.json is pushed; the scheduled runs are backups that skip if this week is done.
- The first time a club is checked, its current events are stored silently (baseline).
"""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
SEEN_FILE = ROOT / "state" / "seen.json"
DATA_FILE = ROOT / "state" / "data.json"  # same format as the original Claude artifact
TEMPLATE_FILE = ROOT / "template.html"
HEALTH_FILE = ROOT / "state" / "health.json"
PAGE_FILE = ROOT / "docs" / "index.html"

# The page gets its club list (filter buttons, names, sources) from here.
CLUBS = [
    {
        "id": "fuse", "name": "Fuse", "city": "Brussels",
        "list": "https://www.fuse.be/",
        "pattern": r"^https://(www\.)?fuse\.be/events/[^/?#]+$",
    },
    {
        "id": "c12", "name": "C12", "city": "Brussels",
        "list": "https://c12space.com/",
        "pattern": r"^https://(www\.)?c12space\.com/event/[^/?#]+$",
    },
    {
        # garageklub.be refuses GitHub's servers; see garage_events() for the sources used.
        "id": "garage", "name": "Garage", "city": "Antwerp", "custom": True,
        "site": "garageklub.be (read weekly by a Claude task) and ra.co",
    },
]
GARAGE_FILE = ROOT / "state" / "garage.json"  # written weekly by a Claude scheduled task
GARAGE_MAX_AGE_DAYS = 10
GARAGE_RA_VENUE = "236311"
RA_GRAPHQL = "https://ra.co/graphql"

FAILURE_ALERT_AFTER = 3  # consecutive failed weeks (per club or event page) before a "check needed" alert
WEEK_START = (2, 16)  # the weekly check counts from Wednesday 16:00 UTC (weekday, hour)
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "en,nl;q=0.8,fr;q=0.6",
}
UNDATED_DAYS = 60  # how long an event without a date stays on the page
# Month names and abbreviations in English, Dutch and French.
MONTHS = {
    1: "jan january januari janv janvier",
    2: "feb february februari fév fev févr fevr février fevrier",
    3: "mar march mrt maart mars",
    4: "apr april avr avril",
    5: "may mei mai",
    6: "jun june juni juin",
    7: "jul july juli juil juillet",
    8: "aug august augustus aoû aou août aout",
    9: "sep sept september septembre",
    10: "oct october okt oktober octobre",
    11: "nov november novembre",
    12: "dec december déc décembre decembre",
}
MONTH_NUM = {w: n for n, words in MONTHS.items() for w in words.split()}
MONTH_RX = "(" + "|".join(sorted(MONTH_NUM, key=len, reverse=True)) + r")\.?(?![a-zàâçéèêëîïôûùüÿ])"


# ---------------------------------------------------------------- helpers
def load(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def fetch(url: str, tries: int = 3) -> str:
    last = None
    for attempt in range(tries):
        try:
            r = requests.get(url, headers=HEADERS, timeout=30)
            if r.status_code == 429 and attempt < tries - 1:  # rate limited: wait and try again
                time.sleep(30 * (attempt + 1))
                continue
            r.raise_for_status()
            r.encoding = r.encoding if r.encoding and r.encoding.lower() != "iso-8859-1" else "utf-8"
            return r.text
        except requests.RequestException as e:
            last = e
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"could not fetch {url}: {last}")


def normalize(url: str) -> str:
    parts = urlsplit(unquote(url.strip()))
    path = parts.path.rstrip("/")
    return urlunsplit(("https", parts.netloc.lower(), path, "", ""))


def event_links(club: dict) -> list[str]:
    soup = BeautifulSoup(fetch(club["list"]), "html.parser")
    pat = re.compile(club["pattern"])
    links = []
    for a in soup.find_all("a", href=True):
        u = normalize(urljoin(club["list"], a["href"]))
        if pat.match(u) and u not in links:
            links.append(u)
    return links


def meta(soup: BeautifulSoup, *names: str) -> str:
    for n in names:
        tag = soup.find("meta", attrs={"property": n}) or soup.find("meta", attrs={"name": n})
        if tag and tag.get("content"):
            return tag["content"].strip()
    return ""


def guess_year(month: int, day: int, today: dt.date) -> dt.date | None:
    for year in (today.year, today.year + 1):
        try:
            d = dt.date(year, month, day)
        except ValueError:
            return None
        if d >= today - dt.timedelta(days=30):
            return d
    return None


def find_date(soup: BeautifulSoup, text: str, today: dt.date) -> dt.date | None:
    # 1) structured data (schema.org Event)
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(s.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        items = data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []
        for it in items:
            if isinstance(it, dict) and it.get("startDate"):
                try:
                    return dt.date.fromisoformat(str(it["startDate"])[:10])
                except ValueError:
                    pass
    # 2) explicit full dates: 12/02/2027 or 2027-02-12
    m = re.search(r"\b(20\d\d)-(\d\d)-(\d\d)\b", text)
    if m:
        try:
            return dt.date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            pass
    m = re.search(r"\b(\d{1,2})[./](\d{1,2})[./](20\d\d)\b", text)
    if m:
        try:
            return dt.date(int(m[3]), int(m[2]), int(m[1]))
        except ValueError:
            pass
    # 3) "12 Feb (2027)" or "Feb 12 (2027)", English, Dutch or French month names
    day_rx = r"(\d{1,2})(?:st|nd|rd|th|er|e)?(?![0-9a-z])"
    for rx, order in ((rf"\b{day_rx}\s+{MONTH_RX}(?:\s+(20\d\d))?", "dm"),
                      (rf"\b{MONTH_RX}\s+{day_rx}(?:[^0-9]{{0,12}}?(20\d\d))?", "md")):
        m = re.search(rx, text, re.I)
        if m:
            day_s, month_s = (m[1], m[2]) if order == "dm" else (m[2], m[1])
            month_n = MONTH_NUM[month_s.lower()]
            try:
                return dt.date(int(m[3]), month_n, int(day_s)) if m[3] \
                    else guess_year(month_n, int(day_s), today)
            except ValueError:
                continue
    return None


def lineup_from_heading(soup: BeautifulSoup) -> list[str]:
    """Artist names listed after a 'Line up' / 'Lineup' heading (Fuse event pages)."""
    for label in soup.find_all(string=re.compile(r"^\s*line[\s-]?up\s*:?\s*$", re.I)):
        names: list[str] = []
        for s in label.find_all_next(string=True):
            if s.parent is None or s.parent.name in ("script", "style", "noscript"):
                continue
            t = " ".join(s.split())
            if not t:
                continue
            if re.match(r"^room\s*\d+$", t, re.I):
                continue
            if s.parent.name in ("h1", "h2", "h3", "h4", "h5", "h6") or len(t) > 40 or len(t.split()) > 5:
                break
            if t.startswith("/") and names:  # "Colin Benders" "/ LIVE" "/ ALL NIGHT LONG"
                q = t.lstrip("/ ").lower()
                names[-1] = names[-1][:-1] + f", {q})" if names[-1].endswith(")") else f"{names[-1]} ({q})"
                continue
            if t not in names:
                names.append(t)
            if len(names) >= 40:
                break
        if names:
            return names
    return []


def lineup_from_title(title: str) -> list[str]:
    """'Fuse presents: NYE w/ Len Faki & Steffi' -> ['Len Faki', 'Steffi']."""
    m = re.search(r"\bw/\s*(.+)$", title, re.I) or re.search(r"\bpresents:?\s*(.+)$", title, re.I)
    if not m:
        return []
    parts = [p.strip(" .") for p in re.split(r",|\s+&\s+", m[1]) if p.strip(" .")]
    return [p for p in parts if len(p) <= 40 and not re.search(r"\bmore\b", p, re.I)]


def clean_title(title: str) -> str:
    """Drop a trailing venue or site name: 'Event | Fuse' -> 'Event'."""
    title = re.sub(r"\s+at Garage( Klub)?(, Antwerp.*)?$", "", title, flags=re.I)  # RA / Technoairlines titles
    title = re.sub(r"\s*[|–—⟋-]\s*(fuse|c12[^|]*|garage[^|]*|ra|techno ?airlines)\s*$", "", title, flags=re.I)
    return title.strip()


def event_details(url: str, club: dict, today: dt.date) -> dict:
    slug_title = url.rsplit("/", 1)[-1].replace("-", " ").title()
    info = {"club": club["name"], "club_id": club["id"], "city": club["city"], "url": url,
            "title": slug_title, "date": None, "lineup": ""}
    try:
        soup = BeautifulSoup(fetch(url), "html.parser")
    except RuntimeError as e:
        print(f"  ! {e}", file=sys.stderr)
        info["error"] = "dead" if "404" in str(e) else "retry"
        return info
    h1 = soup.find("h1")
    title = meta(soup, "og:title") or (h1.get_text(" ", strip=True) if h1 else "") \
        or (soup.title.get_text(strip=True) if soup.title else "")
    if title.endswith(("…", "...")) and h1 and len(h1.get_text(strip=True)) > len(title) - 3:
        title = h1.get_text(" ", strip=True)
    if title:
        info["title"] = clean_title(title)
    info["lineup"] = meta(soup, "og:description", "description")
    info["names"] = lineup_from_heading(soup)
    for t in soup(["script", "style", "noscript"]):
        # A tag nested in one already removed (e.g. <style> inside <noscript>) is gone too: skip it.
        if not t.decomposed and t.get("type") != "application/ld+json":
            t.decompose()
    text = soup.get_text(" ", strip=True)
    d = find_date(soup, (info["title"] + " " + text)[:20000], today)
    info["date"] = d.isoformat() if d else None
    return info


# ---------------------------------------------------------------- Garage Klub
def garage_from_file(club: dict, today: dt.date, skip: set[str]) -> list[dict]:
    """Garage's own event list, saved to state/garage.json by a weekly Claude scheduled task
    (garageklub.be blocks GitHub's servers, so this run cannot read it itself)."""
    data = load(GARAGE_FILE, None)
    if not data:
        raise RuntimeError("state/garage.json missing")
    updated = dt.date.fromisoformat(data.get("updated", "1970-01-01"))
    if (today - updated).days > GARAGE_MAX_AGE_DAYS:
        raise RuntimeError(f"state/garage.json is stale (last updated {updated})")
    out = []
    for e in data.get("events") or []:
        date = str(e.get("date") or "")[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) or date < today.isoformat() or date in skip:
            continue
        out.append({"club": club["name"], "club_id": club["id"], "city": club["city"],
                    "url": e.get("url") or "https://garageklub.be/event-list/", "date": date,
                    "title": clean_title(e.get("title") or "Garage Klub"),
                    "names": [str(n) for n in e.get("lineup") or [] if str(n).strip()], "lineup": ""})
    return out


def garage_from_ra(club: dict, today: dt.date, skip: set[str]) -> list[dict]:
    query = ("query($id: ID!) { venue(id: $id) { events(type: LATEST, limit: 50) "
             "{ id title date artists { name } } } }")
    r = requests.post(RA_GRAPHQL, json={"query": query, "variables": {"id": GARAGE_RA_VENUE}}, timeout=30,
                      headers={**HEADERS, "Content-Type": "application/json",
                               "Referer": f"https://ra.co/clubs/{GARAGE_RA_VENUE}"})
    r.raise_for_status()
    body = r.json()
    if body.get("errors"):
        raise RuntimeError(f"RA error: {body['errors'][0].get('message')}")
    out = []
    for e in ((body.get("data") or {}).get("venue") or {}).get("events") or []:
        date = str(e.get("date") or "")[:10]
        if not date or date < today.isoformat():
            continue
        out.append({"club": club["name"], "club_id": club["id"], "city": club["city"],
                    "url": f"https://ra.co/events/{e['id']}", "date": date,
                    "title": clean_title(e.get("title") or "Garage Klub"),
                    "names": [a["name"] for a in e.get("artists") or [] if a.get("name")], "lineup": ""})
    return out


def garage_events(club: dict, today: dt.date) -> list[dict]:
    """Garage Klub events from Garage's own list (state/garage.json) and RA (dates the list lacks, and
    lineups where the list has none), one per date. Raises only if both sources fail."""
    by_date: dict[str, dict] = {}
    errors = []
    for name, source in (("garageklub.be (state/garage.json)", garage_from_file), ("RA", garage_from_ra)):
        try:
            found = source(club, today, set(by_date))
            print(f"  Garage via {name}: {len(found)} upcoming")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {e}")
            print(f"  ! Garage via {name} failed: {e}", file=sys.stderr)
            continue
        for ev in found:
            have = by_date.get(ev["date"])
            if not have:
                by_date[ev["date"]] = ev
            elif not have["names"] and ev["names"]:
                have["names"] = ev["names"]
    if len(errors) == 2:
        raise RuntimeError("; ".join(errors))
    return [by_date[d] for d in sorted(by_date)]


def notify(message: str, title: str, click: str | None = None, tags: str = "tada") -> bool:
    """Send an ntfy message. Returns False (and logs) on failure instead of raising."""
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        print(f"[no NTFY_TOPIC set] would notify: {title}: {message}")
        return True
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    headers = {"Title": title, "Tags": tags}
    if click:
        headers["Click"] = click
    try:
        r = requests.post(f"{server}/{topic}", data=message.encode("utf-8"), headers=headers, timeout=30)
        r.raise_for_status()
    except requests.RequestException as e:
        print(f"notification failed: {e}", file=sys.stderr)
        return False
    return True


def page_url() -> str:
    if os.environ.get("PAGE_URL"):
        return os.environ["PAGE_URL"]
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" in repo:
        owner, name = repo.split("/", 1)
        return f"https://{owner.lower()}.github.io/{name}/"
    return ""


def split_lineup(text: str) -> tuple[list[str], str]:
    """Turn a page description into a lineup list when it looks like one; otherwise return it as a note."""
    text = re.sub(r"^\s*line-?up\s*:\s*", "", text or "", flags=re.I).strip()
    if not text:
        return [], ""
    parts = [p.strip(" .") for p in re.split(r",|\s+&\s+|\s+/\s+|\n", text) if p.strip(" .")]
    if len(parts) >= 2 and all(len(p) <= 40 and len(p.split()) <= 5 for p in parts):
        return parts, ""
    first = re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0]
    return [], first[:160] + ("…" if len(first) > 160 else "")


def add_week(data: dict, events: list[dict], today: dt.date, baseline: bool = False) -> None:
    used = {e["id"] for w in data["weeks"] for e in w["events"]}
    out = []
    for ev in events:
        base = f"{ev['club_id']}-{ev['date'] or 'undated-' + today.isoformat()}"
        eid, n = base, 2
        while eid in used:
            eid, n = f"{base}-{n}", n + 1
        used.add(eid)
        lineup, note = (ev["names"], "") if ev.get("names") else split_lineup(ev.get("lineup", ""))
        if not lineup:
            lineup = lineup_from_title(ev["title"])
            if lineup:
                note = ""
        item = {"id": eid, "club": ev["club_id"], "date": ev["date"], "title": ev["title"],
                "lineup": lineup, "url": ev["url"]}
        if not item["date"]:  # shown under "Date not announced" for UNDATED_DAYS days
            item["added"] = today.isoformat()
            note = (note + " " if note else "") + "Date not found; check the event page."
        if note:
            item["kind"] = note
        out.append(item)
    week = {"date": today.isoformat(), "title": f"Week of {today.day} {today.strftime('%B %Y')}", "events": out}
    if baseline:
        week["baseline"] = True  # shown under "Already announced", not "New"
    data["weeks"].insert(0, week)


def title_words(title: str) -> set[str]:
    words = set(re.findall(r"[^\W_]+", title.lower()))
    return words - {"presents", "w", "x", "fuse", "c12", "and", "the", "with", "feat", "ft"}


def find_existing(data: dict, ev: dict) -> dict | None:
    """An event already on the page that is the same night under a new URL (renamed page)."""
    if not ev["date"]:
        return None
    new_words = title_words(ev["title"])
    for w in data["weeks"]:
        for item in w["events"]:
            if item["club"] != ev["club_id"] or item["date"] != ev["date"]:
                continue
            old_words = title_words(item["title"])
            overlap = len(new_words & old_words) / max(1, min(len(new_words), len(old_words)))
            if overlap >= 0.5:
                return item
    return None


def render_page(data: dict) -> str:
    template = TEMPLATE_FILE.read_text(encoding="utf-8")
    clubs = {c["id"]: {"name": c["name"], "city": c["city"],
                       "site": c.get("site") or urlsplit(c["list"]).netloc.removeprefix("www.")}
             for c in CLUBS}
    page = {**data, "clubs": clubs, "undated_days": UNDATED_DAYS}
    blob = json.dumps(page, ensure_ascii=False, indent=1).replace("</", "<\\/")
    return template.replace("__DATA__", blob)


# ---------------------------------------------------------------- main
def week_done(last_run: str | None, now: dt.datetime) -> bool:
    """True if a check already completed since the latest Wednesday 16:00 UTC."""
    if not last_run:
        return False
    weekday, hour = WEEK_START
    start = now.replace(hour=hour, minute=0, second=0, microsecond=0) - dt.timedelta(days=(now.weekday() - weekday) % 7)
    if start > now:
        start -= dt.timedelta(days=7)
    return dt.datetime.fromisoformat(last_run) >= start


def read_event(url: str, club: dict, today: dt.date) -> dict:
    """event_details(), but a page that breaks the parser is retried next run instead of stopping this one."""
    try:
        return event_details(url, club, today)
    except Exception as e:  # noqa: BLE001
        print(f"  ! could not read {url}: {type(e).__name__}: {e}", file=sys.stderr)
        return {"url": url, "error": "retry", "reason": f"{type(e).__name__}: {e}"}


def check_club(club: dict, today: dt.date, seen: dict, data: dict, pages: dict) -> tuple[int, list, list, list]:
    """Check one club. Returns (number listed, new events, baseline events, pages that keep failing).
    Changes `seen` and `pages` only at the end, so a crash halfway leaves the club to be redone next run."""
    cid = club["id"]
    if club.get("custom"):
        garage = {e["date"]: e for e in garage_events(club, today)}  # keyed by date
        links = list(garage)
    else:
        links = event_links(club)
    if not links:
        raise RuntimeError("no events found (layout changed?)")

    new, baseline = [], []
    first = cid not in seen
    known = set(seen.get(cid, []))
    fresh = [u for u in links if u not in known]
    retry: dict[str, str] = {}  # event pages that failed: not marked seen, tried again next run
    print(f"{club['name']}: first run, {len(links)} listed (no notification)" if first
          else f"{club['name']}: {len(links)} listed, {len(fresh)} new")
    for u in fresh:
        ev = garage[u] if club.get("custom") else read_event(u, club, today)
        if ev.get("error"):
            if ev["error"] == "retry":
                retry[u] = ev.get("reason", "could not load")
            continue
        if first:
            if ev["date"] and ev["date"] >= today.isoformat():
                print(f"  = {ev['title']} ({ev['date']})")
                baseline.append(ev)
            continue
        if ev["date"] and ev["date"] < today.isoformat():
            print(f"  - skipped (in the past): {ev['title']}")
            continue
        old = find_existing(data, ev)
        if old:
            why = "already listed" if old["url"] == ev["url"] else "renamed page, updated"
            print(f"  ~ {why}: {old['title']} -> {ev['title']}")
            old.update(title=ev["title"], url=ev["url"])
            continue
        print(f"  + {ev['title']} ({ev['date']}) lineup: {ev.get('names') or ev.get('lineup') or '-'}")
        new.append(ev)

    # Count failed weeks per event page; forget pages that work again or are no longer listed.
    counts = {u: pages.get(u, {}).get("failures", 0) + 1 for u in retry}
    for u in [u for u, p in pages.items() if p.get("club") == cid and u not in retry]:
        del pages[u]
    for u, n in counts.items():
        pages[u] = {"club": cid, "failures": n, "last_error": retry[u][:300]}
    seen[cid] = sorted((known | set(links)) - set(retry))
    return len(links), new, baseline, [u for u, n in counts.items() if n == FAILURE_ALERT_AFTER]


def main() -> int:
    today = dt.date.today()
    now_dt = dt.datetime.now(dt.timezone.utc)
    now = now_dt.isoformat(timespec="seconds")
    seen: dict = load(SEEN_FILE, {})
    data: dict = load(DATA_FILE, {"updated": "", "weeks": []})
    health: dict = load(HEALTH_FILE, {})
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and week_done(health.get("last_run"), now_dt):
        # A second check could also move this week's events out of "New" on the page.
        print(f"Already checked this week ({health['last_run']}); nothing to do.")
        return 0
    health.setdefault("clubs", {})
    pages: dict = health.setdefault("pages", {})
    new_events: list[dict] = []
    baseline_events: list[dict] = []
    alerts: list[str] = []
    bad_pages: list[str] = []

    for club in CLUBS:
        h = health["clubs"].setdefault(club["id"], {"failures": 0})
        try:
            count, new, baseline, bad = check_club(club, today, seen, data, pages)
        except Exception as e:  # noqa: BLE001
            h["failures"] += 1
            h["last_error"] = f"{type(e).__name__}: {e}"[:300]
            print(f"{club['name']}: FAILED ({h['failures']}x): {type(e).__name__}: {e}", file=sys.stderr)
            if h["failures"] == FAILURE_ALERT_AFTER:
                alerts.append(club["name"])
            continue
        h.update(failures=0, last_ok=now, last_count=count)
        h.pop("last_error", None)
        new_events += new
        baseline_events += baseline
        bad_pages += bad

    if baseline_events:
        baseline_events.sort(key=lambda e: (e["date"] or "9999", e["club"]))
        add_week(data, baseline_events, today, baseline=True)
    if new_events:
        new_events.sort(key=lambda e: (e["date"] or "9999", e["club"]))
        add_week(data, new_events, today)
    data["updated"] = today.isoformat()

    health["last_run"] = now  # also keeps the scheduled workflow alive (one commit per run)
    save(SEEN_FILE, seen)
    save(DATA_FILE, data)
    save(HEALTH_FILE, health)
    PAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
    PAGE_FILE.write_text(render_page(data), encoding="utf-8")

    # State is saved first: a failed notification still keeps the page up to date.
    # The run then exits 1 so it shows as failed in the Actions tab (GitHub emails you).
    ok = True
    url = page_url()
    if new_events:
        ok &= notify(f"New events announced: {url}".strip(), "Event Calendar", click=url or None)
    if alerts and os.environ.get("ALERT_ON_FAILURE", "1") != "0":
        ok &= notify(f"Could not read {', '.join(alerts)} for {FAILURE_ALERT_AFTER} weeks in a row. "
                     "The site may have changed; the scraper needs a look.",
                     "Event Calendar: check needed", tags="warning")
    if bad_pages and os.environ.get("ALERT_ON_FAILURE", "1") != "0":
        ok &= notify(f"Could not read this event page for {FAILURE_ALERT_AFTER} weeks in a row, so it is missing "
                     f"from the calendar: {', '.join(bad_pages)}", "Event Calendar: check needed",
                     click=bad_pages[0], tags="warning")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
