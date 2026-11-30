"""Fetch Google Jobs through the Apify Actor used by the daily workflow."""

import os

import requests


GOOGLE_JOB_LIMIT = 60
GOOGLE_RUN_CHARGE_USD = "0.15"  # One $0.03 search plus 60 jobs at $0.002 each.
GOOGLE_JOBS_API = (
    "https://api.apify.com/v2/actors/automationnation~google-jobs-scraper"
    "/run-sync-get-dataset-items"
)


def fetch_google_jobs(config):
    token = os.getenv("APIFY_TOKEN")
    if not token:
        raise RuntimeError("APIFY_TOKEN is missing")

    response = requests.post(
        GOOGLE_JOBS_API,
        headers={"Authorization": f"Bearer {token}"},
        params={"maxTotalChargeUsd": GOOGLE_RUN_CHARGE_USD, "timeout": 240},
        json={
            "country": "us",
            "queries": [config["google_search_term"]],
            "maxJobsPerQuery": GOOGLE_JOB_LIMIT,
            "postedWithinHours": config.get("hours_old", 30 * 24),
        },
        timeout=(10, 270),
    )
    response.raise_for_status()
    jobs = response.json()
    if not isinstance(jobs, list):
        raise ValueError("Apify's Google Jobs response was not a list")

    records = []
    for job in jobs[:GOOGLE_JOB_LIMIT]:
        if not isinstance(job, dict):
            raise ValueError("Apify returned an invalid Google Jobs record")
        url = job.get("applyUrl") or job.get("jobUrl")
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            continue
        records.append({
            "id": job.get("googleJobId"),
            "site": "google",
            "job_url": url,
            "title": job.get("title"),
            "company": job.get("companyName"),
            "location": job.get("location"),
            "date_posted": job.get("postedAt"),
            "description": job.get("description"),
        })
    return records
