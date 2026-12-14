[Daily Arxiv Paper Summary](https://mlz-em.github.io/personal-site/arxiv)

Forked from [https://github.com/dong-zehao/ArxivSummaryDaily](https://github.com/dong-zehao/ArxivSummaryDaily) and pipelined to [personal site](https://mlz-em.github.io/personal-site/arxiv)

Daily processing starts with `gemini-4-hydrogen`, then falls back to
`gemini-3.8-flash`, `gemini-3.6-flash` and `gemini-3.5-flash-lite` in order.
See [pricing](https://ai.google.dev/gemini-api/docs/pricing) and
[project rate limits](https://ai.google.dev/gemini-api/docs/rate-limits).
Gemini 3.7 is an alias routed to 3.8 and does not provide independent capacity.
Override the primary with `LLM_MODEL` and the comma-separated fallback list with
`LLM_FALLBACK_MODELS`; an empty fallback list disables rotation.

Job batches grow according to input and output budgets, with a ceiling of 500
jobs and a default output budget that permits about 240 short records. Long
descriptions reduce the batch size. Context/output-limit errors split a batch.
The default input budget is 100,000 estimated tokens, so short postings can still
share large batches without requiring half-million-token requests.
`--batch-size` can lower the ceiling for an individual source.

Each model response explicitly lists accepted and rejected URLs. Both decisions
are saved after every batch; omitted or failed jobs stay pending. Daily quota
exhaustion defers that model and tries the configured fallback. Other
transient errors have bounded retries per model. `*SummaryReport.json` files (and
`jobsDailyReport.json`) list unresolved URLs and reasons; the Actions job summary
also shows the remaining queue counts.

HTTP 5xx and network failures cool down the affected model and immediately try
the next configured model. Cooldowns expire within the same Actions run. After
the initial source steps, `python -m src.retry_pending` retries only unresolved
queues after about 5, 15, then 30 minutes, with up to 30 seconds of random delay.
Recovery passes rotate source order. Completed decisions and their `isNew` flags
are preserved across passes, and the source reports accumulate the run totals.

All sources share a 90-minute LLM budget, at most 18 API attempts per model, and
at most four service failures per model. These limits include failed attempts,
which may consume request quota even when no tokens are billed. Daily quota
exhaustion stops that model until the next Pacific-midnight reset; a long
per-minute cooldown is not treated as daily exhaustion. Actual provider limits
still apply and may be lower than the local attempt budget.

`data/summaryRetryReport.json` records recovery passes, remaining queues, request
counts and the stop reason. Any pending jobs or papers make the final Actions
status fail, after the database and partial feeds have been committed and pushed.
The daily schedule is 12:17 AM in `America/New_York` (including daylight saving). GitHub's
scheduler can still start late, and no scheduled time guarantees Gemini capacity.

Gemini screens the research the hire would lead. Calls limited to polymers,
soft matter or biological and biomedical work are excluded, including combinations
of these areas. Mixed calls remain eligible when a separate relevant direction
is open. General materials searches receive two stars. Three stars require a
specific advertised priority that directly matches the research profile.

## Daily faculty job searches

The workflow starts `jobsummary scan --source jobspy` in the background.
JobSpy searches Indeed and LinkedIn for the past 24 hours, then requests the
past seven days for providers that returned fewer than 1,000 results. It saves
each batch before any LinkedIn rate-limit cooldown. Both windows share the
5, 10 and 15 minute retry delays. JobSpy uses no Apify credit.

The two paid steps run in the following order. Each Actions secret needs
permission to run its actor and read its runs and datasets. An absent token
skips that source with a warning.

| Command | Actor | Actions secret | Free-plan cost per 1,000 rows |
| --- | --- | --- | ---: |
| `jobsummary scan --source higheredjobs` | [HigherEdJobs](https://apify.com/getascraper/higheredjobs-com-scraper) | `HIGHEREDJOBS_APIFY_TOKEN` | $1.49 |
| `jobsummary scan --source linkedin` | [LinkedIn](https://apify.com/webdatatools/linkedin-jobs-scraper/pricing) | `LINKEDIN_APIFY_TOKEN` | $0.25 |

HigherEdJobs first requests 15 faculty postings from the past day for each of
materials science, materials engineering, chemical engineering, physics and
chemistry. Searches that filled their share split any unused slots. If the
total is still below 75, the search widens to seven days, giving priority to
the disciplines with the fewest results. LinkedIn gets the remaining funds
for full descriptions, first from the past 24 hours and then from the past
week if there is room.

Both actors use change monitoring. Different searches or time filters can
still return overlapping rows. Every raw dataset row counts toward the budget.
The shared queue in `data/jobSpyJobsPending.json` merges HigherEdJobs JobCodes
and LinkedIn IDs, keeping the richer description. `jobsummary summarize`
reviews the newest postings first and skips previous decisions in
`data/jobsDaily.json`.

### Daily budget

The workflow allows $0.16129 per Eastern day, at most $4.99999 over 31 days.
Both actors charge $0.00005 per start at the configured memory sizes. With
75 rows in five HigherEdJobs runs, $0.04929 remains for up to 196 LinkedIn
rows. With 30 rows in ten runs, up to 464 LinkedIn rows fit. Extra starts
can reduce those limits.

`data/apifyDaily.json` reserves the remaining funds before each paid step and
prevents another attempt that day. Every run also sets Apify's
[`maxTotalChargeUsd`](https://docs.apify.com/api/v2/actors-runs-post).
After a successful run the workflow checks its pricing, dataset size, charged
events and reported cost before releasing unused funds. On uncertain charges
or an incomplete run it holds the full request cap and keeps any recovered
rows. Separate checkouts without the saved state, interrupted workflows that
never persist it, and other Apify activity can add usage.
