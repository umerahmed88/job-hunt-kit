# Job-Hunt Kit — Handoff

Finds **new** jobs on LinkedIn and Indeed (optionally Bayt / Google Jobs) every
morning, scores each against **your** profile, and logs them to **your** Google
Sheet. You review the Sheet and apply yourself. **It never applies for you.**

Claude does the scheduling and the scoring. You do a ~15-minute setup, answer a few
questions, and Claude handles the rest.

## What you need

| What | Why | Cost |
|---|---|---|
| **Claude** account with Claude Code / scheduled tasks | Runs the scan on a schedule and scores the jobs | Your Claude plan |
| **Apify** account + API token (console.apify.com -> Settings -> API & Integrations) | Scrapes the job boards (LinkedIn ~ $1 / 1,000 results, Indeed ~ $3 / 1,000). **Set a monthly usage limit** under Settings -> Usage & limits | Free credit, then pay-per-result |
| A **blank Google Sheet** you own | Where every job is logged | Free |
| A **Google service account** (Claude walks you through it) | Lets the scan write to that Sheet. Sharing a link isn't enough for a script | Free |
| **Resend** account + API key — *optional* | Emails you the day's top matches | Free tier is enough |
| Your **LinkedIn profile PDF** (Profile -> More -> Save to PDF) and **CV** | Basis for scoring | Free |

No Slack, Gmail connection, Gemini key, or Google Sheets connector is needed.

## Getting started

1. Put this folder in your own **private** GitHub repo and open it in Claude Code.
2. Tell Claude: **"Onboard me using CLAUDE.md."** It will:
   - interview you in three short rounds (who you are and the roles you want, your
     screening facts, and delivery choices),
   - build `profile_summary.txt` and `facts_about_me.yaml` from your PDF, CV and answers
     (check every line — the facts go into real applications under your name),
   - fill `config.yaml` (job titles, cities, boards, filters),
   - help you create the service account, share your Sheet with it, and store your keys
     safely (never in chat or in git),
   - run the tests, a dry run, and one small real run (3 jobs) to confirm rows land in your Sheet,
   - create the daily scheduled task at the time and time zone you pick.

## Daily use

1. Open your Sheet and sort by `fit_score` (highest first).
2. Read `matched_requirements`, `missing_requirements` and `reasoning`.
3. Copy `tailored_note` and `screening_answers`, then apply on the job's own site.
4. Set `status` to `applied` or `rejected`. The scan never overwrites that column.

## How it works

`python jobhunt.py fetch` -> scrapes via Apify, skips jobs already in your Sheet,
applies your filters, writes `work/pending_jobs.json` -> **Claude scores them**
(rules in `SCORING.md`) into `work/scored.json` -> `python jobhunt.py publish` -> appends
rows to the Sheet and emails the top fits.

Factual answers (experience, notice period, work authorization, salary) are copied
verbatim from `facts_about_me.yaml`. They are never generated.

## Limits to know about

- **Quiet days happen.** LinkedIn's terms prohibit scraping even without a login. This
  uses no login or cookies, so your account isn't touched; the realistic risk is the
  scraper's IP getting blocked.
- **Apify cap:** if every scraper fails with "Monthly usage hard limit exceeded", you've
  hit your cap. Raise it or wait for the reset.
- **Your keys live in your Claude environment's settings** (stored as plain text there), so
  use limited keys: an Apify token with a monthly cap, a service account shared on this
  one Sheet only, and a send-only Resend key.
- **Scheduled tasks can be delayed** or paused. If a morning is missing, ask Claude to
  check the schedule's last run.
- **Scores are a triage aid, not a verdict.** Read the job before applying.
- **Scraper formats change.** If results go empty or odd, ask Claude to check the Apify
  actors' output fields against `normalize_job()`.

## Commands (Claude runs these for you)

```bash
pip install -r requirements.txt
pytest -q
python jobhunt.py fetch --dry-run && python jobhunt.py publish --dry-run   # no network
python jobhunt.py fetch --max-jobs 3                                       # small real run
python jobhunt.py publish
```

## License

[MIT](LICENSE). Use it, change it, share it. No warranty. You are responsible for
complying with each job board's terms and for how you use your own data and API keys.
