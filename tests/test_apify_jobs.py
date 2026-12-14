"""Apify pricing, request and allocation tests. Never run paid actors."""

import unittest
from collections import Counter
from datetime import date
from decimal import Decimal
from unittest import mock

import requests

from src import apify_jobs as ap


TODAY = date(2026, 12, 13)


def response(rows):
    result = mock.Mock(headers={})
    result.json.return_value = rows
    return result


def higher_rows(count, start=0):
    return [{"job_id": str(i), "post_date": TODAY.isoformat(), "title": "Assistant Professor"}
            for i in range(start, start + count)]


def linkedin_rows(count, start=0):
    return [{"jobId": str(i), "postedAt": TODAY.isoformat(), "title": "Assistant Professor"}
            for i in range(start, start + count)]


class TestApifyJobs(unittest.TestCase):
    def setUp(self):
        patches = [
            mock.patch.dict("os.environ", {"HIGHEREDJOBS_APIFY_TOKEN": "he", "LINKEDIN_APIFY_TOKEN": "li"}),
            mock.patch("src.apify_jobs.requests.post"),
            mock.patch("src.apify_jobs.requests.get"),
        ]
        for patch in patches:
            self.addCleanup(patch.stop)
        patches[0].start()
        self.post = patches[1].start()
        self.get = patches[2].start()
        self.post.side_effect = self.start_run

    @staticmethod
    def start_run(url, **kwargs):
        rate = 0.00149 if url == ap.HIGHEREDJOBS.url + "/runs" else 0.00025
        events = {
            "apify-actor-start": {"eventPriceUsd": 0.00005},
            "apify-default-dataset-item": {"eventTieredPricingUsd": {"FREE": {"tieredEventPriceUsd": rate}}},
        }
        return response({"data": {
            "id": "test-run", "defaultDatasetId": "test-data", "status": "SUCCEEDED",
            "pricingInfo": {"pricingModel": "PAY_PER_EVENT", "pricingPerEvent": {"actorChargeEvents": events}},
        }})

    def higher(self):
        budget = ap.ScanBudget(ap.HIGHEREDJOBS, ap.DAILY_USD)
        jobs = [job for batch in ap.higheredjobs_batches(budget, TODAY) for job in batch]
        return jobs, budget.spent

    def linkedin(self, remaining):
        budget = ap.ScanBudget(ap.LINKEDIN, remaining)
        jobs = [job for batch in ap.linkedin_batches(budget, TODAY, "professor tenure") for job in batch]
        return jobs, budget.spent

    def test_five_full_daily_searches_leave_196_detailed_linkedin_rows(self):
        self.get.side_effect = [response(higher_rows(16, i * 20)) for i in range(5)] + [
            response(linkedin_rows(197))
        ]
        rows, cost = self.higher()
        self.assertEqual(len(rows), 75)
        self.assertEqual(cost, Decimal("0.11200"))
        calls = self.post.call_args_list[:]
        self.assertEqual(len(calls), 5)
        self.assertEqual({c.kwargs["json"]["keyword"] for c in calls}, {
            "materials science", "materials engineering", "chemical engineering", "physics", "chemistry",
        })
        self.assertEqual(len({c.kwargs["json"]["monitorScope"] for c in calls}), 5)
        for call in calls:
            opts, body = call.kwargs, call.kwargs["json"]
            self.assertIn("getascraper~higheredjobs-com-scraper", call.args[0])
            self.assertEqual(opts["headers"]["Authorization"], "Bearer he")
            self.assertEqual(opts["params"]["restartOnError"], "false")
            self.assertEqual(Decimal(opts["params"]["maxTotalChargeUsd"]), Decimal("0.02240"))
            self.assertEqual((body["maxItems"], body["category"], body["dateWithinDays"]), (15, "1", 1))
            self.assertTrue(body["onlyNewSinceLastRun"] and body["includeDescription"])

        additional, charge = self.linkedin(ap.DAILY_USD - cost)
        self.assertEqual(len(additional), 196)
        self.assertEqual(self.post.call_count, 6)
        last = self.post.call_args
        self.assertIn("webdatatools~linkedin-jobs-scraper", last.args[0])
        self.assertEqual(last.kwargs["headers"]["Authorization"], "Bearer li")
        self.assertEqual(Decimal(last.kwargs["params"]["maxTotalChargeUsd"]), charge)
        self.assertEqual(last.kwargs["json"]["maxJobs"], 196)
        self.assertEqual(last.kwargs["json"]["datePosted"], "past24h")
        self.assertTrue(last.kwargs["json"]["onlyNewJobs"] and last.kwargs["json"]["includeDescription"])
        self.assertEqual(last.kwargs["json"]["keywords"], "professor tenure")
        self.assertLessEqual(cost + charge, ap.DAILY_USD)
        self.assertLess(ap.DAILY_USD - cost - charge, Decimal("0.00025"))
        self.assertLessEqual(ap.DAILY_USD * 31, Decimal("5"))

    def test_hot_subjects_share_unused_slots_before_weekly_backfill(self):
        # 35 unused slots go to the two busy disciplines. The first takes
        # just three, so the second gets the remaining 15 in a third round.
        sizes = [15, 15, 5, 0, 5, 3, 17, 15]
        self.get.side_effect = [response(higher_rows(n, i * 100)) for i, n in enumerate(sizes)]
        rows, cost = self.higher()
        queries = [call.kwargs["json"] for call in self.post.call_args_list]
        self.assertEqual([q["maxItems"] for q in queries], [15] * 5 + [18, 17, 15])
        self.assertEqual([q["keyword"] for q in queries[5:]], [
            "materials science", "materials engineering", "materials engineering",
        ])
        self.assertTrue(all(q["dateWithinDays"] == 1 for q in queries))
        self.assertEqual(queries[1]["monitorScope"], queries[-1]["monitorScope"])
        self.assertEqual(len(rows), 75)
        self.assertEqual(cost, Decimal("0.11215"))

    def test_week_catches_up_quiet_subjects_then_reallocates_again(self):
        sizes = [10, 1, 1, 2, 6, 0, 14, 0, 13, 0, 10, 14, 4]
        self.get.side_effect = [response(higher_rows(n, i * 100)) for i, n in enumerate(sizes)]
        rows, cost = self.higher()
        queries = [call.kwargs["json"] for call in self.post.call_args_list]
        self.assertEqual([q["dateWithinDays"] for q in queries], [1] * 5 + [7] * 8)
        self.assertEqual([q["maxItems"] for q in queries[5:10]], [5, 14, 14, 13, 9])
        self.assertEqual([q["maxItems"] for q in queries[10:]], [14, 14, 4])
        self.assertEqual(len(rows), 75)
        self.assertEqual(cost, Decimal("0.11240"))

    def test_charge_all_raw_rows_even_if_filtered_or_repeated(self):
        item = {
            "title": "Assistant Professor", "organization": "Example University",
            "sourceUrl": "https://www.higheredjobs.com/search/details.cfm?jobcode=12345&campaign=test",
            "city": "Blacksburg", "state": "VA", "country": "US",
            "post_date": "2026-12-06T18:00:00Z", "status": "SUCCEEDED", "event": "NEW",
            "description_text": "AI in chemical engineering and materials discovery.",
        }
        raw = [
            item, item, dict(item, event="UNCHANGED"), dict(item, event="EXPIRED"),
            dict(item, post_date="2026-12-05"), dict(item, post_date=None),
            dict(item, status="FAILED", errorCode="blocked"), dict(item, expiry_date="2026-12-11"),
            dict(item, job_id="12346", event="REAPPEARED"), dict(item, post_date="2026-12-14"),
            dict(item, event="UPDATED", job_id="12347"), dict(item, sourceUrl="https://other.example/?JobCode=1"),
        ]
        self.get.side_effect = [response([])] * 5 + [response(raw)] + [response([])] * 4
        rows, cost = self.higher()
        self.assertEqual([job["id"] for job in rows], ["12345", "12345", "12346", "12347"])
        self.assertEqual(rows[0], {
            "id": "12345", "site": "higheredjobs",
            "job_url": "https://www.higheredjobs.com/faculty/details.cfm?JobCode=12345",
            "title": item["title"], "company": item["organization"], "location": "Blacksburg, VA, US",
            "date_posted": "2026-12-06", "description": item["description_text"],
        })
        self.assertEqual(cost, 10 * ap.START_USD + len(raw) * ap.HIGHEREDJOBS.row_usd)

    def test_linkedin_rolls_back_only_for_affordable_rows(self):
        item = {
            "postedAt": "2026-12-13", "jobId": "445", "title": "Assistant Professor",
            "company": "Tech", "location": "Virginia", "description": "Materials",
        }
        older = dict(item, postedAt="2026-12-06", jobId=None,
                     url="https://us.linkedin.com/jobs/view/assistant-professor-777/?trk=card")
        self.get.side_effect = [response([item, dict(item, jobStatus="closed")]), response([
            older, dict(item, postedAt="2026-12-05"), dict(item, postedAt="2026-12-14"),
            dict(item, isNew=False), dict(item, jobId=None, url="https://other.example/jobs/view/123"),
        ])]
        jobs, cost = self.linkedin(Decimal("0.00205"))
        a, b = [c.kwargs["json"] for c in self.post.call_args_list]
        self.assertEqual((a["datePosted"], b["datePosted"]), ("past24h", "pastWeek"))
        self.assertEqual(a["monitorStoreName"], b["monitorStoreName"])
        self.assertEqual((a["maxJobs"], b["maxJobs"]), (8, 5))
        self.assertEqual(cost, Decimal("0.00185"))
        self.assertEqual(jobs[0], {
            "id": "li-445", "site": "linkedin", "title": "Assistant Professor",
            "job_url": "https://www.linkedin.com/jobs/view/445", "company": "Tech",
            "location": "Virginia", "date_posted": "2026-12-13", "description": "Materials",
        })
        self.assertEqual([row["id"] for row in jobs], ["li-445", "li-777"])

    def test_timeout_reserves_entire_search_and_never_replays_it(self):
        self.get.side_effect = [response(higher_rows(2)), requests.Timeout()] + [response([])] * 7
        rows, cost = self.higher()
        subjects = Counter(c.kwargs["json"]["keyword"] for c in self.post.call_args_list)
        self.assertEqual(len(rows), 2)
        self.assertEqual(subjects["materials engineering"], 1)
        self.assertEqual(self.post.call_count, 9)
        self.assertEqual(cost, 9 * ap.START_USD + 17 * ap.HIGHEREDJOBS.row_usd)

    def test_dont_reuse_uncertain_funds_on_price_or_pagination_changes(self):
        for reason in ("price changed", "price missing", "platform fee", "partial dataset"):
            with self.subTest(reason=reason):
                self.post.reset_mock()
                self.post.side_effect = None
                self.get.return_value = response([])
                self.post.return_value = self.start_run(ap.HIGHEREDJOBS.url + "/runs")
                run = self.post.return_value.json.return_value["data"]
                if reason == "price changed":
                    self.post.return_value = self.start_run(ap.LINKEDIN.url + "/runs")
                elif reason == "price missing":
                    run.pop("pricingInfo")
                elif reason == "platform fee":
                    run["pricingInfo"]["isPPEPlatformUsagePaidByUser"] = True
                else:
                    self.get.return_value.headers["X-Apify-Pagination-Total"] = "10"
                _, cost = self.higher()
                self.assertEqual(cost, Decimal("0.11200"))
                self.assertEqual(self.post.call_count, 5)

    def test_slow_run_polls_once_and_keeps_partial_data_without_another_post(self):
        self.post.side_effect = None
        self.post.return_value = response({"data": {"id": "test-run", "status": "RUNNING"}})
        finished = self.start_run(ap.LINKEDIN.url + "/runs")
        finished.json.return_value["data"]["status"] = "TIMED-OUT"
        self.get.side_effect = [finished, response(linkedin_rows(2))]
        jobs, cost = self.linkedin(Decimal("0.00205"))
        self.assertEqual(len(jobs), 2)
        self.assertEqual(cost, Decimal("0.00205"))
        self.post.assert_called_once()
        self.assertEqual([call.args[0] for call in self.get.call_args_list], [
            ap.API + "/actor-runs/test-run", ap.API + "/datasets/test-data/items",
        ])
        self.assertEqual(self.get.call_args_list[0].kwargs["params"], {"waitForFinish": 60})
        for call in self.get.call_args_list:
            self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer li")

    def test_usage_and_event_counts_are_floors_for_spend(self):
        self.post.side_effect = None
        self.post.return_value = self.start_run(ap.LINKEDIN.url + "/runs")
        run = self.post.return_value.json.return_value["data"]
        self.get.return_value = response(linkedin_rows(1))
        for reported, expected in [(0, "0.00080"), (0.00100, "0.00100")]:
            run.update(usageTotalUsd=reported, chargedEventCounts={"apify-default-dataset-item": 3})
            budget = ap.ScanBudget(ap.LINKEDIN, Decimal("0.00205"))
            budget.run(8, {"maxJobs": 8})
            self.assertEqual(budget.spent, Decimal(expected))

    def test_permission_failure_stops_the_remaining_searches(self):
        result = requests.Response()
        result.status_code = 403
        self.post.side_effect = None
        self.post.return_value = result
        with self.assertRaises(requests.HTTPError):
            self.higher()
        self.post.assert_called_once()
