// the demo: a football game on a TV, left alone. "Show me an ad" fills the window with a made-up ad, and Skipper covers it.
(function () {
  const field = document.querySelector('#demo .field'), button = document.getElementById('show-ad');
  if (!field || !button) return;
  const box = document.querySelector('.takeover'), full = box.querySelector('.full'), adsBox = box.querySelector('.ads');
  const words = box.querySelector('.quiet p'), back = box.querySelector('.quiet .btn'), brkClock = box.querySelector('.brk-clock');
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
  function addLine(n, i) {
    const s = document.createElement('span');
    s.textContent = ADS[n].lines[i];
    s.style.fontSize = (1.35 * Math.pow(0.86, i)).toFixed(3) + 'em';
    s.style.opacity = Math.max(0.22, 1 - i * 0.11).toFixed(2);
    adEls[n].querySelector('.lines').appendChild(s);
  }

  // ---------- the game (game.js) ----------
  const ctx = field.getContext('2d');
  const PLAY = 7, HUDDLE = 3;                   // seconds: a play, then the teams line up again
  let score = 17, start = performance.now(), visible = true;
  function drawGame(now) {
    let t = (now - start) / 1000;
    if (t >= PLAY) { score = score > 85 ? 17 : score + 7; start = now + HUDDLE * 1000; t = -HUDDLE; }   // nobody ever stops DUL
    if (visible && !box.open && !document.hidden) SkipperGame.draw(ctx, t, { score, secs: 252 - Math.max(0, Math.floor(t)) });
    requestAnimationFrame(drawGame);
  }
  if (reduce) SkipperGame.draw(ctx, 0, { score, secs: 252 });
  else requestAnimationFrame(drawGame);
  if ('IntersectionObserver' in window) new IntersectionObserver((es) => { visible = es[0].isIntersecting; }).observe(field);

  // ---------- one ad ----------
  const COVER_MS = 3000;                        // about what it takes on a real TV
  const AFTER = ['Again? Really?', "There's always another one", 'And the next one'];
  let shown = 0, timers = [], clock = null;
  const at = (ms, fn) => timers.push(setTimeout(fn, ms));

  button.addEventListener('click', () => {
    const n = shown % ADS.length;
    shown += 1;
    adEls.forEach((el, i) => { el.classList.toggle('on', i === n); el.querySelector('.lines').innerHTML = ''; });
    words.textContent = '';
    full.classList.remove('covered', 'settled');
    brkClock.textContent = '0:03';
    box.showModal();
    ADS[n].lines.forEach((_, i) => (reduce ? addLine(n, i) : at(i * 330, () => addLine(n, i))));
    at(COVER_MS, () => {
      let s = COVER_MS / 1000;
      full.classList.add('covered');
      clock = setInterval(() => { s += 1; brkClock.textContent = '0:' + String(s).padStart(2, '0'); if (s >= 30) box.close(); }, 1000);
    });
    at(COVER_MS + 1300, () => {
      full.classList.add('settled');
      words.textContent = "The ad's still on. You just can't see it.";
      back.focus({ preventScroll: true });
    });
  });
  back.addEventListener('click', () => box.close());
  box.addEventListener('close', () => {
    timers.forEach(clearTimeout); timers = [];
    clearInterval(clock);
    button.textContent = AFTER[(shown - 1) % AFTER.length];
    start = performance.now() + 1000;
  });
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
