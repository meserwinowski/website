import { appendFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';

const publisher = 'https://api.github.com/repos/meserwinowski/website-content/actions';

export async function dispatchPrivateDeploy(env, fetchImpl = fetch, wait = sleep) {
  if (env.GITHUB_REPOSITORY !== 'meserwinowski/website' ||
      env.GITHUB_EVENT_NAME !== 'push' || env.GITHUB_REF !== 'refs/heads/main') {
    return false;
  }
  if (!/^[0-9a-f]{40}$/.test(env.GITHUB_SHA ?? '') ||
      !/^[1-9]\d*$/.test(env.GITHUB_RUN_ID ?? '') ||
      !/^[1-9]\d*$/.test(env.GITHUB_RUN_ATTEMPT ?? '')) {
    throw new Error('Invalid public deployment provenance');
  }
  const headers = {
    Accept: 'application/vnd.github+json',
    'X-GitHub-Api-Version': '2026-03-10',
  };
  const head = await fetchImpl(
    'https://api.github.com/repos/meserwinowski/website/commits/main',
    { headers, signal: AbortSignal.timeout(30_000) }
  );
  if (!head.ok) throw new Error(`Public main lookup failed (${head.status})`);
  if ((await head.json()).sha !== env.GITHUB_SHA) return false;
  if (!env.GH_TOKEN) throw new Error('Configure WEBSITE_CONTENT_DISPATCH_TOKEN');

  const response = await fetchImpl(
    `${publisher}/workflows/deploy.yml/dispatches`,
    {
      method: 'POST',
      redirect: 'error',
      signal: AbortSignal.timeout(30_000),
      headers: { ...headers, Authorization: `Bearer ${env.GH_TOKEN}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({
        ref: 'main',
        inputs: {
          trigger_kind: 'public_push',
          code_sha: env.GITHUB_SHA,
          source_run_id: env.GITHUB_RUN_ID,
          source_run_attempt: env.GITHUB_RUN_ATTEMPT,
        },
      }),
    }
  );
  if (!response.ok) throw new Error(`Private deployment request failed (${response.status})`);

  // A successful private workflow can skip publishing. Check the actual publish
  // and receipt steps on this dispatch only, without relaying private output.
  const id = (await response.json().catch(() => null))?.workflow_run_id;
  if (!Number.isSafeInteger(id) || id < 1) throw new Error('Deployment requested; missing run ID');
  for (let attempt = 0; attempt < 60; attempt++) {
    const jobs = await fetchImpl(`${publisher}/runs/${id}/jobs`, {
      headers: { ...headers, Authorization: `Bearer ${env.GH_TOKEN}` },
      redirect: 'error',
      signal: AbortSignal.timeout(15_000),
    });
    if (!jobs.ok) throw new Error(`Publication status unavailable (${jobs.status})`);
    const list = await jobs.json().catch(() => null);
    if (!Array.isArray(list?.jobs) || list.total_count !== list.jobs.length) throw new Error('Invalid publication status response');
    const matching = list.jobs.filter(
      (entry) => entry.run_id === id && entry.name === 'build-and-deploy'
    );
    if (matching.length > 1) throw new Error('Ambiguous publication status');
    const [job] = matching;
    if (job?.status === 'completed') {
      const published = [
        'Publish through the restricted NAS identity',
        'Record publication outcome',
      ].every((name) => job.steps?.some((step) => step.name === name && step.conclusion === 'success'));
      if (job.conclusion !== 'success' || !published) throw new Error('Publication skipped or not confirmed. Check the private run.');
      if (env.GITHUB_OUTPUT) appendFileSync(env.GITHUB_OUTPUT, 'published=true\n');
      return true;
    }
    await wait(10_000);
  }
  throw new Error('Publication still unconfirmed. Check the private run before retrying.');
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  dispatchPrivateDeploy(process.env).then(
    (published) => console.log(published ? 'Production publication confirmed.' : 'No deployment requested: non-main event or superseded code.'),
    (error) => { console.error(error.message); process.exitCode = 1; }
  );
}
