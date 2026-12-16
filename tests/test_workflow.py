"""Workflow ordering tests."""

import unittest
from pathlib import Path


class TestPagesWorkflow(unittest.TestCase):
    def test_every_scrape_precedes_every_summary(self):
        workflow = (Path(__file__).parents[1] / ".github/workflows/pages.yml").read_text(
            encoding="utf-8"
        )
        scrape_names = [
            "Scrape arXiv papers",
            "Scrape Indeed and LinkedIn with JobSpy",
            "Scrape HigherEdJobs daily",
            "Scrape additional LinkedIn jobs daily",
            "Discover new Interfolio jobs",
            "Discover new Chronicle jobs",
            "Discover new Inside Higher Ed jobs",
        ]
        summary_names = [
            "Summarize arXiv papers",
            "Summarize JobSpy jobs",
            "Summarize new Interfolio jobs",
            "Summarize new Chronicle jobs",
            "Summarize new Inside Higher Ed jobs",
        ]

        last_scrape = max(workflow.index(name) for name in scrape_names)
        first_summary = min(workflow.index(name) for name in summary_names)
        self.assertLess(last_scrape, first_summary)
        self.assertIn("jobsummary scan --source jobspy", workflow)
        # The background scan must be finished before its queue is summarized.
        self.assertLess(
            workflow.index("Wait for JobSpy background scan"),
            workflow.index("Summarize JobSpy jobs"),
        )
        self.assertLess(workflow.index("scan --source jobspy"), workflow.index("scan --source higheredjobs"))
        self.assertLess(workflow.index("scan --source higheredjobs"), workflow.index("scan --source linkedin"))
        self.assertIn("jobsummary summarize", workflow)

    def test_each_actor_gets_only_its_own_secret(self):
        workflow = (Path(__file__).parents[1] / ".github/workflows/pages.yml").read_text(encoding="utf-8")
        steps = workflow.split("      - name: ")
        for source, secret in [("linkedin", "LINKEDIN_APIFY_TOKEN"), ("higheredjobs", "HIGHEREDJOBS_APIFY_TOKEN")]:
            step, = [s for s in steps if f"secrets.{secret} " in s]
            self.assertIn(f"jobsummary scan --source {source}", step)
            self.assertEqual(step.count("secrets."), 1)

    def test_both_repository_pushes_use_bounded_retries(self):
        workflow = (Path(__file__).parents[1] / ".github/workflows/pages.yml").read_text(
            encoding="utf-8"
        )

        self.assertIn("bash scripts/push_with_retry.sh origin main", workflow)
        self.assertIn("bash ../scripts/push_with_retry.sh origin main", workflow)
        self.assertNotIn("          git push origin main\n", workflow)

    def test_recovery_precedes_persistence_and_incomplete_status_follows_publication(self):
        workflow = (Path(__file__).parents[1] / ".github/workflows/pages.yml").read_text(encoding="utf-8")
        self.assertLess(workflow.index("Retry unfinished queues"), workflow.index("Commit database files"))
        self.assertLess(workflow.index("Commit and push to personal-site"), workflow.index("Report job processing totals"))
        self.assertIn("python -m src.summary_report --require-complete", workflow)

    def test_schedule_and_primary_model(self):
        workflow = (Path(__file__).parents[1] / ".github/workflows/pages.yml").read_text(encoding="utf-8")
        self.assertIn("cron: '17 0 * * *'", workflow)
        self.assertIn("timezone: 'America/New_York'", workflow)
        self.assertIn("LLM_MODEL: gemini-4-hydrogen", workflow)
        self.assertIn("LLM_FALLBACK_MODELS: gemini-3.8-flash,gemini-3.6-flash,gemini-3.5-flash-lite", workflow)

    def test_scheduled_and_cloudflare_runs_go_through_the_daily_guard(self):
        root = Path(__file__).parents[1]
        workflow = (root / ".github/workflows/pages.yml").read_text(encoding="utf-8")
        self.assertIn("    needs: daily-guard\n    if: needs.daily-guard.outputs.run == 'true'", workflow)
        self.assertIn('[ "$TRIGGER" != "cloudflare" ]', workflow)
        self.assertIn("select(.id < $GITHUB_RUN_ID", workflow)
        worker = (root / "cloudflare/daily-trigger/src/index.js").read_text(encoding="utf-8")
        self.assertIn("inputs: { trigger: 'cloudflare' }", worker)
        self.assertIn("pages.yml", worker)


if __name__ == "__main__":
    unittest.main()
