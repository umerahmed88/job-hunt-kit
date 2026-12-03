#!/usr/bin/env python3
"""
jobhunt.py — daily job-hunt pipeline, designed to be driven by Claude.

Two stages with the scoring step in the middle (done by Claude, not by this script):

  1. python jobhunt.py fetch      Scrape new jobs via Apify, drop ones already in
                                  your Google Sheet, apply your filters, and write
                                  work/pending_jobs.json.
  2. (Claude)                     Reads work/pending_jobs.json + profile_summary.txt,
                                  scores each job per SCORING.md, and writes
                                  work/scored.json.
  3. python jobhunt.py publish    Appends one row per job to the Sheet (status
                                  "pending") and emails the top fits (optional).

It NEVER applies for a job. You review the Sheet and apply yourself. Factual
screening answers (experience, notice period, work authorization, salary...) come
verbatim from facts_about_me.yaml — they are never generated.

Flags:  --dry-run   fixtures only: no network, no Sheet writes, no email.

Env vars (see .env.example): APIFY_API_TOKEN, SHEET_ID, GOOGLE_SERVICE_ACCOUNT_JSON,
and optionally RESEND_API_KEY + NOTIFY_EMAIL_FROM + NOTIFY_EMAIL_TO.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.yaml"
PROFILE_SUMMARY_PATH = ROOT / "profile_summary.txt"
FACTS_PATH = ROOT / "facts_about_me.yaml"
FIXTURES_PATH = ROOT / "fixtures" / "sample_jobs.json"
WORK_DIR = ROOT / "work"
PENDING_PATH = WORK_DIR / "pending_jobs.json"
SCORED_PATH = WORK_DIR / "scored.json"

# Apify actors (API form uses ~ instead of /).
APIFY_LINKEDIN_ACTOR = "curious_coder~linkedin-jobs-scraper"
APIFY_INDEED_ACTOR = "misceres~indeed-scraper"
APIFY_GOOGLE_JOBS_ACTOR = "vero-api~google-jobs-scraper"
APIFY_BAYT_ACTOR = "easyapi~bayt-jobs-scraper"

SHEET_COLUMNS = [
    "date_found", "title", "company", "location", "seniority", "salary",
    "employment_type", "job_url", "fit_score", "matched_requirements",
    "missing_requirements", "reasoning", "tailored_note", "why_i_fit",
    "screening_answers", "status",
]

SCORE_FIELDS = (
    "fit_score", "matched_requirements", "missing_requirements",
    "reasoning", "tailored_note", "why_i_fit",
)

DEFAULT_CONFIG: dict[str, Any] = {
    "search": {
        "keywords": [], "locations": [], "remote_locations": [],
        "last_hours": 24, "full_time_only": True, "results_per_search": 50,
    },
    "boards": {"linkedin": True, "indeed": True, "bayt": False, "google_jobs": False},
    "market": {"indeed_country": "", "google_country": "", "bayt_country_slug": ""},
    "filters": {"relevance_terms": [], "relevance_acronyms": [], "exclude_phrases": []},
    "run": {"max_jobs_per_run": 60, "sheet_tab": "jobs"},
    "notify": {"min_score": 7, "top_n": 3},
}


# --------------------------------------------------------------------------- #
# PURE FUNCTIONS (unit-tested — no I/O, no network)
# --------------------------------------------------------------------------- #

def merge_config(user: dict[str, Any] | None) -> dict[str, Any]:
    """Overlay the user's config on the defaults, one level deep."""
    cfg = {k: dict(v) for k, v in DEFAULT_CONFIG.items()}
    for section, values in (user or {}).items():
        if isinstance(values, dict) and section in cfg:
            cfg[section].update(values)
        else:
            cfg[section] = values
    return cfg


