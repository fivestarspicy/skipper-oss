// the hero demo: a scripted ad break, compared with a draggable divider.
// left of the line is what the network sends; right of it is what Skipper puts on your TV.
(function () {
  const screen = document.querySelector('.screen');
  if (!screen) return;
  const adsBox = screen.querySelector('.ads');
  const chip = screen.querySelector('.chip');
  const chipText = screen.querySelector('.chip-text');
  const count = screen.querySelector('.count');
  const clock = screen.querySelector('.clock');
  const brkClock = screen.querySelector('.brk-clock');
  let brkTimer = null;
  // the "ad break 0:14" caption, like the one the Pi draws on the cover
  function breakClock(on) {
    clearInterval(brkTimer);
    if (!on) return;
    let s = 0;
    brkClock.textContent = '0:00';
    brkTimer = setInterval(() => { s += 1; brkClock.textContent = Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0'); }, 1000);
  }
  const handle = screen.querySelector('.handle');
  const steps = document.querySelectorAll('.timeline li');
  const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  const GAMBLER = ' Gambling problem? Call 1-800-GAMBLER.';
  const ADS = [
    {
      cls: 'ad-palace',
      brand: 'Parlay<br>Palace',
      lines: ["Bet on the game you're watching.", 'Then on the next one.', 'And the next one.', 'and the next one', 'and the next one', 'and the next', 'and the', 'and'],
      sticker: 'NO-SWEAT BET*',
      chips: ['14-LEG PARLAY <b>+48000</b>', "KICKER'S MOOD <b>+210</b>"],
      fine: '*There is sweat. Bonus bets are not money. Neither, eventually, is yours. 21+.' + GAMBLER,
    },
    {
      cls: 'ad-predicto',
      brand: 'predicto<i>.</i>',
      lines: ["It's not betting. It's trading.", 'Trade on the next play.', 'Then the next one.', 'then the next one', 'then the next one', 'then the next', 'then the', 'then'],
      sticker: 'Not gambling.*',
      chips: ['COIN TOSS: HEADS <b>YES 51¢</b>', 'KICKER CRIES <b>YES 34¢</b>', 'REF SEES IT <s>NO 71¢</s>'],
      fine: '*Says our lawyer. Event contracts are regulated financial products, which sounds much better than what they are. 21+.' + GAMBLER,
    },
    {
      cls: 'ad-lineup',
      brand: 'Lineup<br>Lock',
      lines: ['Draft a team tonight.', 'Lose it by Thursday.', 'Then draft the next one.', 'and the next one', 'and the next one', 'and the next', 'and the', 'and'],
      sticker: '100% DEPOSIT MATCH*',
      chips: ['$2M PRIZE POOL <b>(not you)</b>', 'ENTRY <b>$20</b>', 'MAX ENTRIES <b>150</b>'],
      fine: '*Matched in site credit: money that only works here. Like casino chips, but in your pocket. 21+.' + GAMBLER,
    },
  ];

  // build the three ads once
  const adEls = ADS.map((a) => {
    const el = document.createElement('div');
    el.className = 'ad ' + a.cls;
    el.innerHTML =
      '<div class="brand">' + a.brand + '</div>' +
      '<div class="lines"></div>' +
      '<div class="sticker">' + a.sticker + '</div>' +
      '<div class="chips">' + a.chips.map((c) => '<div>' + c + '</div>').join('') + '</div>' +
      '<div class="fine">' + a.fine + '</div>';
    adsBox.appendChild(el);
    return el;
  });

  function addLine(adIdx, i) {
    const box = adEls[adIdx].querySelector('.lines');
    const s = document.createElement('span');
    s.textContent = ADS[adIdx].lines[i];
    s.style.fontSize = (1.35 * Math.pow(0.86, i)).toFixed(3) + 'em';
    s.style.opacity = Math.max(0.22, 1 - i * 0.11).toFixed(2);
    box.appendChild(s);
  }
  function clearLines(adIdx) { adEls[adIdx].querySelector('.lines').innerHTML = ''; }

  function setChip(state, text) {
    chip.className = 'chip' + (state ? ' ' + state : '');
    chipText.textContent = text;
  }
  // the timeline under the TV: each step's bar fills for as long as that step lasts in the loop
  const STEP_MS = { game: 7000, ad: 1600, covered: 15400, back: 6000 };
  function setStep(name) {
    const order = [...steps].map((li) => li.dataset.step), at = order.indexOf(name);
    steps.forEach((li, i) => {
      li.classList.remove('active');
      li.classList.toggle('done', i < at);
    });
    const li = steps[at];
    if (!li) return;
    li.style.setProperty('--dur', STEP_MS[name] + 'ms');
    void li.offsetWidth;                      // restart the fill animation
    li.classList.add('active');
  }

  // ---------- slider ----------
  let x = 100, auto = !reduce, idleTimer = null, t0 = performance.now(), split = false, tween = null;
  function setX(v) {
    x = Math.max(0, Math.min(100, v));
    screen.style.setProperty('--x', x + '%');
    handle.setAttribute('aria-valuenow', Math.round(x));
  }
  function takeOver() {
    auto = false; tween = null;
    clearTimeout(idleTimer);
    if (!reduce) idleTimer = setTimeout(() => { auto = true; t0 = performance.now() - phaseFor(x); }, 6000);
  }
  // resume the sweep from wherever the user left the line
  function phaseFor(v) { return Math.asin(Math.max(-1, Math.min(1, (v - 50) / 20))) / (2 * Math.PI / 9000); }
  function fromPointer(e) {
    const r = screen.getBoundingClientRect();
    setX(((e.clientX - r.left) / r.width) * 100);
  }
  let dragging = false;
  screen.addEventListener('pointerdown', (e) => { if (!split) return; dragging = true; screen.setPointerCapture(e.pointerId); takeOver(); fromPointer(e); });
  screen.addEventListener('pointermove', (e) => { if (dragging) { takeOver(); fromPointer(e); } });
  screen.addEventListener('pointerup', () => { dragging = false; });
  screen.addEventListener('pointercancel', () => { dragging = false; });
  handle.addEventListener('keydown', (e) => {
    const d = e.key === 'ArrowLeft' ? -5 : e.key === 'ArrowRight' ? 5 : 0;
    if (d) { e.preventDefault(); takeOver(); setX(x + d); }
  });
  function sweep(now) {
    if (tween) {
      const k = Math.min(1, (now - tween.start) / tween.ms), e = k < .5 ? 2 * k * k : 1 - (-2 * k + 2) ** 2 / 2;
      setX(tween.from + (tween.to - tween.from) * e);
      if (k === 1) { const done = tween.done; tween = null; if (done) done(); }
    } else if (split && auto && !document.hidden) setX(50 + 20 * Math.sin((now - t0) * 2 * Math.PI / 9000));
    requestAnimationFrame(sweep);
  }
  setX(100);
  // slide the line in from the right edge when a break is covered, back out when the game returns
  function showSplit(on) {
    split = on;
    screen.classList.toggle('split', on);
    if (on) { auto = true; clearTimeout(idleTimer); }
    tween = { from: x, to: on ? 60 : 100, ms: 900, start: performance.now(),
      done: on ? () => { t0 = performance.now() - phaseFor(60); } : null };
  }

  // ---------- the break ----------
  if (reduce) {
    // one still frame: an ad on the broadcast, covered on your TV
    adEls[0].classList.add('on');
    ADS[0].lines.forEach((_, i) => addLine(0, i));
    screen.classList.add('covered', 'split');
    split = true; setX(55);
    setChip('hidden', 'Skipper · ad hidden · muted');
    count.textContent = '23';
    brkClock.textContent = '0:14';
    setStep('covered');
    return;
  }
  requestAnimationFrame(sweep);

  let skipped = 22, secs = 4 * 60 + 12, adIdx = 0, timers = [];
  function at(ms, fn) { timers.push(setTimeout(fn, ms)); }
  function tick() {
    secs = secs > 20 ? secs - 1 : 4 * 60 + 12;
    clock.textContent = Math.floor(secs / 60) + ':' + String(secs % 60).padStart(2, '0');
  }
  let ticking = setInterval(tick, 1000);

  function loop() {
    timers = [];
    const i = adIdx;
    clearLines(i);
    setChip('', 'Skipper · watching');
    setStep('game');

    at(7000, () => {                          // hard cut to the ad
      clearInterval(ticking);
      adEls[i].classList.add('on');
      setStep('ad');
      setChip('thinking', 'Skipper · hmm. AD 0.41');
      ADS[i].lines.forEach((_, n) => at(n === 0 ? 0 : 900 + n * 1500, () => addLine(i, n)));
    });
    at(7800, () => setChip('thinking', 'Skipper · hmm. AD 0.78'));
    at(8600, () => {                          // the cover goes up
      screen.classList.add('covered');
      breakClock(true);
      showSplit(true);
      setChip('hidden', 'Skipper · ad hidden · muted');
      skipped += 1; count.textContent = skipped;
      setStep('covered');
    });
    at(24000, () => {                         // the game is back: so is your TV
      adEls[i].classList.remove('on');
      screen.classList.remove('covered');
      breakClock(false);
      showSplit(false);
      screen.classList.add('welcome-on');
      setChip('', 'Skipper · watching');
      setStep('back');
      ticking = setInterval(tick, 1000);
    });
    at(27000, () => screen.classList.remove('welcome-on'));
    at(30000, () => { adIdx = (adIdx + 1) % ADS.length; loop(); });
  }
  loop();
})();

// copy buttons
document.querySelectorAll('[data-copy]').forEach((b) => {
  const label = b.textContent;
  b.addEventListener('click', async () => {
    const text = document.querySelector(b.dataset.copy).textContent.trim();
    try { await navigator.clipboard.writeText(text); b.textContent = 'Copied'; }
    catch (e) { b.textContent = 'Select and copy'; }
    setTimeout(() => { b.textContent = label; }, 1800);
  });
});

// install options: three tabs. Without JS every option shows, one after the other.
(function () {
  const tabs = [...document.querySelectorAll('.tabs [role="tab"]')];
  if (!tabs.length) return;
  document.documentElement.classList.add('js');
  function pick(tab, focus) {
    tabs.forEach((t) => {
      const on = t === tab;
      t.setAttribute('aria-selected', on);
      t.tabIndex = on ? 0 : -1;
      document.getElementById(t.getAttribute('aria-controls')).hidden = !on;
    });
    if (focus) tab.focus();
  }
  tabs.forEach((t, i) => {
    t.addEventListener('click', () => pick(t));
    t.addEventListener('keydown', (e) => {
      const d = { ArrowRight: 1, ArrowLeft: -1, ArrowDown: 1, ArrowUp: -1 }[e.key];
      if (d) { e.preventDefault(); pick(tabs[(i + d + tabs.length) % tabs.length], true); }
    });
  });
  pick(tabs[0]);
})();

// the kit waitlist: each signup is a response to the "Skipper kit waitlist" survey in PostHog.
// It goes straight to PostHog's capture API, not through posthog-js, with a throwaway id, so a signup
// isn't linked to a visit. The token is public by design.
(function () {
  const form = document.querySelector('.waitlist');
  if (!form) return;
  const URL_ = 'https://us.i.posthog.com/i/v0/e/';
  const TOKEN = 'phc_qhMETu9mNYqLNtgxaCxtrSEDh6nQ4QCYaZUZHBV2rJ73';
  const SURVEY = '01a29eb5-e64a-0000-f07d-0919bd991240';
  const Q_EMAIL = 'eb7a862a-76cc-432a-928c-962eade9b6d1', Q_NAME = 'd39eece1-ad90-4c24-bd99-50c38722c5e1';
  const live = /(^|\.)skipper\.ad$/.test(location.hostname);
  const msg = form.querySelector('.wl-msg'), btn = form.querySelector('button');
  const say = (cls, text) => { msg.className = 'wl-msg mono ' + cls; msg.textContent = text; };

  // the same email always gives the same submission id, so signing up twice counts once
  async function submissionId(email) {
    const bytes = new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(SURVEY + email)));
    const h = [...bytes.slice(0, 16)].map((b) => b.toString(16).padStart(2, '0')).join('');
    return [h.slice(0, 8), h.slice(8, 12), h.slice(12, 16), h.slice(16, 20), h.slice(20)].join('-');
  }

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!live) { say('err', 'This is a preview. Sign-ups only work on skipper.ad.'); return; }
    const email = form.elements.email.value.trim().toLowerCase(), name = form.elements.name.value.trim();
    btn.disabled = true; say('', 'Sending…');
    try {
      const properties = {
        $survey_id: SURVEY, $survey_submission_id: await submissionId(email), $survey_completed: true,
        $survey_questions: [{ id: Q_EMAIL, question: 'Email' }, { id: Q_NAME, question: 'Name' }],
        ['$survey_response_' + Q_EMAIL]: email,
        $process_person_profile: false, $geoip_disable: true,
      };
      if (name) properties['$survey_response_' + Q_NAME] = name;
      const r = await fetch(URL_, { method: 'POST', headers: { 'content-type': 'application/json' }, credentials: 'omit',
        body: JSON.stringify({ api_key: TOKEN, event: 'survey sent', distinct_id: crypto.randomUUID(), properties }) });
      if (!r.ok) throw new Error(r.status);
      form.reset(); say('ok', "You're on the list. We'll write once, when the kit is ready.");
    } catch (err) {
      say('err', "That didn't go through. If you run an ad blocker (we'd understand), pause it for this page and try again.");
    }
    btn.disabled = false;
  });
})();
