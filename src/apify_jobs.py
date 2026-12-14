"""Daily, metered faculty searches for the shared job queue."""

import os
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_DOWN

import requests

from .feed_utils import canonical_job_url, higheredjobs_code, normalize_date


API = "https://api.apify.com/v2"
DAILY_USD = (Decimal("5") / 31).quantize(Decimal("0.00001"), rounding=ROUND_DOWN)
START_USD = Decimal("0.00005")  # One start event for at most 1 GB.
HIGHEREDJOBS_SUBJECTS = (
    "materials science", "materials engineering", "chemical engineering", "physics", "chemistry",
)
PER_SUBJECT = 15
HIGHEREDJOBS_LIMIT = PER_SUBJECT * len(HIGHEREDJOBS_SUBJECTS)
WINDOWS = (1, 7)


@dataclass(frozen=True)
class Actor:
    name: str
    token_name: str
    row_usd: Decimal
    memory_mb: int

    @property
    def url(self):
        return f"{API}/actors/{self.name}"


HIGHEREDJOBS = Actor(
    "getascraper~higheredjobs-com-scraper", "HIGHEREDJOBS_APIFY_TOKEN", Decimal("0.00149"), 512
)
LINKEDIN = Actor(
    "webdatatools~linkedin-jobs-scraper", "LINKEDIN_APIFY_TOKEN", Decimal("0.00025"), 256
)
ACTORS = {"higheredjobs": HIGHEREDJOBS, "linkedin": LINKEDIN}


def error_message(exc):
    # Apify run and dataset URLs can grant access to anyone reading the logs.
    if isinstance(exc, requests.RequestException):
        if exc.response is not None:
            return f"HTTP {exc.response.status_code}"
        return type(exc).__name__
    return str(exc)


def _prices_verified(actor, current):
    """Check the rates locked for this particular run, including platform fees."""
    try:
        if current["pricingModel"] != "PAY_PER_EVENT" or current.get("isPPEPlatformUsagePaidByUser"):
            return False
        events = current["pricingPerEvent"]["actorChargeEvents"]
        rates = {}
        for key, event in events.items():
            usd = event.get("eventPriceUsd")
            if usd is None:
                usd = event["eventTieredPricingUsd"]["FREE"]["tieredEventPriceUsd"]
            rates[key] = Decimal(str(usd))
        return rates == {"apify-actor-start": START_USD, "apify-default-dataset-item": actor.row_usd}
    except (KeyError, TypeError, AttributeError, ArithmeticError):
        return False


