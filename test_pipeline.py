"""Unit tests for the pure functions in jobhunt.py (no network, no I/O). Run: pytest -q"""
import json
import subprocess
import sys
from pathlib import Path

import jobhunt as jh

ROOT = Path(__file__).resolve().parent


def _job(jid, url=None):
    return {"job_id": str(jid), "job_url": url or f"https://x.test/{jid}", "title": "T",
            "company": "C", "location": "L"}


# --- URL builders ----------------------------------------------------------- #

def test_linkedin_url_params():
    (u,) = jh.build_linkedin_search_urls(["Product Manager"], ["Dubai, UAE"])
    assert "keywords=%22Product+Manager%22" in u
    assert "f_JT=F" in u and "f_TPR=r86400" in u and "f_WT" not in u


def test_linkedin_urls_cross_product_remote_and_toggles():
    urls = jh.build_linkedin_search_urls(["A", "B"], ["X", "Y"], remote=True,
                                         full_time_only=False, last_hours=0, exact_phrase=False)
    assert len(urls) == 4
    assert all("f_WT=2" in u and "f_JT" not in u and "f_TPR" not in u for u in urls)
    assert "keywords=A" in urls[0]


def test_bayt_urls():
    (u,) = jh.build_bayt_search_urls(["AI Product  Manager!"], "uae")
    assert u == "https://www.bayt.com/en/uae/jobs/ai-product-manager-jobs/"


# --- IDs / dedupe ----------------------------------------------------------- #

def test_extract_linkedin_id_forms():
    assert jh.extract_linkedin_job_id("https://www.linkedin.com/jobs/view/some-title-at-co-3692563200?refId=1") == "3692563200"
    assert jh.extract_linkedin_job_id("https://www.linkedin.com/jobs/view/4419251423/") == "4419251423"
    assert jh.extract_linkedin_job_id("https://x/?currentJobId=4419251423&a=b") == "4419251423"
    assert jh.extract_linkedin_job_id("garbage") is None
    assert jh.extract_linkedin_job_id("") is None


def test_dedupe_against_sheet_and_within_batch():
    seen = jh.seen_keys_from_urls(["https://www.linkedin.com/jobs/view/4419251423/"])
    jobs = [_job("4419251423"), _job("1"), _job("1"), _job("2")]
    assert [j["job_id"] for j in jh.dedupe_jobs(jobs, seen)] == ["1", "2"]


def test_non_linkedin_jobs_dedupe_by_url():
    """Regression: Indeed (non-LinkedIn) URLs used to be re-added every day."""
    seen = jh.seen_keys_from_urls(["https://sa.indeed.com/viewjob?jk=abc"])
    jobs = [_job("abc", "https://sa.indeed.com/viewjob?jk=abc"), _job("def", "https://sa.indeed.com/viewjob?jk=def")]
    assert [j["job_id"] for j in jh.dedupe_jobs(jobs, seen)] == ["def"]


def test_normalize_linkedin_and_indeed():
    li = jh.normalize_job({"link": "https://www.linkedin.com/jobs/view/slug-4419251423?x=1",
                           "title": "PM", "companyName": "Acme"}, "linkedin")
    assert li["job_id"] == "4419251423"
    assert li["job_url"] == "https://www.linkedin.com/jobs/view/4419251423/"
    ind = jh.normalize_job({"id": "ab1", "url": "https://i/x", "positionName": "Dev",
                            "jobType": ["Full-time", "Remote"]}, "indeed")
    assert ind["title"] == "Dev" and ind["employment_type"] == "Full-time, Remote"
    assert jh.normalize_job({"title": "no id"}, "linkedin") is None


# --- filters ---------------------------------------------------------------- #

def test_relevance_disabled_when_unconfigured():
    assert jh.is_relevant_job("Anything at all")


