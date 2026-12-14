"""Command-line workflow for isolated JobSpy scans and summarization."""

import argparse
import fcntl
import json
import os
import re
import time
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List

from jobspy import scrape_jobs

from config.settings import JOB_CONFIG, LLM_CONFIG, OUTPUT_DIR
from .apify_jobs import ACTORS, DAILY_USD, ScanBudget, error_message, higheredjobs_batches, linkedin_batches
from .feed_utils import EASTERN_TIME, canonical_job_url, date_sort_key
from .job_summarizer import JobSummarizer


PENDING_FILENAME = "jobSpyJobsPending.json"
PENDING_SCHEMA_VERSION = 1
LINKEDIN_COOLDOWNS_SECONDS = (300, 600, 900)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="JobSpy job summary generator")
    parser.add_argument("--output-dir", default=OUTPUT_DIR, help="output directory")
    subparsers = parser.add_subparsers(dest="command")

    scan_parser = subparsers.add_parser("scan", help="scrape one isolated provider group")
    scan_parser.add_argument(
        "--source",
        choices=("jobspy", *ACTORS),
        required=True,
        help="Run JobSpy, or run the daily paid scans in order (higheredjobs then linkedin)",
    )
    subparsers.add_parser("summarize", help="summarize all queued JobSpy records")
    return parser


def _pending_path(output_dir: str) -> Path:
    return Path(output_dir) / PENDING_FILENAME


def _load_pending_jobs(path: Path) -> List[Dict[str, Any]]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError:
        return []

    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    if not isinstance(jobs, list):
        raise ValueError(f"JobSpy pending queue must contain a jobs array: {path}")
    return [job for job in jobs if isinstance(job, dict)]


def _job_key(job: Dict[str, Any]) -> str:
    for field in ("job_url", "id"):
        value = job.get(field)
        if value is not None and str(value).strip():
            return f"{field}:{value}"
    return json.dumps(job, sort_keys=True, ensure_ascii=False)


def _write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_name(f".{path.name}.tmp")
    with temporary_path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    os.replace(temporary_path, path)


def _write_pending_jobs(path: Path, jobs: List[Dict[str, Any]]) -> None:
    _write_json(path, {"schemaVersion": PENDING_SCHEMA_VERSION, "jobs": jobs})


