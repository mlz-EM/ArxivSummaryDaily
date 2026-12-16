// Starts the daily `pages` workflow at 12:17 AM Eastern, because GitHub's own
// schedule often starts it many hours late. The workflow's daily-guard job
// keeps the late GitHub run from doing the work a second time.
//
// Cloudflare cron runs in UTC, so wrangler.toml fires at both 04:17 and 05:17
// UTC and this only dispatches the one that is 12:xx AM in New York (EDT/EST).

const REPO = 'mlz-EM/ArxivSummaryDaily';
const WORKFLOW = 'pages.yml';

function newYorkHour(date) {
  return Number(
    new Intl.DateTimeFormat('en-US', {
      timeZone: 'America/New_York',
      hour: 'numeric',
      hourCycle: 'h23',
    }).format(date),
  );
}

async function dispatch(env) {
  const response = await fetch(
    `https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/dispatches`,
    {
      method: 'POST',
      headers: {
        Accept: 'application/vnd.github+json',
        Authorization: `Bearer ${env.GITHUB_TOKEN}`,
        'User-Agent': 'arxivsummary-daily-trigger',
        'X-GitHub-Api-Version': '2022-11-28',
      },
      body: JSON.stringify({ ref: 'main', inputs: { trigger: 'cloudflare' } }),
    },
  );
  if (!response.ok) {
    throw new Error(`GitHub dispatch failed: ${response.status} ${await response.text()}`);
  }
}

export default {
  async scheduled(controller, env) {
    const hour = newYorkHour(new Date(controller.scheduledTime));
    if (hour !== 0) {
      console.log(`Skipping: it is ${hour}:xx in New York, not midnight.`);
      return;
    }
    await dispatch(env);
    console.log(`Dispatched ${WORKFLOW} on ${REPO}.`);
  },
};