def find_placeholders(obj: Any, path: str = "") -> list[str]:
    """Paths of every string value that still contains FILL_ME."""
    found: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            found += find_placeholders(v, f"{path}.{k}" if path else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            found += find_placeholders(v, f"{path}[{i}]")
    elif isinstance(obj, str) and "FILL_ME" in obj:
        found.append(path)
    return found


def build_linkedin_search_urls(
    keywords: list[str],
    locations: list[str],
    *,
    full_time_only: bool = True,
    last_hours: int = 24,
    remote: bool = False,
    exact_phrase: bool = True,
) -> list[str]:
    """Public LinkedIn job-search URLs, one per keyword x location.

    f_TPR=r{seconds} -> posted within last_hours; f_JT=F -> full-time;
    f_WT=2 -> remote work-type. Keywords are quoted (exact phrase) by default so
    LinkedIn doesn't silently broaden to unrelated "similar" jobs.
    """
    urls: list[str] = []
    for kw in keywords:
        for loc in locations:
            params: dict[str, str] = {
                "keywords": f'"{kw}"' if exact_phrase else kw,
                "location": loc,
            }
            if last_hours:
                params["f_TPR"] = f"r{last_hours * 3600}"
            if full_time_only:
                params["f_JT"] = "F"
            if remote:
                params["f_WT"] = "2"
            urls.append("https://www.linkedin.com/jobs/search/?" + urlencode(params))
    return urls


def build_bayt_search_urls(keywords: list[str], country_slug: str) -> list[str]:
    """Bayt.com search URLs, one per keyword (/en/{country}/jobs/{slug}-jobs/)."""
    urls: list[str] = []
    for kw in keywords:
        slug = re.sub(r"[^a-z0-9]+", "-", kw.lower()).strip("-")
        urls.append(f"https://www.bayt.com/en/{country_slug}/jobs/{slug}-jobs/")
    return urls


_JOB_ID_RE = re.compile(r"(?:/jobs/view/(?:[^/?]*-)?|currentJobId=|/view/)(\d{6,})")


def extract_linkedin_job_id(url: str) -> str | None:
    """Stable numeric LinkedIn job ID from any URL form (tracking params vary
    between scrapes, so dedupe on the ID, not the raw URL)."""
    if not url:
        return None
    m = _JOB_ID_RE.search(url)
    return m.group(1) if m else None


def canonical_job_url(job_id: str) -> str:
    return f"https://www.linkedin.com/jobs/view/{job_id}/"


def normalize_job(raw: dict[str, Any], source: str) -> dict[str, Any] | None:
    """Map one raw Apify record to our internal shape. Records with no
    resolvable ID are dropped (they can't be deduped safely)."""
    url = raw.get("link") or raw.get("url") or raw.get("jobUrl") or raw.get("job_url") or ""
    job_id = extract_linkedin_job_id(url) if source == "linkedin" else (
        raw.get("id") or raw.get("jobId") or url
    )
    if not job_id:
        return None
    employment_type = raw.get("employmentType") or raw.get("jobType") or ""
    if isinstance(employment_type, list):
        employment_type = ", ".join(str(t) for t in employment_type)
    return {
        "source": source,
        "job_id": str(job_id),
        "title": raw.get("title") or raw.get("jobTitle") or raw.get("positionName") or "",
        "company": raw.get("companyName") or raw.get("company") or raw.get("company_name") or "",
        "location": raw.get("location") or raw.get("jobLocation") or "",
        "seniority": raw.get("seniorityLevel") or raw.get("seniority") or "",
        "salary": raw.get("salary") or raw.get("salaryInfo") or "",
        "employment_type": employment_type,
        "description": raw.get("description") or raw.get("jobDescription") or "",
        "job_url": canonical_job_url(str(job_id)) if source == "linkedin" else url,
    }


def is_relevant_job(
    title: str, description: str = "",
    terms: list[str] | None = None, acronyms: list[str] | None = None,
) -> bool:
    """Keep a job if it mentions any relevance term (substring) or acronym (whole
    word). With no terms and no acronyms configured, every job is relevant."""
    terms = [t.lower() for t in (terms or [])]
    acronyms = {a.lower() for a in (acronyms or [])}
    if not terms and not acronyms:
        return True
    text = f"{title} {description}".lower()
    if any(t in text for t in terms):
        return True
    return bool(set(re.findall(r"[a-z0-9]+", text)) & acronyms)


def is_excluded(title: str, description: str, phrases: list[str] | None) -> bool:
    """True if title/description contains any exclusion phrase (whitespace-flexible,
    case-insensitive, word-bounded at the start)."""
    text = f"{title} {description}"
    for p in phrases or []:
        words = p.split()
        if words and re.search(r"\b" + r"\s+".join(map(re.escape, words)), text, re.IGNORECASE):
            return True
    return False


def seen_keys_from_urls(urls: list[str]) -> set[str]:
    """Everything that identifies an already-logged job: its LinkedIn ID (if any)
    AND the raw URL (so non-LinkedIn jobs like Indeed dedupe too)."""
    keys: set[str] = set()
    for u in urls:
        u = (u or "").strip()
        if not u:
            continue
        keys.add(u)
        jid = extract_linkedin_job_id(u)
        if jid:
            keys.add(jid)
    return keys


def dedupe_jobs(jobs: list[dict[str, Any]], seen: set[str]) -> list[dict[str, Any]]:
    """Drop jobs already in the Sheet and within-batch duplicates."""
    out: list[dict[str, Any]] = []
    batch: set[str] = set()
    for job in jobs:
        keys = {job["job_id"], job["job_url"]}
        if keys & seen or keys & batch:
            continue
        batch |= keys
        out.append(job)
    return out


def format_screening_answers(facts: dict[str, Any]) -> str:
    return "\n".join(f"{k.replace('_', ' ').title()}: {v}" for k, v in facts.items())


def clean_scored_record(rec: dict[str, Any]) -> dict[str, Any]:
    """Validate one scored record from Claude. Bad/missing fields become safe
    defaults (score 0 = 'review manually') rather than crashing the run."""
    try:
        score = int(rec.get("fit_score", 0))
    except (TypeError, ValueError):
        score = 0
    score = max(0, min(10, score))
    return {
        "fit_score": score,
        "matched_requirements": [str(x) for x in (rec.get("matched_requirements") or [])][:8],
        "missing_requirements": [str(x) for x in (rec.get("missing_requirements") or [])][:8],
        "reasoning": str(rec.get("reasoning") or "").strip(),
        "tailored_note": str(rec.get("tailored_note") or "").strip(),
        "why_i_fit": str(rec.get("why_i_fit") or "").strip(),
    }


UNSCORED = {
    "fit_score": 0, "matched_requirements": [], "missing_requirements": [],
    "reasoning": "Not scored — review manually.", "tailored_note": "", "why_i_fit": "",
}


def build_row(job: dict[str, Any], fit: dict[str, Any], screening_block: str) -> list[str]:
    """Sheet row. screening_answers comes straight from the facts file."""
    return [
        datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        job["title"], job["company"], job["location"], job.get("seniority", ""),
        str(job.get("salary", "")), job.get("employment_type", ""), job["job_url"],
        str(fit["fit_score"]),
        " • ".join(fit["matched_requirements"]),
        " • ".join(fit["missing_requirements"]),
        fit["reasoning"], fit["tailored_note"], fit["why_i_fit"],
        screening_block,
        "pending",
    ]


def select_top_fits(
    scored: list[tuple[dict[str, Any], dict[str, Any]]], min_score: int, top_n: int
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    strong = [(j, f) for j, f in scored if f["fit_score"] >= min_score]
    strong.sort(key=lambda pair: pair[1]["fit_score"], reverse=True)
    return strong[:top_n]


def _esc(s: Any) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def email_html(top: list[tuple[dict[str, Any], dict[str, Any]]], min_score: int) -> str:
    items = "".join(
        f'<li><a href="{_esc(j["job_url"])}">{_esc(j["title"])}</a> — {_esc(j["company"])}'
        f'{(" · " + _esc(j["location"])) if j.get("location") else ""} '
        f'<strong>({f["fit_score"]}/10)</strong></li>'
        for j, f in top
    )
    return (
        f"<p>{len(top)} strong job fit(s) today (score &ge; {min_score}/10):</p>"
        f"<ul>{items}</ul>"
        "<p>Open your Sheet for the tailored note + screening answers, then apply.</p>"
    )


# --------------------------------------------------------------------------- #
# I/O
# --------------------------------------------------------------------------- #

def _require_env(name: str) -> str:
    val = os.environ.get(name)
    if not val:
        sys.exit(f"Missing required env var: {name}")
    return val


def load_config() -> dict[str, Any]:
    import yaml
    if not CONFIG_PATH.exists():
        sys.exit("Missing config.yaml.")
    return merge_config(yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")))


def check_config(cfg: dict[str, Any]) -> None:
    missing = find_placeholders(cfg)
    if missing:
        sys.exit("config.yaml still has FILL_ME values: " + ", ".join(missing))
    if not cfg["search"]["keywords"] or not cfg["search"]["locations"]:
        sys.exit("config.yaml needs at least one search.keywords and one search.locations entry.")
    if cfg["boards"]["bayt"] and not cfg["market"]["bayt_country_slug"]:
        sys.exit("boards.bayt is on but market.bayt_country_slug is empty.")


def load_facts() -> dict[str, Any]:
    import yaml
    if not FACTS_PATH.exists():
        sys.exit("Missing facts_about_me.yaml. Copy facts_about_me.example.yaml and fill it in.")
    facts = yaml.safe_load(FACTS_PATH.read_text(encoding="utf-8")) or {}
    missing = find_placeholders(facts)
    if missing:
        sys.exit("facts_about_me.yaml still has FILL_ME values: " + ", ".join(missing)
                 + ". These go into real applications — fill them in first.")
    return facts


def load_profile_summary() -> str:
    if not PROFILE_SUMMARY_PATH.exists():
        sys.exit("Missing profile_summary.txt. Copy profile_summary.example.txt and fill it in "
                 "(or run extract_profile.py on your LinkedIn PDF).")
    text = PROFILE_SUMMARY_PATH.read_text(encoding="utf-8").strip()
    if "FILL_ME" in text:
        sys.exit("profile_summary.txt still contains FILL_ME.")
    return text


def scrape_apify(actor_id: str, run_input: dict[str, Any], token: str) -> list[dict[str, Any]]:
    """Run an Apify actor and return its dataset items. Fails LOUD on error."""
    from apify_client import ApifyClient
    client = ApifyClient(token)
    run = client.actor(actor_id).call(run_input=run_input)
    dataset_id = getattr(run, "default_dataset_id", None) if run else None
    if not dataset_id:
        raise RuntimeError(f"Apify actor {actor_id} returned no dataset (run={run}).")
    return list(client.dataset(dataset_id).iterate_items())


def scrape_all(cfg: dict[str, Any], token: str) -> list[dict[str, Any]]:
    s, b, m = cfg["search"], cfg["boards"], cfg["market"]
    kws, locs = s["keywords"], s["locations"]
    normalized: list[dict[str, Any]] = []

    if b["linkedin"]:
        urls = build_linkedin_search_urls(
            kws, locs, full_time_only=s["full_time_only"], last_hours=s["last_hours"])
        if s["remote_locations"]:
            urls += build_linkedin_search_urls(
                kws, s["remote_locations"], full_time_only=s["full_time_only"],
                last_hours=s["last_hours"], remote=True)
        raw = scrape_apify(APIFY_LINKEDIN_ACTOR, {
            "urls": urls, "count": s["results_per_search"], "scrapeCompany": False,
        }, token)
        print(f"  LinkedIn: {len(raw)} raw records from {len(urls)} search URLs")
        normalized += [n for r in raw if (n := normalize_job(r, "linkedin"))]

    if b["indeed"]:
        raw = []
        for loc in locs:
            raw += scrape_apify(APIFY_INDEED_ACTOR, {
                "position": ", ".join(kws),      # comma = OR on Indeed
                "location": loc,
                "country": m["indeed_country"],
                "maxItemsPerSearch": s["results_per_search"],
                "saveOnlyUniqueItems": True,
            }, token)
        print(f"  Indeed: {len(raw)} raw records from {len(locs)} location run(s)")
        normalized += [n for r in raw if (n := normalize_job(r, "indeed"))]

    if b["google_jobs"]:
        raw = []
        for loc in locs:
            raw += scrape_apify(APIFY_GOOGLE_JOBS_ACTOR, {
                "queries": kws, "location": loc, "country": m["google_country"],
                "maxItems": s["results_per_search"], "datePosted": "past24h",
            }, token)
        print(f"  Google Jobs: {len(raw)} raw records")
        normalized += [n for r in raw if (n := normalize_job(r, "google_jobs"))]

    if b["bayt"]:
        urls = build_bayt_search_urls(kws, m["bayt_country_slug"])
        raw = scrape_apify(APIFY_BAYT_ACTOR, {
            "searchUrls": urls, "maxItems": s["results_per_search"],
            "proxyConfiguration": {"useApifyProxy": True},
        }, token)
        print(f"  Bayt: {len(raw)} raw records from {len(urls)} URL(s)")
        normalized += [n for r in raw if (n := normalize_job(r, "bayt"))]

    return normalized


def open_worksheet(sheet_id: str, sa_json: str, tab: str):
    import gspread
    gc = gspread.service_account_from_dict(json.loads(sa_json))
    sh = gc.open_by_key(sheet_id)
    try:
        ws = sh.worksheet(tab)
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=tab, rows=1000, cols=len(SHEET_COLUMNS))
    if not ws.row_values(1):
        ws.append_row(SHEET_COLUMNS)
    return ws


def get_seen_keys(ws) -> set[str]:
    col = SHEET_COLUMNS.index("job_url") + 1
    return seen_keys_from_urls(ws.col_values(col)[1:])


def _http_post_json(url: str, payload: dict[str, Any], headers: dict[str, str]) -> tuple[int, str]:
    import urllib.request
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), method="POST")
    req.add_header("Content-Type", "application/json")
    for k, v in headers.items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 - fixed https endpoint
        return resp.status, resp.read().decode("utf-8", "replace")


