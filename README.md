# Event Calendar

Every Wednesday evening, a GitHub Action checks Fuse and C12 (Brussels)
and Garage Klub (Antwerp) for newly announced events. garageklub.be blocks GitHub's servers, so a weekly
Claude scheduled task (Wednesdays around 18:40 Brussels time) reads it and pushes the events to
`state/garage.json`, which starts this check; Resident Advisor is a backup. When it finds any, it adds them to the calendar page and announces them with one
ntfy notification: "New events announced: <link>". When there are none, you get nothing.

## Setup (about 10 minutes, easiest on a computer)

1. **ntfy**: install the ntfy app and subscribe to a topic with a long, hard-to-guess name,
   e.g. `event-calendar-k7q2m9x4`. Anyone who knows the name can read it, so treat it like a password.
2. **GitHub repo**: create a new **public** repository (GitHub Pages is free only for public repos)
   and upload every file from this folder, including the hidden `.github` folder.
3. **Secret**: in the repo go to Settings → Secrets and variables → Actions → New repository secret.
   Name `NTFY_TOPIC`, value is your topic name.
4. **Page**: Settings → Pages → Build and deployment → Source "Deploy from a branch",
   branch `main`, folder `/docs`. Your page will be at `https://<your-username>.github.io/<repo-name>/`.
5. **First run**: Actions tab → "Weekly club check" → Run workflow. The first run only records the
   events already listed (no notification). From then on it runs when
   `state/garage.json` is pushed, with backup runs on Wednesday night and Thursday morning that do nothing
   if the week's check is already done.

## Good to know

- **Test the notification**: delete one line from `state/seen.json` and run the workflow by hand.
  That event will come back as "new".
- **If a site changes its layout**, the scraper can stop finding events. After 3 failed weeks in a row
  for the same club you get a "check needed" notification. The same goes for one event page that can't be read for 3 weeks. To turn that off, add
  `ALERT_ON_FAILURE: "0"` under `env:` in `.github/workflows/weekly.yml`.
- **The page** is built from `template.html` (same design as the original Claude artifact) and written to
  `docs/index.html`; its events live in `state/data.json`. Edit the template, not `docs/index.html`.
- **Events without a date** show under "Date not announced" for 60 days (`UNDATED_DAYS` in `scrape.py`).
  An event page that fails to load is not marked as seen and is tried again the next week.
- **Renamed event pages** (same club, same date, similar title) update the existing entry instead of
  showing up as a new event.
- **If a run crashes**, you get a "check needed" notification with a link to the log. A problem with one
  event page or one club does not stop the rest of the check.
- **Tests** (`tests/`) run on every change to the scraper: `python -m unittest discover -s tests`.
- **If the notification fails**, the page and state are still saved, and the run shows as failed in the
  Actions tab.
- **Lineups** come from each event page's description. Some clubs put the full lineup there,
  some only a short blurb, so the page always links to the event.
- **Inactive repos**: GitHub pauses scheduled workflows in repos with no activity for 60 days. Each run
  commits a small state update, which keeps it active.
- **Adding a club**: add an entry to `CLUBS` in `scrape.py` with its listing URL and a regex for its
  event-page links. The page takes its filter buttons and source list from there.
- **Dependencies** are pinned to exact versions in `requirements.txt`; update them deliberately.
