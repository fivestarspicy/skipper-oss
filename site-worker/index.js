// The one bit of server code behind skipper.ad. Cloudflare serves the files in site/ first and
// only runs this for paths that aren't a file. It takes a kit waitlist signup and records it as a
// response to the "Skipper kit waitlist" survey in PostHog. Going through our own domain means an
// ad blocker that blocks PostHog doesn't block a signup. Page analytics don't go through here.
const CAPTURE = 'https://us.i.posthog.com/i/v0/e/';
const TOKEN = 'phc_qhMETu9mNYqLNtgxaCxtrSEDh6nQ4QCYaZUZHBV2rJ73';   // project token: public by design
const SURVEY = '01a29eb5-e64a-0000-f07d-0919bd991240';
const Q_EMAIL = 'eb7a862a-76cc-432a-928c-962eade9b6d1', Q_NAME = 'd39eece1-ad90-4c24-bd99-50c38722c5e1';

const reply = (status, body) => Response.json(body, {
  status, headers: { 'cache-control': 'no-store', 'x-content-type-options': 'nosniff' },
});

// the same email always gives the same submission id, so signing up twice counts once
async function submissionId(email) {
  const bytes = new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(SURVEY + email)));
  const h = [...bytes.slice(0, 16)].map((b) => b.toString(16).padStart(2, '0')).join('');
  return [h.slice(0, 8), h.slice(8, 12), h.slice(12, 16), h.slice(16, 20), h.slice(20)].join('-');
}

async function waitlist(request) {
  if (request.method !== 'POST') return reply(405, { error: 'POST only' });
  if (request.headers.get('origin') !== new URL(request.url).origin) return reply(403, { error: 'wrong origin' });

  let body;
  try {
    const text = await request.text();
    if (text.length > 2000) return reply(413, { error: 'too big' });
    body = JSON.parse(text);
  } catch { return reply(400, { error: 'bad request' }); }
  const email = String(body?.email ?? '').trim().toLowerCase();
  const name = String(body?.name ?? '').trim().slice(0, 100);
  if (email.length > 254 || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) return reply(400, { error: 'bad email' });

  const properties = {
    $survey_id: SURVEY, $survey_submission_id: await submissionId(email), $survey_completed: true,
    $survey_questions: [{ id: Q_EMAIL, question: 'Email' }, { id: Q_NAME, question: 'Name' }],
    ['$survey_response_' + Q_EMAIL]: email,
    $process_person_profile: false, $geoip_disable: true,
  };
  if (name) properties['$survey_response_' + Q_NAME] = name;
  try {
    // a throwaway id, so a signup isn't linked to a visit
    const r = await fetch(CAPTURE, {
      method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ api_key: TOKEN, event: 'survey sent', distinct_id: crypto.randomUUID(), properties }),
    });
    if (!r.ok) throw new Error('capture ' + r.status);
  } catch (err) {
    console.error('waitlist signup not saved:', err.message);
    return reply(502, { error: 'not saved' });
  }
  return reply(200, { ok: true });
}

export default {
  fetch(request) {
    if (new URL(request.url).pathname === '/api/waitlist') return waitlist(request);
    return new Response(null, { status: 404 });
  },
};
