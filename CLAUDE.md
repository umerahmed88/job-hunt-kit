# CLAUDE.md — job-hunt kit

This project finds new jobs on LinkedIn / Indeed (optionally Bayt, Google Jobs),
scores them against the candidate's profile, and logs them to the candidate's Google
Sheet. It **never applies** for anything. Humans read `README.md`; this file is for you.

Files: `jobhunt.py` (fetch / publish), `config.yaml` (searches, boards, filters),
`facts_about_me.example.yaml` + `profile_summary.example.txt` (templates for the
git-ignored personal files), `SCORING.md` (how to score), `extract_profile.py`
(PDF -> text), `test_pipeline.py` (`pytest -q`).

Never commit, print, or echo `profile_summary.txt`, `facts_about_me.yaml`, API keys,
or the service-account JSON. Never ask the candidate to paste a secret into chat.

## Mode 1 — Onboarding (when `config.yaml` or the personal files still contain FILL_ME)

Run this as a short interview. Ask in 3 small batches, not one question at a time,
and skip anything you can read from the LinkedIn PDF / CV.

1. **Identity + target.** Name, city/country, right to work there; 3-8 role titles
   they'd really apply for (role-shaped, e.g. "Product Manager" not a bare tool name);
   seniority; which cities; remote wanted?
2. **Screening facts** (go into applications verbatim, so ask, never infer): years
   of experience, notice period, work authorization, sponsorship needed, salary
   expectation with currency, education, languages, location preference.
3. **Delivery.** Boards (default LinkedIn + Indeed; Bayt suits the Middle East),
   hard blockers to filter out (e.g. "citizens only"), run time + time zone, and
   whether they want a daily email (address + minimum score, default 7).

Then:

1. Ask for their LinkedIn PDF and CV. Write `profile_summary.txt` from them (copy
   `profile_summary.example.txt` for the shape, or run `extract_profile.py` and
   tighten the result). Include a "Hard gaps" section. Have the candidate read it.
2. Copy `facts_about_me.example.yaml` -> `facts_about_me.yaml` and fill it from
   their answers. Read it back to them line by line.
3. Fill `config.yaml`: `search.*`, `boards.*`, `market.*` (Indeed country code,
   Google country, Bayt slug), `filters.relevance_terms` / `relevance_acronyms`
   (words that signal a relevant job in their field) and `filters.exclude_phrases`.
4. Make sure the repo is **private** and `profile_summary.txt` / `facts_about_me.yaml`
   are git-ignored (`git status` must not list them).
5. Set up access — see "Secrets and Sheet access" below.
6. `pip install -r requirements.txt`, `pytest -q`, `python jobhunt.py fetch --dry-run`
   then `python jobhunt.py publish --dry-run`.
7. **One small real run**: `python jobhunt.py fetch --max-jobs 3`. Open the pending file,
   check the Apify field names produced sensible titles/companies/locations (actor
   output can drift; adjust `normalize_job()` if not). Score them, `publish`, and
   confirm the rows landed in the Sheet.
8. Create the daily scheduled task (Mode 2 prompt below) at their time and time zone.
   Tell them the first scheduled run may be large (up to `max_jobs_per_run`).

## Secrets and Sheet access

A shared Sheet link alone can't be written to by a script: it needs a credential.
Use a Google **service account**:

1. console.cloud.google.com -> new project -> enable **Google Sheets API**.
2. IAM -> Service accounts -> create one -> Keys -> add key -> JSON.
3. Open the candidate's Sheet -> Share -> add the service account's email
   (`...iam.gserviceaccount.com`) as **Editor**. (The Sheet ID is the part of its URL
   between `/d/` and `/edit`.)

Needed values: `APIFY_API_TOKEN`, `SHEET_ID`, `GOOGLE_SERVICE_ACCOUNT_JSON` (whole
JSON), and optionally `RESEND_API_KEY` + `NOTIFY_EMAIL_FROM` + `NOTIFY_EMAIL_TO`.
For scheduled cloud runs, they go in the Claude environment's secrets/variables
settings (use the documentation tool for the current steps) — not in the repo, not in
chat. Environment settings are stored in plain text on that environment, so use
low-blast-radius keys: an Apify token with a monthly usage cap, a service account
shared on this one Sheet only, a send-only Resend key. For local runs use `.env`
(git-ignored) and `export` the variables.

## Mode 2 — Daily run (what the scheduled task does)

1. `python jobhunt.py fetch`. If it fails, read the message (missing env var, FILL_ME,
   Apify limit, Sheet permission) and report it; do not retry in a loop.
2. If `work/pending_jobs.json` is empty, stop and report "no new jobs".
3. Read `SCORING.md` and `profile_summary.txt`, score **every** pending job, and write
   `work/scored.json`.
4. `python jobhunt.py publish`.
5. Report: found / new / filtered / logged, the top 3 fits with scores, and any
   warnings (unscored jobs, email failure).

Scheduled-task prompt to use:

> Run the daily job scan in this repo following CLAUDE.md "Mode 2". Fetch new jobs,
> score every one per SCORING.md against profile_summary.txt, publish them to the
> Google Sheet, and send the top-fit email if configured. Do not change the `status`
> column of existing rows, never invent facts, and never apply to anything. Finish with
> a short report: found / new / logged and the top 3 fits.

## Known limits (tell the candidate)

- LinkedIn's terms prohibit scraping even without login. This uses no login or
  cookies; the realistic risk is IP-blocking, so empty days happen.
- If every scraper fails with "Monthly usage hard limit exceeded", the Apify cap is
  hit — raise it or wait for the reset.
- Apify actor schemas drift. First place to look when results go empty or odd:
  `scrape_all()` inputs and `normalize_job()` keys.
- Scheduled tasks can be delayed or paused; check the schedule's last run if a day is missing.
