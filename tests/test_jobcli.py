"""Tests for the JobSpy command-line boundary."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

import pandas as pd
import requests

from src import apify_jobs, jobcli
from src.feed_utils import EASTERN_TIME


class TestJobCli(unittest.TestCase):
    def setUp(self):
        for patch in [
            mock.patch.dict("os.environ", {"HIGHEREDJOBS_APIFY_TOKEN": "he", "LINKEDIN_APIFY_TOKEN": "li"}),
            mock.patch("src.apify_jobs._prices_verified", return_value=True),
            mock.patch("src.apify_jobs._read_dataset", side_effect=lambda r, *_: ({"status": "SUCCEEDED"}, r)),
        ]:
            patch.start()
            self.addCleanup(patch.stop)

    def test_provider_failure_exits_successfully_without_touching_feed(self):
        with tempfile.TemporaryDirectory() as directory:
            feed = Path(directory) / "jobsDaily.json"
            original = '{"header": {"generatedAt": "existing"}, "items": []}\n'
            feed.write_text(original, encoding="utf-8")
            with mock.patch.object(jobcli, "scrape_jobs", side_effect=RuntimeError("HTTP 429")), \
                    mock.patch.object(jobcli, "JobSummarizer") as summarizer, mock.patch("builtins.print") as log:
                result = jobcli.main(["--output-dir", directory, "scan", "--source", "jobspy"])
            self.assertEqual(result, 0)
            self.assertEqual(feed.read_text(encoding="utf-8"), original)
            summarizer.assert_not_called()
            self.assertIn("HTTP 429", str(log.call_args_list))

    @mock.patch.dict("os.environ", {"HIGHEREDJOBS_APIFY_TOKEN": "", "LINKEDIN_APIFY_TOKEN": " "})
    @mock.patch("src.apify_jobs.requests.post")
    def test_missing_tokens_preserve_pending_and_do_not_reserve(self, post):
        with tempfile.TemporaryDirectory() as directory, mock.patch("builtins.print") as log:
            path = Path(directory) / jobcli.PENDING_FILENAME
            jobcli._write_pending_jobs(path, [{"job_url": "https://example.com/pending"}])
            before = path.read_bytes()
            for source, actor in apify_jobs.ACTORS.items():
                self.assertEqual(jobcli.scan(directory, source), 0)
                self.assertIn(f"{actor.token_name} is missing", str(log.call_args_list))
            post.assert_not_called()
            self.assertFalse((path.parent / "apifyDaily.json").exists())
            self.assertEqual(path.read_bytes(), before)

    @mock.patch("src.apify_jobs.requests.post")
    def test_actor_errors_hide_private_run_and_dataset_urls(self, post):
        failure = requests.Response()
        failure.status_code = 403
        post.side_effect = requests.HTTPError("https://api.apify.com/v2/datasets/private-id/items", response=failure)
        with tempfile.TemporaryDirectory() as directory, mock.patch("builtins.print") as log:
            for source in apify_jobs.ACTORS:
                jobcli.scan(directory, source)
            self.assertEqual(str(log.call_args_list).count("HTTP 403"), 2)
            self.assertNotIn("private-id", str(log.call_args_list))

    @mock.patch("src.apify_jobs.requests.post")
    def test_paid_scans_reserve_before_timeouts_and_skip_same_day_reruns(self, post):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(jobcli, "datetime") as clock:
            start = datetime(2026, 12, 31, 23, tzinfo=EASTERN_TIME)
            ledger = Path(directory) / "apifyDaily.json"

            def timeout(*args, **kwargs):
                state = json.loads(ledger.read_text())
                self.assertEqual(sum(Decimal(state.get(k, "0")) for k in apify_jobs.ACTORS), apify_jobs.DAILY_USD)
                raise requests.Timeout("no response")

            post.side_effect = timeout
            for days in (0, 1):
                clock.now.return_value = start + timedelta(hours=days)
                for _ in range(2):
                    for source in ("higheredjobs", "linkedin"):
                        jobcli.scan(directory, source)
                self.assertEqual(post.call_count, 6 * (days + 1))
                self.assertEqual(post.call_args.kwargs["json"]["maxJobs"], 196)
                state = json.loads(ledger.read_text())
                self.assertEqual(Decimal(state["higheredjobs"]), Decimal("0.11200"))
                self.assertEqual(Decimal(state["linkedin"]), Decimal("0.04905"))
                self.assertLessEqual((Decimal(state["higheredjobs"]) + Decimal(state["linkedin"])) * 31, 5)

    @mock.patch("src.apify_jobs.requests.post")
    def test_unspent_higheredjobs_money_reaches_linkedin_after_weekly_pass(self, post):
        today = datetime.now(EASTERN_TIME).date().isoformat()
        for per_call, linkedin_limit in [(0, 642), (3, 464)]:
            with self.subTest(per_call=per_call), tempfile.TemporaryDirectory() as directory:
                def actor(url, **kwargs):
                    result = mock.Mock(headers={})
                    if "maxItems" in kwargs["json"]:
                        result.json.return_value = [
                            {"job_id": str(i), "title": "Faculty", "post_date": today} for i in range(per_call)
                        ]
                    else:
                        result.json.return_value = []
                    return result

                post.reset_mock()
                post.side_effect = actor
                for source in ("higheredjobs", "linkedin"):
                    jobcli.main(["--output-dir", directory, "scan", "--source", source])
                calls = [call.kwargs["json"] for call in post.call_args_list]
                self.assertEqual(len(calls), 12)
                self.assertEqual([q["dateWithinDays"] for q in calls[:10]], [1] * 5 + [7] * 5)
                self.assertEqual(calls[10]["maxJobs"], linkedin_limit)
                self.assertEqual([q["datePosted"] for q in calls[-2:]], ["past24h", "pastWeek"])
                state = json.loads((Path(directory) / "apifyDaily.json").read_text())
                self.assertEqual(Decimal(state["higheredjobs"]), Decimal("0.00050") + 10 * per_call * Decimal("0.00149"))
                self.assertEqual(Decimal(state["linkedin"]), Decimal("0.00010"))

    @mock.patch("src.apify_jobs.requests.post")
    def test_concurrent_paid_steps_cannot_spend_the_same_balance(self, post):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / jobcli.PENDING_FILENAME
            post.return_value = mock.Mock(headers={})
            post.return_value.json.return_value = []
            higher = jobcli._paid_batches(path, "higheredjobs")
            next(higher)
            jobcli.scan(directory, "linkedin")
            self.assertEqual(post.call_count, 1)
            list(higher)
            jobcli.scan(directory, "linkedin")
            self.assertEqual(post.call_count, 12)

    @mock.patch("src.apify_jobs.requests.post")
    def test_cross_subject_duplicates_share_one_screening_decision(self, post):
        today = datetime.now(EASTERN_TIME).date().isoformat()
        post.return_value = mock.Mock(headers={})
        post.return_value.json.return_value = [
            {"job_id": "12345", "post_date": today, "title": "Assistant Professor", "event": "NEW",
             "description_text": "Tenure-track chemical engineering position in materials discovery."},
            {"job_id": "22345", "post_date": today, "title": "Adjunct Professor"},
        ]
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(jobcli, "scrape_jobs") as jobspy:
            path = Path(directory) / jobcli.PENDING_FILENAME
            self.assertEqual(jobcli.main(["--output-dir", directory, "scan", "--source", "higheredjobs"]), 0)
            jobspy.assert_not_called()
            pending = jobcli._load_pending_jobs(path)
            self.assertEqual([job["id"] for job in pending], ["12345", "22345"])
            accepted = {
                "url": pending[0]["job_url"], "fitScore": 2,
                "description": "Materials research.", "keywords": ["materials"],
            }
            answer = json.dumps({"accepted": [accepted], "rejected": []})
            with mock.patch("src.llm_client.LLMModelClient.chat_completion", return_value={
                "choices": [{"message": {"content": answer}}]
            }) as review:
                self.assertEqual(jobcli.summarize(directory), 0)
                review.assert_called_once()
                self.assertIn("chemical engineering", str(review.call_args))
                self.assertNotIn("22345", str(review.call_args))
            self.assertFalse(path.exists())
            feed = json.loads((Path(directory) / "jobsDaily.json").read_text())
            self.assertEqual({j["id"]: j["fitScore"] for j in feed["items"]},
                             {"higheredjobs-12345": 2, "higheredjobs-22345": 0})
            self.assertTrue(all(j["isNew"] for j in feed["items"]))

    @mock.patch("src.apify_jobs.requests.post")
    def test_paid_and_free_linkedin_merge_in_either_order_and_respect_history(self, post):
        today = datetime.now(EASTERN_TIME).date().isoformat()
        url = "https://www.linkedin.com/jobs/view/12345"
        slug = "https://www.linkedin.com/jobs/view/assistant-professor-12345/?trk=feed"
        free = pd.DataFrame([{"site": "linkedin", "job_url": slug, "date_posted": today,
                              "title": "Assistant Professor", "description": "Faculty", "location": "VA"}])
        post.return_value = mock.Mock(headers={})
        post.return_value.json.return_value = [
            {"jobId": "12345", "postedAt": today, "title": "Assistant Professor",
             "description": "Full description of materials science faculty job."},
        ]
        for order in (("jobspy", "linkedin"), ("linkedin", "jobspy")):
            with tempfile.TemporaryDirectory() as directory, mock.patch.object(jobcli, "scrape_jobs", return_value=free):
                path = Path(directory) / jobcli.PENDING_FILENAME
                for source in order:
                    self.assertEqual(jobcli.scan(directory, source), 0)
                job, = jobcli._load_pending_jobs(path)
                self.assertEqual(job["job_url"], url)
                self.assertEqual(job["location"], "VA")
                self.assertIn("Full description", job["description"])
                feed = Path(directory) / "jobsDaily.json"
                feed.write_text(json.dumps({"items": [{"url": slug, "date": today, "fitScore": 0}]}))
                with mock.patch("src.llm_client.LLMModelClient.chat_completion") as review:
                    self.assertEqual(jobcli.summarize(directory), 0)
                    review.assert_not_called()
                old, = json.loads(feed.read_text())["items"]
                self.assertEqual(old["fitScore"], 0)
                self.assertFalse(old["isNew"])

    def test_jobspy_fills_only_unsaturated_sources_and_sorts_newest_first(self):
        config = {"site_name": ["indeed", "linkedin"], "hours_old": 168, "results_wanted": 2}
        new = {"site": "indeed", "job_url": "https://example.com/1", "date_posted": "2026-12-13"}
        fresh = pd.DataFrame([new, dict(new, job_url="https://example.com/2")])
        older = pd.DataFrame([dict(new, site="linkedin", job_url="https://example.com/3", date_posted="2026-12-10")])
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(jobcli, "JOB_CONFIG", config), \
                mock.patch.object(jobcli, "scrape_jobs", side_effect=[fresh, older]) as scrape, \
                mock.patch.object(jobcli, "JobSummarizer") as summarizer:
            jobcli._write_pending_jobs(Path(directory) / jobcli.PENDING_FILENAME, [
                dict(new, job_url="https://example.com/4", date_posted="2026-12-01")
            ])
            jobcli.scan(directory, "jobspy")
            self.assertEqual([(c.kwargs["site_name"], c.kwargs["hours_old"]) for c in scrape.call_args_list],
                             [(["indeed", "linkedin"], 24), (["linkedin"], 168)])
            self.assertEqual(jobcli.summarize(directory), 0)
            jobs = summarizer.return_value.summarize_jobs.call_args.args[0]
            self.assertEqual([j["date_posted"] for j in jobs], ["2026-12-13", "2026-12-13", "2026-12-10", "2026-12-01"])

    def test_linkedin_cooldowns_stop_at_30_minutes_and_preserve_indeed(self):
        indeed_job = {
            "site": "indeed",
            "date_posted": "2026-09-02",
            "job_url": "https://example.com/indeed-1",
        }
        other_jobs = pd.DataFrame([indeed_job])
        other_jobs.attrs["errors"] = {"linkedin": "HTTP 429"}
        linkedin_jobs = pd.DataFrame()
        linkedin_jobs.attrs["errors"] = {"linkedin": "HTTP 429"}

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            jobcli, "JOB_CONFIG", {"site_name": ["indeed", "linkedin"], "results_wanted": 1, "hours_old": 168}
        ), mock.patch.object(
            jobcli, "scrape_jobs", side_effect=[other_jobs] + [linkedin_jobs] * 3
        ) as scrape_mock, mock.patch.object(
            jobcli.time, "sleep"
        ) as sleep_mock, mock.patch("builtins.print") as print_mock:
            self.assertEqual(jobcli.scan(directory, "jobspy"), 0)
            pending = jobcli._load_pending_jobs(Path(directory) / jobcli.PENDING_FILENAME)

        self.assertEqual(pending, [indeed_job])
        self.assertEqual(sleep_mock.call_args_list, [mock.call(300), mock.call(600), mock.call(900)])
        self.assertEqual(
            [call.kwargs["site_name"] for call in scrape_mock.call_args_list],
            [["indeed", "linkedin"], ["linkedin"], ["linkedin"], ["linkedin"]],
        )
        print_mock.assert_any_call("JobSpy indeed result count was 1.")
        print_mock.assert_any_call(
            "::warning::JobSpy linkedin scan incomplete (result count 0). "
            "See the provider error above."
        )

    def test_linkedin_cooldown_stops_as_soon_as_a_retry_succeeds(self):
        limited = pd.DataFrame()
        limited.attrs["errors"] = {"linkedin": "response status code 429"}
        recovered = pd.DataFrame([{
            "site": "linkedin",
            "date_posted": "2026-11-30",
            "job_url": "https://example.com/linkedin-1",
        }])

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            jobcli, "scrape_jobs", side_effect=[limited, recovered, pd.DataFrame()]
        ), mock.patch.object(jobcli.time, "sleep") as sleep_mock:
            self.assertEqual(jobcli.scan(directory, "jobspy"), 0)
            pending = jobcli._load_pending_jobs(Path(directory) / jobcli.PENDING_FILENAME)

        sleep_mock.assert_called_once_with(300)
        self.assertEqual(pending[0]["job_url"], "https://example.com/linkedin-1")

    def test_summary_clears_shared_queue_only_after_success(self):
        jobs = [
            {"job_url": "https://example.com/linkedin-1"},
            {"job_url": "https://example.com/higheredjobs-1"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            pending_path = Path(directory) / jobcli.PENDING_FILENAME
            jobcli._write_pending_jobs(pending_path, jobs)
            summarizer = mock.Mock()
            summarizer.summarize_jobs.return_value = True

            with mock.patch.object(jobcli, "JobSummarizer", return_value=summarizer):
                result = jobcli.main(["--output-dir", directory, "summarize"])

            self.assertEqual(result, 0)
            summarizer.summarize_jobs.assert_called_once_with(
                jobs, str(Path(directory) / "jobsDaily.json")
            )
            self.assertFalse(pending_path.exists())

    def test_incomplete_summary_retains_shared_queue(self):
        jobs = [{"job_url": "https://example.com/retry"}]
        with tempfile.TemporaryDirectory() as directory:
            pending_path = Path(directory) / jobcli.PENDING_FILENAME
            jobcli._write_pending_jobs(pending_path, jobs)
            summarizer = mock.Mock()
            summarizer.summarize_jobs.return_value = False
            summarizer.completed_urls = set()

            with mock.patch.object(jobcli, "JobSummarizer", return_value=summarizer):
                result = jobcli.main(["--output-dir", directory, "summarize"])

            self.assertEqual(result, 1)
            self.assertTrue(pending_path.exists())


if __name__ == "__main__":
    unittest.main()
