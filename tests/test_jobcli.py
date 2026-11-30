"""Tests for the JobSpy command-line boundary."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

from src import jobcli


class TestJobCli(unittest.TestCase):
    def test_provider_failure_exits_successfully_without_touching_feed(self):
        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            feed = output_dir / "jobsDaily.json"
            original = '{"header": {"generatedAt": "existing"}, "items": []}\n'
            feed.write_text(original, encoding="utf-8")

            with mock.patch.object(
                jobcli,
                "fetch_google_jobs",
                side_effect=RuntimeError("Apify returned HTTP 429"),
            ), mock.patch.object(jobcli, "JobSummarizer") as summarizer_cls, mock.patch(
                "builtins.print"
            ) as print_mock:
                result = jobcli.main(
                    ["--output-dir", directory, "scan", "--source", "google"]
                )

            self.assertEqual(result, 0)
            self.assertEqual(feed.read_text(encoding="utf-8"), original)
            summarizer_cls.assert_not_called()
            self.assertTrue(
                any(
                    "JobSpy google scan failed" in str(call)
                    and "HTTP 429" in str(call)
                    for call in print_mock.call_args_list
                )
            )

    def test_google_and_other_scans_merge_into_one_pending_queue(self):
        other_jobs = pd.DataFrame(
            [
                {
                    "id": "li-1",
                    "site": "linkedin",
                    "date_posted": "2026-09-02",
                    "job_url": "https://example.com/linkedin-1",
                }
            ]
        )
        google_jobs = [{
            "id": "go-1",
            "site": "google",
            "date_posted": "2026-09-03",
            "job_url": "https://example.com/google-1",
        }]
        config = {
            "site_name": ["indeed", "linkedin", "google"],
            "search_term": "professor",
            "google_search_term": "professor jobs",
        }

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            jobcli, "JOB_CONFIG", config
        ), mock.patch.object(
            jobcli, "scrape_jobs", return_value=other_jobs
        ) as scrape_mock, mock.patch.object(
            jobcli, "fetch_google_jobs", return_value=google_jobs
        ) as google_mock:
            self.assertEqual(
                jobcli.main(["--output-dir", directory, "scan", "--source", "other"]),
                0,
            )
            self.assertEqual(
                jobcli.main(["--output-dir", directory, "scan", "--source", "google"]),
                0,
            )

            pending_path = Path(directory) / jobcli.PENDING_FILENAME
            payload = json.loads(pending_path.read_text(encoding="utf-8"))

        self.assertEqual(len(payload["jobs"]), 2)
        self.assertEqual(
            {job["site"] for job in payload["jobs"]}, {"google", "linkedin"}
        )
        other_config = scrape_mock.call_args.kwargs
        google_config = google_mock.call_args.args[0]
        self.assertEqual(other_config["site_name"], ["indeed", "linkedin"])
        self.assertNotIn("google_search_term", other_config)
        self.assertEqual(google_config["site_name"], ["google"])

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
            jobcli, "JOB_CONFIG", {"site_name": ["indeed", "linkedin", "google"]}
        ), mock.patch.object(
            jobcli, "scrape_jobs", side_effect=[other_jobs] + [linkedin_jobs] * 3
        ) as scrape_mock, mock.patch.object(
            jobcli.time, "sleep"
        ) as sleep_mock, mock.patch("builtins.print") as print_mock:
            self.assertEqual(jobcli.scan(directory, "other"), 0)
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
            jobcli, "scrape_jobs", side_effect=[limited, recovered]
        ), mock.patch.object(jobcli.time, "sleep") as sleep_mock:
            self.assertEqual(jobcli.scan(directory, "other"), 0)
            pending = jobcli._load_pending_jobs(Path(directory) / jobcli.PENDING_FILENAME)

        sleep_mock.assert_called_once_with(300)
        self.assertEqual(pending[0]["job_url"], "https://example.com/linkedin-1")

    def test_summary_clears_shared_queue_only_after_success(self):
        jobs = [
            {"job_url": "https://example.com/linkedin-1"},
            {"job_url": "https://example.com/google-1"},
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