def _merge_pending_jobs(
    existing: List[Dict[str, Any]], incoming: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    merged = {}
    for job in existing + incoming:
        if job.get("job_url"):
            job = {**job, "job_url": canonical_job_url(job["job_url"])}
        key = _job_key(job)
        previous = merged.get(key)
        if previous and job.get("site") in ("linkedin", "higheredjobs"):
            # Parallel sources can finish in either order. Keep the richer text.
            if len(previous.get("description") or "") > len(job.get("description") or ""):
                job, previous = previous, job
            job = {**previous, **{k: v for k, v in job.items() if v is not None and v != ""}}
        merged[key] = job
    return list(merged.values())


@contextmanager
def _pending_lock(path: Path):
    """Serialize queue and budget updates while JobSpy runs in the background."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(f".{path.name}.lock").open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _append_pending_jobs(path: Path, records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Merge records into the queue as it is on disk now, not as first loaded."""
    with _pending_lock(path):
        pending = _merge_pending_jobs(_load_pending_jobs(path), records)
        _write_pending_jobs(path, pending)
    return pending


def _paid_batches(path: Path, source: str):
    actor = ACTORS[source]
    if not os.getenv(actor.token_name, "").strip():
        print(f"::warning::{actor.token_name} is missing. Skipping {source}.")
        return

    today = datetime.now(EASTERN_TIME).date()
    ledger = path.with_name("apifyDaily.json")
    with _pending_lock(path):
        state = json.loads(ledger.read_text(encoding="utf-8")) if ledger.exists() else {}
        if not state or date.fromisoformat(state["date"]) < today:
            state = {"date": today.isoformat()}
        if state["date"] != today.isoformat() or source in state:
            print(f"Skipping {source}. An attempt is already reserved for {state['date']}.")
            return
        available = DAILY_USD - sum(Decimal(state.get(name, "0")) for name in ACTORS)
        if not 0 < available <= DAILY_USD:
            print(f"::warning::No daily Apify funds available for {source}.")
            return
        # Hold the full remainder until this scan finishes. An interrupted
        # process cannot leave its allocation available for another scan.
        state[source] = str(available)
        _write_json(ledger, state)

    budget = ScanBudget(actor, available)
    try:
        if source == "higheredjobs":
            batches = higheredjobs_batches(budget, today)
        else:
            batches = linkedin_batches(budget, today, JOB_CONFIG["search_term"])
        for records in batches:
            yield records, {}
    finally:
        with _pending_lock(path):
            state = json.loads(ledger.read_text(encoding="utf-8"))
            if state["date"] == today.isoformat():
                state[source] = str(budget.spent)
                _write_json(ledger, state)
        print(f"Apify {source} accounted for ${budget.spent:.5f}. "
              f"${available - budget.spent:.5f} remains today.")


def _records_from_dataframe(jobs: Any) -> List[Dict[str, Any]]:
    if jobs is None or jobs.empty:
        return []
    ordered = jobs.sort_values(by="date_posted", ascending=False)
    return json.loads(ordered.to_json(orient="records", date_format="iso"))


def _jobspy_results(config):
    jobs = scrape_jobs(**config)
    errors = dict(getattr(jobs, "attrs", {}).get("errors", {}))
    return _records_from_dataframe(jobs), errors


def _scan_jobspy(config):
    """Request the past day first. Share one cooldown schedule across both windows."""
    delays = iter(LINKEDIN_COOLDOWNS_SECONDS)
    errors = {}
    counts = Counter()
    for hours in (24, config["hours_old"]):
        sites = [site for site in config["site_name"]
                 if site not in errors and counts[site] < config["results_wanted"]]
        while sites:
            records, issues = _jobspy_results({**config, "site_name": sites, "hours_old": hours})
            counts.update(job.get("site") for job in records)
            for site in sites:
                errors.pop(site, None)
            errors.update(issues)
            yield records, errors

            if "linkedin" not in sites or not re.search(r"\b429\b", errors.get("linkedin", "")):
                break
            delay = next(delays, None)
            if delay is None:
                break
            print(f"LinkedIn returned HTTP 429. Retrying LinkedIn in {delay // 60} minutes.")
            time.sleep(delay)
            sites = ["linkedin"]


def scan(output_dir: str, source: str) -> int:
    """Scrape one provider group and append its records to the shared queue."""
    provider = "JobSpy" if source == "jobspy" else "Apify"
    try:
        path = _pending_path(output_dir)
        pending = _load_pending_jobs(path)
        incoming = []
        errors = {}
        if source == "jobspy":
            sites = JOB_CONFIG["site_name"]
            batches = _scan_jobspy(JOB_CONFIG)
        else:
            sites = [source]
            batches = _paid_batches(path, source)
        for records, errors in batches:
            incoming = _merge_pending_jobs(incoming, records)
            pending = _append_pending_jobs(path, records)
    except Exception as exc:
        reason = error_message(exc) if source in ACTORS else str(exc)
        print(f"::warning::{provider} {source} scan failed. Existing queue retained. {reason}")
        return 0

    counts = Counter(job.get("site") for job in incoming)
    for site in sites:
        name = str(site).lower()
        if name in errors:
            print(
                f"::warning::JobSpy {name} scan incomplete (result count {counts[name]}). "
                "See the provider error above."
            )
        else:
            print(f"{provider} {name} result count was {counts[name]}.")

    print(
        f"{provider} scan fetched {len(incoming)} jobs. "
        f"{len(pending)} total records are queued."
    )
    return 0


def summarize(output_dir: str) -> int:
    """Summarize the shared pending queue, newest postings first."""
    path = _pending_path(output_dir)
    if not path.exists():
        print("No JobSpy pending queue was produced; leaving the existing feed unchanged.")
        return 0

    try:
        jobs = _merge_pending_jobs([], _load_pending_jobs(path))
        jobs.sort(key=lambda job: date_sort_key(job, "date_posted"), reverse=True)
        output_file = os.path.join(output_dir, "jobsDaily.json")
        job_summarizer = JobSummarizer(LLM_CONFIG["api_key"], LLM_CONFIG.get("model"), canonical_job_url)
        success = job_summarizer.summarize_jobs(jobs, output_file)
    except Exception as exc:
        print(f"Error generating JobSpy summary: {exc}")
        return 1

    if not success:
        completed_urls = getattr(job_summarizer, "completed_urls", set())
        remaining = [job for job in jobs if job_summarizer._to_https_url(job.get("job_url", "")) not in completed_urls]
        _write_pending_jobs(path, remaining)
        print(f"::warning::JobSpy summary incomplete; {len(remaining)} records remain queued.")
        return 1

    path.unlink()
    print(f"JSON feed generated and saved to: {output_file}")
    print("JobSpy summary generated successfully; pending queue cleared.")
    return 0


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)
    command = getattr(args, "command", None)
    if command == "scan":
        return scan(args.output_dir, args.source)
    if command == "summarize":
        return summarize(args.output_dir)

    for source in ("jobspy", "higheredjobs", "linkedin"):
        scan(args.output_dir, source)
    return summarize(args.output_dir)


if __name__ == "__main__":
    raise SystemExit(main())
