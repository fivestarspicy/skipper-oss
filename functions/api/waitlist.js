// Cloudflare Pages Function: POST /api/waitlist
// Stores one key per email in the KV namespace bound as WAITLIST. Nothing else is kept:
// no IP, no user agent, no analytics id. Without the binding it answers 503, and the page
// says the waitlist isn't open yet.
const EMAIL = /^[^\s@]{1,64}@[^\s@]{1,190}\.[^\s@]{2,24}$/;

export async function onRequestPost({ request, env }) {
  if (!env.WAITLIST) return json({ ok: false, error: 'closed' }, 503);
  let email = '';
  try {
    const type = request.headers.get('content-type') || '';
    if (type.includes('application/json')) email = String((await request.json()).email || '');
    else email = String((await request.formData()).get('email') || '');
  } catch (e) { return json({ ok: false, error: 'bad request' }, 400); }
  email = email.trim().toLowerCase();
  if (!EMAIL.test(email)) return json({ ok: false, error: 'bad email' }, 400);
  const key = 'email:' + email;
  if (!(await env.WAITLIST.get(key))) {
    await env.WAITLIST.put(key, JSON.stringify({ at: new Date().toISOString().slice(0, 10) }));
  }
  // same answer whether or not it was already there, so the form can't be used to check who signed up
  if ((request.headers.get('accept') || '').includes('text/html')) return Response.redirect(new URL('/#install', request.url), 303);
  return json({ ok: true });
}

export function onRequest() { return json({ ok: false, error: 'method not allowed' }, 405); }

function json(body, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json', 'cache-control': 'no-store' } });
}
