// the hero demo: a scripted ad break, compared with a draggable divider.
// left of the line is what the network sends; right of it is what Skipper puts on your TV.
(function () {
  const screen = document.querySelector('.screen');
  if (!screen) return;
  const adsBox = screen.querySelector('.ads');
  const chip = screen.querySelector('.chip');
  const chipText = screen.querySelector('.chip-text');
  const count = screen.querySelector('.count');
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
  const STEP_MS = { game: 7000, ad: 1600, covered: 15400, back: 3000 };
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

  // ---------- the game (game.js) ----------
  const field = screen.querySelector('.field').getContext('2d');
  let skipped = 22, secs = 4 * 60 + 12, score = 17, playStart = performance.now(), onAir = true;
  function drawGame(now) {
    if (onAir && !document.hidden) SkipperGame.draw(field, (now - playStart) / 1000, { score, secs });
    requestAnimationFrame(drawGame);
  }

  // ---------- the break ----------
  if (reduce) {
    SkipperGame.draw(field, 0, { score, secs });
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
  requestAnimationFrame(drawGame);

  let adIdx = 0, timers = [];
  function at(ms, fn) { timers.push(setTimeout(fn, ms)); }
  function tick() {
    secs = secs > 20 ? secs - 1 : 4 * 60 + 12;
  }
  let ticking = setInterval(tick, 1000);

  function loop() {
    timers = [];
    const i = adIdx;
    playStart = performance.now();
    clearLines(i);
    setChip('', 'Skipper · watching');
    setStep('game');

    at(7000, () => {                          // hard cut to the ad
      clearInterval(ticking);
      onAir = false;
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
      score = score > 85 ? 17 : score + 7;    // the kick was good. Nobody ever stops DUL
      playStart = performance.now() + 3000;   // the teams line up; the next loop snaps the ball
      onAir = true;
      adEls[i].classList.remove('on');
      screen.classList.remove('covered');
      breakClock(false);
      showSplit(false);
      screen.classList.add('welcome-on');
      setChip('', 'Skipper · watching');
      setStep('back');
      ticking = setInterval(tick, 1000);
    });
    at(27000, () => { screen.classList.remove('welcome-on'); adIdx = (adIdx + 1) % ADS.length; loop(); });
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

// the kit waitlist: posts to /api/waitlist on our own domain (site-worker/index.js), which records it in PostHog
(function () {
  const form = document.querySelector('.waitlist');
  if (!form) return;
  const live = /(^|\.)skipper\.ad$/.test(location.hostname);
  const msg = form.querySelector('.wl-msg'), btn = form.querySelector('button');
  const say = (cls, text) => { msg.className = 'wl-msg mono ' + cls; msg.textContent = text; };

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!live) { say('err', 'This is a preview. Sign-ups only work on skipper.ad.'); return; }
    btn.disabled = true; say('', 'Sending…');
    try {
      const r = await fetch('/api/waitlist', { method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ email: form.elements.email.value, name: form.elements.name.value }) });
      if (r.status === 400) { say('err', "That email doesn't look right. Check it and try again."); btn.disabled = false; return; }
      if (!r.ok) throw new Error(r.status);
      form.reset(); say('ok', "You're on the list. We'll write once, when the kit is ready.");
    } catch (err) {
      say('err', "That didn't go through. Try again in a minute.");
    }
    btn.disabled = false;
  });
})();