def notify_top_fits(
    scored: list[tuple[dict[str, Any], dict[str, Any]]], cfg: dict[str, Any], *, dry_run: bool
) -> None:
    """Email the day's best fits via Resend. FAIL-SOFT: jobs are already in the Sheet."""
    min_score, top_n = cfg["notify"]["min_score"], cfg["notify"]["top_n"]
    top = select_top_fits(scored, min_score, top_n)
    if not top:
        print(f"No fits >= {min_score}/10 today — skipping email.")
        return
    html = email_html(top, min_score)
    if dry_run:
        print(f"\n--- DRY RUN: email for top {len(top)} fit(s) ---\n{html}")
        return
    key = os.environ.get("RESEND_API_KEY")
    sender = os.environ.get("NOTIFY_EMAIL_FROM")
    recipient = os.environ.get("NOTIFY_EMAIL_TO")
    if not (key and sender and recipient):
        print("Email not configured (RESEND_API_KEY / NOTIFY_EMAIL_FROM / NOTIFY_EMAIL_TO) — skipping.")
        return
    try:
        status, body = _http_post_json(
            "https://api.resend.com/emails",
            {"from": sender, "to": [r.strip() for r in recipient.split(",") if r.strip()],
             "subject": f"{len(top)} strong job fit(s) today", "html": html},
            {"Authorization": f"Bearer {key}"},
        )
        if status >= 300:
            raise RuntimeError(f"Resend returned {status}: {body[:200]}")
        print(f"Email: notified top {len(top)} fit(s).")
    except Exception as exc:  # noqa: BLE001 - fail-soft
        print(f"WARNING: email notification failed ({type(exc).__name__}: {exc}).")


