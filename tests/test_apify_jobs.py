"""Tests for the Apify request budget and Google Jobs queue mapping."""

import unittest
from unittest import mock

from src.apify_jobs import fetch_google_jobs


class TestApifyJobs(unittest.TestCase):
    @mock.patch.dict("os.environ", {"APIFY_TOKEN": "test-token"})
    @mock.patch("src.apify_jobs.requests.post")
    def test_caps_run_and_maps_results_to_the_queue(self, post):
        example = {
            "googleJobId": "google-1",
            "applyUrl": "https://example.com/apply",
            "jobUrl": "https://example.com/google-job",
            "title": "Assistant Professor",
            "companyName": "Example University",
            "location": "Boston, MA",
            "postedAt": "2026-11-30T12:00:00Z",
            "description": "Tenure-track position",
        }
        post.return_value.json.return_value = [example] * 61

        jobs = fetch_google_jobs({"google_search_term": "tenure-track professor", "hours_old": 168})

        kwargs = post.call_args.kwargs
        self.assertEqual(kwargs["params"]["maxTotalChargeUsd"], "0.15")
        self.assertEqual(kwargs["json"]["maxJobsPerQuery"], 60)
        self.assertEqual(kwargs["json"]["queries"], ["tenure-track professor"])
        self.assertEqual(kwargs["json"]["postedWithinHours"], 168)
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test-token")
        self.assertEqual(len(jobs), 60)
        self.assertEqual(jobs[0], {
            "id": "google-1",
            "site": "google",
            "job_url": "https://example.com/apply",
            "title": "Assistant Professor",
            "company": "Example University",
            "location": "Boston, MA",
            "date_posted": "2026-11-30T12:00:00Z",
            "description": "Tenure-track position",
        })

    @mock.patch.dict("os.environ", {"APIFY_TOKEN": ""})
    @mock.patch("src.apify_jobs.requests.post")
    def test_missing_token_never_starts_an_actor(self, post):
        with self.assertRaisesRegex(RuntimeError, "APIFY_TOKEN is missing"):
            fetch_google_jobs({"google_search_term": "tenure-track professor"})
        post.assert_not_called()
