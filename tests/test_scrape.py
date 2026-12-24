"""Offline tests: every page comes from tests/pages or is made up here, and nothing is sent."""
import contextlib
import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import scrape  # noqa: E402

PAGES = Path(__file__).parent / "pages"
FUSE, C12 = scrape.CLUBS[0], scrape.CLUBS[1]
TODAY = dt.date(2026, 12, 24)
FAR = (dt.date.today() + dt.timedelta(days=40)).isoformat()


def page(name):
    return (PAGES / name).read_text(encoding="utf-8")


def event_page(title):
    return f"<h1>{title}</h1><p>{FAR}</p>"


class EventPage(unittest.TestCase):
    def details(self, name, club):
        with mock.patch.object(scrape, "fetch", return_value=page(name)):
            return scrape.event_details("https://x/e", club, TODAY)

    def test_nested_tags(self):  # crashed the run of 2026-12-23
        ev = self.details("nested_tags.html", FUSE)
        self.assertEqual((ev["title"], ev["date"], ev["names"]),
                         ("Nested Night", "2027-01-16", ["Artist One", "Artist Two"]))

    def test_structured_date_wins(self):
        self.assertEqual(self.details("structured.html", C12)["date"], "2027-02-05")

    def test_dutch_and_french_dates(self):
        for text in ("12 maart 2027", "12 mars 2027", "12/03/2027"):
            self.assertEqual(scrape.find_date(scrape.BeautifulSoup("", "html.parser"), text, TODAY),
                             dt.date(2027, 3, 12))


class WeekDone(unittest.TestCase):
    def check(self, last, now):
        return scrape.week_done(last, dt.datetime.fromisoformat(now))

    def test_backup_runs(self):
        done = "2026-12-30T17:45:00+00:00"  # Wednesday
        self.assertTrue(self.check(done, "2026-12-30T21:23:00+00:00"))
        self.assertTrue(self.check(done, "2026-12-31T08:23:00+00:00"))
        self.assertFalse(self.check("2026-12-24T09:00:00+00:00", "2026-12-30T21:23:00+00:00"))
        self.assertFalse(self.check("2026-12-29T09:00:00+00:00", "2026-12-31T08:23:00+00:00"))
        self.assertFalse(self.check(None, "2026-12-30T21:23:00+00:00"))


class FullRun(unittest.TestCase):
    """main() with fake websites, a temporary state folder and no notifications."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for name in ("SEEN_FILE", "DATA_FILE", "HEALTH_FILE", "GARAGE_FILE", "PAGE_FILE"):
            p = mock.patch.object(scrape, name, self.dir / name)
            p.start()
            self.addCleanup(p.stop)
        scrape.save(scrape.SEEN_FILE, {"fuse": [], "c12": [], "garage": []})
        scrape.save(scrape.GARAGE_FILE, {"updated": dt.date.today().isoformat(), "events": [
            {"date": FAR, "title": "Garage Night", "lineup": ["Gamma"], "url": "https://garageklub.be/line-up/g/"}]})
        self.sites = {
            "https://www.fuse.be/": '<a href="/events/good">x</a><a href="/events/bad">x</a>',
            "https://www.fuse.be/events/good": event_page("Good Fuse"),
            "https://www.fuse.be/events/bad": event_page("Bad Fuse"),
            "https://c12space.com/": '<a href="/event/one">x</a>',
            "https://c12space.com/event/one": event_page("C12 One"),
        }
        self.broken = {"https://www.fuse.be/events/bad"}

    def run_main(self, event="push"):
        def details(url, club, today, real=scrape.event_details):
            if url in self.broken:
                raise AttributeError("boom")
            return real(url, club, today)
        with mock.patch.object(scrape, "fetch", side_effect=lambda u: self.sites[u]), \
                mock.patch.object(scrape, "event_details", side_effect=details), \
                mock.patch.object(scrape, "garage_from_ra", return_value=[]), \
                mock.patch.object(scrape, "notify", return_value=True) as notify, \
                mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": event}), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = scrape.main()
        return code, [c.args[1] for c in notify.call_args_list]

    def titles(self):
        return sorted(e["title"] for w in scrape.load(scrape.DATA_FILE, {})["weeks"] for e in w["events"])

    def test_bad_page_is_skipped_retried_and_reported(self):
        self.assertEqual(self.run_main(), (0, ["Event Calendar"]))
        self.assertEqual(self.titles(), ["C12 One", "Garage Night", "Good Fuse"])
        self.assertNotIn("https://www.fuse.be/events/bad", scrape.load(scrape.SEEN_FILE, {})["fuse"])
        self.assertEqual(self.run_main(), (0, []))
        self.assertEqual(self.run_main(), (0, ["Event Calendar: check needed"]))
        self.assertEqual(self.run_main(), (0, []))  # one alert, not one per week
        self.broken.clear()
        self.assertEqual(self.run_main(), (0, ["Event Calendar"]))
        self.assertIn("Bad Fuse", self.titles())
        self.assertEqual(scrape.load(scrape.HEALTH_FILE, {})["pages"], {})

    def test_broken_club_does_not_stop_the_others(self):
        del self.sites["https://www.fuse.be/"]  # raises KeyError, an unexpected error
        self.assertEqual(self.run_main(), (0, ["Event Calendar"]))
        self.assertEqual(self.titles(), ["C12 One", "Garage Night"])
        self.assertEqual(scrape.load(scrape.SEEN_FILE, {})["fuse"], [])

    def test_backup_run_skips_when_done(self):
        self.run_main()
        before = scrape.DATA_FILE.read_text()
        with mock.patch.object(scrape, "week_done", return_value=True):
            self.assertEqual(self.run_main("schedule"), (0, []))
        self.assertEqual(scrape.DATA_FILE.read_text(), before)
        with mock.patch.object(scrape, "week_done", return_value=False):
            self.run_main("schedule")
        json.loads(scrape.DATA_FILE.read_text())


if __name__ == "__main__":
    unittest.main()