# --------------------------------------------------------------------------- #
# STAGES
# --------------------------------------------------------------------------- #

def cmd_fetch(args: argparse.Namespace) -> None:
    cfg = load_config()
    f = cfg["filters"]
    if args.dry_run:
        print("DRY RUN — using fixtures, no external calls.")
        normalized = [n for r in json.loads(FIXTURES_PATH.read_text(encoding="utf-8"))
                      if (n := normalize_job(r, "linkedin"))]
        seen: set[str] = set()
    else:
        check_config(cfg)
        load_profile_summary()          # fail early, before spending Apify credit
        load_facts()
        token = _require_env("APIFY_API_TOKEN")
        sheet_id = _require_env("SHEET_ID")
        sa_json = _require_env("GOOGLE_SERVICE_ACCOUNT_JSON")
        ws = open_worksheet(sheet_id, sa_json, cfg["run"]["sheet_tab"])
        seen = get_seen_keys(ws)
        print(f"Sheet already has {len(seen)} known job keys.")
        normalized = scrape_all(cfg, token)
    print(f"Normalized {len(normalized)} records.")

    jobs = dedupe_jobs(normalized, seen)
    print(f"{len(jobs)} new jobs after dedupe.")

    kept = [j for j in jobs if not is_excluded(j["title"], j.get("description", ""), f["exclude_phrases"])]
    if len(jobs) - len(kept):
        print(f"Excluded {len(jobs) - len(kept)} job(s) matching exclude_phrases.")
    jobs = kept

    kept = [j for j in jobs if is_relevant_job(
        j["title"], j.get("description", ""), f["relevance_terms"], f["relevance_acronyms"])]
    if len(jobs) - len(kept):
        print(f"Dropped {len(jobs) - len(kept)} job(s) with no relevance signal.")
    jobs = kept

    cap = args.max_jobs if args.max_jobs is not None else cfg["run"]["max_jobs_per_run"]
    if len(jobs) > cap:
        print(f"Capping to {cap} this run (the rest will appear on a later run).")
        jobs = jobs[:cap]

    WORK_DIR.mkdir(exist_ok=True)
    PENDING_PATH.write_text(json.dumps(jobs, indent=2, ensure_ascii=False), encoding="utf-8")
    SCORED_PATH.unlink(missing_ok=True)   # never publish a previous run's scores
    print(f"Wrote {len(jobs)} job(s) to {PENDING_PATH.relative_to(ROOT)}. "
          "Next: score them per SCORING.md -> work/scored.json, then run `publish`.")