def _read_dataset(response, headers, timeout):
    """Wait on the original run ID, including runs longer than the sync API allows."""
    for _ in range(timeout // 60 + 2):
        response.raise_for_status()
        data = response.json()
        run = data.get("data") if isinstance(data, dict) else None
        if not isinstance(run, dict) or not run.get("id"):
            raise ValueError("Invalid Apify run response")
        if run.get("status") in {"SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"}:
            break
        response = requests.get(
            f"{API}/actor-runs/{run['id']}", params={"waitForFinish": 60},
            headers=headers, allow_redirects=False, timeout=(10, 75),
        )
    else:
        raise requests.Timeout("Apify run did not finish within the polling limit")
    if not run.get("defaultDatasetId"):
        raise ValueError("Apify run has no dataset")
    dataset = requests.get(
        f"{API}/datasets/{run['defaultDatasetId']}/items",
        headers=headers, allow_redirects=False, timeout=(10, 60),
    )
    dataset.raise_for_status()
    return run, dataset


@dataclass
class ScanBudget:
    actor: Actor
    available: Decimal
    spent: Decimal = Decimal(0)

    def capacity(self):
        return max(0, int((self.available - self.spent - START_USD) // self.actor.row_usd))

    def run(self, limit, payload):
        """Reserve the full request before POST. A timeout never releases funds."""
        if not 0 < limit <= self.capacity():
            raise ValueError("Requested more rows than the remaining Apify budget allows")
        token = os.environ[self.actor.token_name].strip()
        cap = START_USD + limit * self.actor.row_usd
        self.spent += cap
        headers = {"Authorization": f"Bearer {token}"}
        timeout = 900 if self.actor == LINKEDIN else 240
        response = requests.post(
            self.actor.url + "/runs",
            headers=headers,
            params={"maxTotalChargeUsd": str(cap), "timeout": timeout, "restartOnError": "false",
                    "memory": self.actor.memory_mb, "waitForFinish": 60},
            json=payload,
            allow_redirects=False,
            timeout=(10, 75),
        )
        run, dataset = _read_dataset(response, headers, timeout)
        rows = dataset.json()
        if not isinstance(rows, list):
            raise ValueError("Expected a list of job records from Apify")
        total = int(dataset.headers.get("X-Apify-Pagination-Total", len(rows)))
        if (run["status"] != "SUCCEEDED" or total != len(rows)
                or not _prices_verified(self.actor, run.get("pricingInfo"))):
            print(f"::warning::{self.actor.name} run {run['status']}. Incomplete data or unverified "
                  "rates. Keeping any saved jobs and reserving the full request cap.")
            return rows[:limit], limit, False

        # Immediate usage figures can be preliminary. Count at least every raw
        # dataset item, including rejected and duplicate jobs.
        counts = run.get("chargedEventCounts") or {}
        charged = min(limit, max(len(rows), counts.get("apify-default-dataset-item", 0)))
        estimate = START_USD + charged * self.actor.row_usd
        reported = Decimal(str(run.get("usageTotalUsd") or 0))
        self.spent -= cap - min(cap, max(estimate, reported))
        return rows[:limit], charged, True


def _posting_date(raw, today):
    posted = date.fromisoformat(normalize_date(raw))
    if 0 <= (today - posted).days <= WINDOWS[-1]:
        return posted.isoformat()
    return None


def _higheredjobs_record(job, today):
    if not isinstance(job, dict) or job.get("status") == "FAILED" or job.get("errorCode"):
        raise ValueError("failed or invalid result")
    if job.get("event") in ("EXPIRED", "UNCHANGED"):
        return None
    code = str(job.get("job_id") or "").strip()
    if not code.isdecimal():
        code = higheredjobs_code(job.get("url")) or higheredjobs_code(job.get("sourceUrl"))
    if not code or not job.get("title"):
        raise ValueError("missing JobCode or title")

    posted = _posting_date(job.get("post_date"), today)
    expires = normalize_date(job.get("expiry_date"))
    if not posted or (expires and expires < today.isoformat()):
        return None
    return {
        "id": code,
        "site": "higheredjobs",
        "job_url": f"https://www.higheredjobs.com/faculty/details.cfm?JobCode={code}",
        "title": job["title"],
        "company": job.get("organization"),
        "location": ", ".join(str(job[key]) for key in ("city", "state", "country") if job.get(key)),
        "date_posted": posted,
        "description": job.get("description_text") or job.get("department") or "",
    }


def _linkedin_record(job, today):
    if not isinstance(job, dict):
        raise ValueError("invalid result")
    if job.get("jobStatus") in ("closed", "removed") or job.get("isNew") is False:
        return None
    job_id = str(job.get("jobId") or "").strip()
    if not job_id.isdecimal():
        url = canonical_job_url(job.get("url"))
        prefix = "https://www.linkedin.com/jobs/view/"
        job_id = url[len(prefix):] if url.startswith(prefix) else ""
    if not job_id.isdecimal() or not job.get("title"):
        raise ValueError("missing LinkedIn ID or title")
    posted = _posting_date(job.get("postedAt"), today)
    if not posted:
        return None
    return {
        "id": f"li-{job_id}",
        "site": "linkedin",
        "job_url": f"https://www.linkedin.com/jobs/view/{job_id}",
        "title": job["title"],
        "company": job.get("company"),
        "location": job.get("location"),
        "date_posted": posted,
        "description": job.get("description") or "",
    }


def _records(rows, mapper, today, label):
    records = []
    for row in rows:
        try:
            record = mapper(row, today)
        except ValueError as exc:
            print(f"::warning::{label} skipped a result: {exc}")
            continue
        if record:
            records.append(record)
    return records


def _shares(subjects, used, remaining):
    """Fill the least-served disciplines first, splitting ties evenly."""
    shares = dict.fromkeys(subjects, 0)
    for _ in range(remaining):
        subject = min(subjects, key=lambda s: used[s] + shares[s])
        shares[subject] += 1
    return shares


def higheredjobs_batches(budget, today):
    """Give each subject 15 fresh slots, then pool spare slots before widening."""
    used = dict.fromkeys(HIGHEREDJOBS_SUBJECTS, 0)
    failed = set()
    for days in WINDOWS:
        active = [s for s in HIGHEREDJOBS_SUBJECTS if s not in failed]
        while active:
            remaining = min(HIGHEREDJOBS_LIMIT - sum(used.values()), budget.capacity())
            if remaining <= 0:
                return
            shares = _shares(active, used, remaining)
            # Only subjects that filled their share can use more in this window.
            # Each round either exhausts the pool or removes at least one subject.
            for subject, share in shares.items():
                limit = min(share, budget.capacity())
                if not limit:
                    continue
                try:
                    rows, charged, complete = budget.run(limit, {
                        "keyword": subject, "category": "1", "dateWithinDays": days,
                        "includeDescription": True, "onlyNewSinceLastRun": True,
                        "monitorScope": "faculty-" + subject.replace(" ", "-"),
                        "maxItems": limit,
                    })
                except (requests.RequestException, ValueError) as exc:
                    if (isinstance(exc, requests.HTTPError) and exc.response is not None
                            and exc.response.status_code in (401, 402, 403)):
                        raise
                    print(f"::warning::HigherEdJobs search failed for {subject}: {error_message(exc)}")
                    used[subject] += limit
                    failed.add(subject)
                    active.remove(subject)
                    continue
                used[subject] += charged
                records = _records(rows, _higheredjobs_record, today, f"HigherEdJobs {subject}")
                if not complete:
                    failed.add(subject)
                if not complete or len(rows) < limit or not records:
                    active.remove(subject)
                print(f"HigherEdJobs {subject}, {days}d: {len(rows)}/{limit} rows.")
                yield records


def linkedin_batches(budget, today, keywords):
    """Spend only the daily remainder, checking the past day before the week."""
    for days, window in zip(WINDOWS, ("past24h", "pastWeek")):
        limit = budget.capacity()
        if not limit:
            return
        rows, _, complete = budget.run(limit, {
            "keywords": keywords, "location": "United States", "datePosted": window,
            "maxJobs": limit, "includeDescription": True, "onlyNewJobs": True,
            "monitorStoreName": "faculty-linkedin", "checkClosedJobs": False,
        })
        print(f"LinkedIn Apify, {days}d: {len(rows)}/{limit} rows.")
        yield _records(rows, _linkedin_record, today, "LinkedIn")
        if not complete or len(rows) >= limit:
            return
