// site analytics (PostHog). This file is for skipper.ad only: nothing on the Pi or in the player
// reports anywhere. It counts visits and a few clicks on this page so we can tell what's working.
// No cookies (localStorage only), no person profiles, Do Not Track is respected,
// and form inputs are masked in session replays (the page has none anyway).
// It only watches the page from outside (clicks, copies, classes), so demo.js doesn't need to know about it.
(function () {
  var TOKEN = 'phc_qhMETu9mNYqLNtgxaCxtrSEDh6nQ4QCYaZUZHBV2rJ73';   // project token: public by design, safe to commit
  var HOST = 'https://us.i.posthog.com';

  // only report from the real site, so local previews and forks don't pollute the numbers
  var on = /(^|\.)skipper\.ad$/.test(location.hostname);
  if (!on) { window.skTrack = function () {}; return; }

  // the standard PostHog loader (from posthog-js), kept in a file because the CSP allows no inline scripts
  !function(t,e){var o,n,p,r;e.__SV||(window.posthog=e,e._i=[],e.init=function(i,s,a){function g(t,e){var o=e.split(".");2==o.length&&(t=t[o[0]],e=o[1]),t[e]=function(){t.push([e].concat(Array.prototype.slice.call(arguments,0)))}}(p=t.createElement("script")).type="text/javascript",p.crossOrigin="anonymous",p.async=!0,p.src=s.api_host.replace(".i.posthog.com","-assets.i.posthog.com")+"/static/array.js",(r=t.getElementsByTagName("script")[0]).parentNode.insertBefore(p,r);var u=e;for(void 0!==a?u=e[a]=[]:a="posthog",u.people=u.people||[],Object.defineProperty(u,"toString",{configurable:!0,enumerable:!0,writable:!0,value:function(t){var e="posthog";return"posthog"!==a&&(e+="."+a),t||(e+=" (stub)"),e}}),Object.defineProperty(u.people,"toString",{configurable:!0,enumerable:!0,writable:!0,value:function(){return u.toString(1)+".people (stub)"}}),o="init capture register register_once register_for_session unregister unregister_for_session getFeatureFlag getFeatureFlagResult isFeatureEnabled reloadFeatureFlags updateEarlyAccessFeatureEnrollment getEarlyAccessFeatures on onFeatureFlags onSessionId getSurveys getActiveMatchingSurveys renderSurvey canRenderSurvey getNextSurveyStep identify setPersonProperties group resetGroups setPersonPropertiesForFlags resetPersonPropertiesForFlags setGroupPropertiesForFlags resetGroupPropertiesForFlags reset get_distinct_id getGroups get_session_id get_session_replay_url alias set_config startSessionRecording stopSessionRecording sessionRecordingStarted captureException loadToolbar get_property getSessionProperty createPersonProfile opt_in_capturing opt_out_capturing has_opted_in_capturing has_opted_out_capturing clear_opt_in_out_capturing debug".split(" "),n=0;n<o.length;n++)g(u,o[n]);e._i.push([i,s,a])},e.__SV=1)}(document,window.posthog||[]);

  window.posthog.init(TOKEN, {
    api_host: HOST,
    defaults: '2026-08-30',
    persistence: 'localStorage',              // no cookies, so no cookie banner
    person_profiles: 'identified_only',       // we never identify anyone, so visitors stay anonymous
    respect_dnt: true,
    capture_heatmaps: true,
    capture_dead_clicks: true,
    capture_exceptions: true,
    capture_performance: { web_vitals: true },
    session_recording: { maskAllInputs: true },
  });

  function track(name, props) { window.posthog.capture(name, props || {}); }
  window.skTrack = track;

  function ready(fn) {
    if (document.readyState !== 'loading') fn(); else document.addEventListener('DOMContentLoaded', fn);
  }

  ready(function () {
    // ---------- links ----------
    function placement(el) {
      return el.closest('nav') ? 'nav' : el.closest('.hero') ? 'hero' : el.closest('#install') ? 'install'
        : el.closest('footer') ? 'footer' : el.closest('.about') ? 'about' : 'other';
    }
    document.addEventListener('click', function (e) {
      var a = e.target.closest && e.target.closest('a[href]');
      if (!a) return;
      var href = a.getAttribute('href');
      if (/\/releases\/.*\.img/.test(href)) {
        track('sd_image_download_clicked', { placement: placement(a) });
      } else if (/github\.com\/fivestarspicy\/skipper-oss/.test(href)) {
        var target = /\/pulls/.test(href) ? 'pulls' : /\/issues/.test(href) ? 'issues' : /LICENSE/.test(href) ? 'license' : /\/releases/.test(href) ? 'releases'
          : /\/blob\//.test(href) ? 'docs' : 'repo';
        track('github_clicked', { placement: placement(a), target: target });
      } else if (href.charAt(0) === '#') {
        track('anchor_clicked', { placement: placement(a), to: href.slice(1) });
      }
    });

    // ---------- copying the install command or the agent prompt ----------
    var copyName = { cmd: 'install_command_copied', prompt: 'prompt_copied' };
    document.querySelectorAll('[data-copy]').forEach(function (b) {
      var id = (b.dataset.copy || '').replace('#', '');
      b.addEventListener('click', function () {
        // demo.js does the copy; its button says "Copied" if the clipboard took it
        setTimeout(function () {
          if (b.textContent === 'Copied') track(copyName[id] || 'text_copied', { method: 'button', target: id });
          else track('copy_failed', { target: id });
        }, 100);
      });
    });
    Object.keys(copyName).forEach(function (id) {
      var el = document.getElementById(id);
      if (el) el.addEventListener('copy', function () { track(copyName[id], { method: 'select', target: id }); });
    });

    // ---------- the demo ----------
    var screen = document.querySelector('.screen');
    if (screen) {
      var onScreen = false, seenDemo = false;
      if ('IntersectionObserver' in window) {
        new IntersectionObserver(function (es) {
          onScreen = es[0].isIntersecting;
          if (onScreen && !seenDemo) { seenDemo = true; track('demo_viewed'); }
        }, { threshold: 0.5 }).observe(screen);
      }

      // one event per drag of the before/after line, sent when it ends
      var pos = function () { return Math.round(parseFloat(screen.style.getPropertyValue('--x')) || 0); };
      var drags = 0, from = null, keyTimer = null;
      function dragEnd(method) {
        if (from === null) return;
        drags += 1;
        track('demo_slider_dragged', { method: method, drag_number: drags, from: from, to: pos() });
        from = null;
      }
      // the line can only be grabbed during a break, when demo.js adds .split
      screen.addEventListener('pointerdown', function () { if (screen.classList.contains('split')) from = pos(); });
      screen.addEventListener('pointerup', function () { dragEnd('pointer'); });
      screen.addEventListener('pointercancel', function () { dragEnd('pointer'); });
      var handle = screen.querySelector('.handle');
      if (handle) handle.addEventListener('keydown', function (e) {
        if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
        if (from === null) from = pos();
        clearTimeout(keyTimer); keyTimer = setTimeout(function () { dragEnd('keyboard'); }, 800);
      });

      // which fake ads people sit through: an ad gets .on when it cuts in (capped, the loop runs forever)
      var adViews = 0;
      var ads = screen.querySelector('.ads');
      if (ads && 'MutationObserver' in window) {
        new MutationObserver(function (muts) {
          muts.forEach(function (m) {
            var el = m.target;
            if (m.attributeName !== 'class' || !el.classList.contains('on') || /(^|\s)on(\s|$)/.test(m.oldValue || '')) return;
            if (!onScreen || document.hidden || adViews >= 12) return;
            adViews += 1;
            var kind = (el.className.match(/ad-([a-z]+)/) || [])[1] || 'unknown';
            track('demo_ad_viewed', { ad: kind, view_number: adViews });
          });
        }).observe(ads, { subtree: true, attributes: true, attributeFilter: ['class'], attributeOldValue: true });
      }
    }

    // ---------- how far down people read: one event per section, the first time its top is well on screen ----------
    if ('IntersectionObserver' in window) {
      var seen = {};
      var io = new IntersectionObserver(function (entries) {
        entries.forEach(function (e) {
          var id = e.target.id;
          if (e.isIntersecting && !seen[id]) { seen[id] = 1; track('section_viewed', { section: id }); io.unobserve(e.target); }
        });
      }, { rootMargin: '0px 0px -40% 0px' });
      document.querySelectorAll('section[id]').forEach(function (s) { io.observe(s); });
    }
  });
})();