def cmd_publish(args: argparse.Namespace) -> None:
    cfg = load_config()
    if not PENDING_PATH.exists():
        sys.exit("No work/pending_jobs.json — run `fetch` first.")
    pending: list[dict[str, Any]] = json.loads(PENDING_PATH.read_text(encoding="utf-8"))

    scores: dict[str, dict[str, Any]] = {}
    if SCORED_PATH.exists():
        for rec in json.loads(SCORED_PATH.read_text(encoding="utf-8")):
            if isinstance(rec, dict) and rec.get("job_id") is not None:
                scores[str(rec["job_id"])] = clean_scored_record(rec)
    elif not args.dry_run:
        sys.exit("No work/scored.json — score the pending jobs first (see SCORING.md).")

    scored: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for job in pending:
        if job["job_id"] in scores:
            fit = scores[job["job_id"]]
        elif args.dry_run:
            fit = {**UNSCORED, "fit_score": 7, "reasoning": "[dry-run stub score]"}
        else:
            fit = dict(UNSCORED)
        scored.append((job, fit))
    unscored = sum(1 for j, _ in scored if j["job_id"] not in scores)
    if unscored and not args.dry_run:
        print(f"WARNING: {unscored} job(s) had no score and are logged as 'Not scored'.")

    if args.dry_run:
        screening = "[dry-run] screening answers from facts_about_me.yaml"
        rows = [build_row(j, f, screening) for j, f in scored]
        print("\n--- DRY RUN: rows that WOULD be appended ---")
        for r in rows:
            print(dict(zip(SHEET_COLUMNS, r)))
        notify_top_fits(scored, cfg, dry_run=True)
        return

    screening = format_screening_answers(load_facts())
    ws = open_worksheet(_require_env("SHEET_ID"), _require_env("GOOGLE_SERVICE_ACCOUNT_JSON"),
                        cfg["run"]["sheet_tab"])
    seen = get_seen_keys(ws)       # re-check so a repeated publish can't duplicate rows
    fresh = [(j, f) for j, f in scored if not ({j["job_id"], j["job_url"]} & seen)]
    if len(fresh) != len(scored):
        print(f"Skipping {len(scored) - len(fresh)} job(s) already in the Sheet.")
    if fresh:
        ws.append_rows([build_row(j, f, screening) for j, f in fresh], value_input_option="RAW")
        print(f"Appended {len(fresh)} row(s). Open the Sheet, sort by fit_score, review, apply.")
    else:
        print("No new jobs to append.")
    notify_top_fits(fresh, cfg, dry_run=False)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_fetch = sub.add_parser("fetch", help="scrape + dedupe + filter -> work/pending_jobs.json")
    p_fetch.add_argument("--dry-run", action="store_true")
    p_fetch.add_argument("--max-jobs", type=int, default=None, help="override run.max_jobs_per_run")
    p_fetch.set_defaults(func=cmd_fetch)
    p_pub = sub.add_parser("publish", help="work/scored.json -> Sheet rows + email")
    p_pub.add_argument("--dry-run", action="store_true")
    p_pub.set_defaults(func=cmd_publish)
    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