def test_relevance_terms_and_whole_word_acronyms():
    terms, acr = ["product manager"], ["ai"]
    assert jh.is_relevant_job("Senior Product Manager", "", terms, acr)
    assert jh.is_relevant_job("Data & AI Architect", "", terms, acr)
    assert jh.is_relevant_job("Solution Architect", "build generative AI systems", terms, acr)
    assert not jh.is_relevant_job("Email Support Technician", "", terms, acr)   # "ai" only a substring
    assert not jh.is_relevant_job("Warehouse Operator", "", terms, acr)


def test_exclude_phrases():
    ph = ["saudi national", "security clearance"]
    assert jh.is_excluded("Analyst - Saudi   National", "", ph)
    assert jh.is_excluded("Analyst", "Requires SECURITY CLEARANCE.", ph)
    assert not jh.is_excluded("Analyst", "Open to all", ph)
    assert not jh.is_excluded("Analyst", "anything", [])


# --- config / placeholders -------------------------------------------------- #

def test_find_placeholders_paths():
    cfg = {"search": {"keywords": ["ok", "FILL_ME role"]}, "market": {"indeed_country": "FILL_ME"}}
    assert set(jh.find_placeholders(cfg)) == {"search.keywords[1]", "market.indeed_country"}
    assert jh.find_placeholders({"a": "fine"}) == []


def test_merge_config_overlays_defaults():
    cfg = jh.merge_config({"search": {"keywords": ["x"]}, "notify": {"min_score": 8}})
    assert cfg["search"]["keywords"] == ["x"] and cfg["search"]["last_hours"] == 24
    assert cfg["notify"] == {"min_score": 8, "top_n": 3}
    assert jh.DEFAULT_CONFIG["notify"]["min_score"] == 7   # defaults not mutated


# --- scoring records / rows / notify ---------------------------------------- #

def test_clean_scored_record_clamps_and_defaults():
    r = jh.clean_scored_record({"fit_score": "15", "matched_requirements": ["a"] * 20})
    assert r["fit_score"] == 10 and len(r["matched_requirements"]) == 8 and r["reasoning"] == ""
    assert jh.clean_scored_record({"fit_score": "n/a"})["fit_score"] == 0
    assert jh.clean_scored_record({"fit_score": -3})["fit_score"] == 0


def test_build_row_matches_columns_and_uses_verbatim_screening():
    fit = jh.clean_scored_record({"fit_score": 8, "matched_requirements": ["a", "b"], "reasoning": "r"})
    row = jh.build_row(_job("1"), fit, "Notice Period: 30 days")
    assert len(row) == len(jh.SHEET_COLUMNS)
    assert row[jh.SHEET_COLUMNS.index("screening_answers")] == "Notice Period: 30 days"
    assert row[jh.SHEET_COLUMNS.index("matched_requirements")] == "a • b"
    assert row[-1] == "pending"


def test_select_top_fits_threshold_order_cap():
    scored = [(_job(i), {"fit_score": s}) for i, s in enumerate([9, 5, 8, 7, 10])]
    top = jh.select_top_fits(scored, min_score=7, top_n=3)
    assert [f["fit_score"] for _, f in top] == [10, 9, 8]
    assert jh.select_top_fits(scored, 11, 3) == []


def test_email_html_escapes_job_text():
    html = jh.email_html([({"job_url": "https://x/1", "title": "<b>PM</b>", "company": "A&B",
                           "location": ""}, {"fit_score": 8})], 7)
    assert "<b>PM</b>" not in html and "&lt;b&gt;PM&lt;/b&gt;" in html and "A&amp;B" in html


def test_format_screening_answers():
    assert jh.format_screening_answers({"notice_period": "30 days"}) == "Notice Period: 30 days"


# --- end-to-end dry run (fixtures only) ------------------------------------- #

def test_dry_run_fetch_then_publish(tmp_path):
    for cmd in (["fetch", "--dry-run"], ["publish", "--dry-run"]):
        out = subprocess.run([sys.executable, str(ROOT / "jobhunt.py"), *cmd],
                             capture_output=True, text=True, cwd=ROOT)
        assert out.returncode == 0, out.stderr
    pending = json.loads((ROOT / "work" / "pending_jobs.json").read_text())
    assert pending and "rows that WOULD be appended" in out.stdout
