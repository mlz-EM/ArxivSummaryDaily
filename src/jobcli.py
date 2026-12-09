"""Command-line workflow for isolated JobSpy scans and summarization."""

import argparse
import fcntl
import json
import os
import re
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List

from jobspy import scrape_jobs

from config.settings import JOB_CONFIG, LLM_CONFIG, OUTPUT_DIR
from .apify_jobs import fetch_google_jobs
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
        choices=("google", "other"),
        required=True,
        help="Google alone, or every configured non-Google provider",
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


def _write_pending_jobs(path: Path, jobs: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_name(f".{path.name}.tmp")
    payload = {"schemaVersion": PENDING_SCHEMA_VERSION, "jobs": jobs}
    with temporary_path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    os.replace(temporary_path, path)


def _merge_pending_jobs(
    existing: List[Dict[str, Any]], incoming: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    merged = {_job_key(job): job for job in existing}
    for job in incoming:
        merged[_job_key(job)] = job
    return list(merged.values())


@contextmanager
def _pending_lock(path: Path):
    """Serialize queue updates: the non-Google scan may run beside other steps."""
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


def _config_for_source(source: str) -> Dict[str, Any]:
    config = dict(JOB_CONFIG)
    configured_sites = config.get("site_name", [])
    if isinstance(configured_sites, str):
        configured_sites = [configured_sites]

    if source == "google":
        selected_sites = [site for site in configured_sites if str(site).lower() == "google"]
    else:
        selected_sites = [site for site in configured_sites if str(site).lower() != "google"]
        config.pop("google_search_term", None)

    if not selected_sites:
        raise ValueError(f"No JobSpy providers are configured for source group: {source}")
    config["site_name"] = selected_sites
    return config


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
    records, errors = _jobspy_results(config)
    yield records, errors

    for delay in LINKEDIN_COOLDOWNS_SECONDS:
        if not re.search(r"\b429\b", errors.get("linkedin", "")):
            break

        print(f"LinkedIn returned HTTP 429. Retrying LinkedIn in {delay // 60} minutes.")
        time.sleep(delay)
        records, retry_errors = _jobspy_results({**config, "site_name": ["linkedin"]})
        errors.pop("linkedin", None)
        errors.update(retry_errors)
        yield records, errors


def scan(output_dir: str, source: str) -> int:
    """Scrape one provider group and append its records to the shared queue."""
    try:
        config = _config_for_source(source)
        path = _pending_path(output_dir)
        pending = _load_pending_jobs(path)
        incoming = []
        if source == "google":
            batches = [(fetch_google_jobs(config), {})]
        else:
            batches = _scan_jobspy(config)
        for records, errors in batches:
            incoming = _merge_pending_jobs(incoming, records)
            pending = _append_pending_jobs(path, records)
    except Exception as exc:
        print(f"::warning::JobSpy {source} scan failed; its existing queue was retained: {exc}")
        return 0

    counts = Counter(job.get("site") for job in incoming)
    for site in config["site_name"]:
        name = str(site).lower()
        if name in errors:
            print(
                f"::warning::JobSpy {name} scan incomplete (result count {counts[name]}). "
                "See the provider error above."
            )
        else:
            print(f"JobSpy {name} result count was {counts[name]}.")

    print(
        f"JobSpy {source} scan fetched {len(incoming)} jobs; "
        f"{len(pending)} total records are queued."
    )
    return 0


def summarize(output_dir: str) -> int:
    """Summarize the shared Google and non-Google pending queue."""
    path = _pending_path(output_dir)
    if not path.exists():
        print("No JobSpy pending queue was produced; leaving the existing feed unchanged.")
        return 0

    try:
        jobs = _load_pending_jobs(path)
        output_file = os.path.join(output_dir, "jobsDaily.json")
        job_summarizer = JobSummarizer(LLM_CONFIG["api_key"], LLM_CONFIG.get("model"))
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

    # Preserve the original one-command experience while isolating Google from
    # the other providers internally.
    scan(args.output_dir, "other")
    scan(args.output_dir, "google")
    return summarize(args.output_dir)


if __name__ == "__main__":
    raise SystemExit(main())
