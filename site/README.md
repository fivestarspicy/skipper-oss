# site

The Skipper launch page. Plain HTML, CSS and a little JS, no build step.

- `index.html`: the page
- `privacy.html`: the privacy page, served at `/privacy`. Update it when what we collect changes
- `gambling-ads.html`: the page at skipper.ad/gambling-ads, for parents searching for a way to block gambling ads. Add new pages to `sitemap.xml`
- `style.css`: all the styles
- `analytics.js`: PostHog, for this page only (see Analytics below)
- `demo.js`: the hero demo (a scripted ad break with a draggable before/after line) and the copy buttons (install command, agent prompt)
- `game.js`: the 16-bit football game that plays in the demo, drawn on a canvas
- `img/play-*.png`: stills from that game
- `img/remote.webp`, `remote-covered.webp`, `remote-channels.webp`: the real phone remote (`pi/adswap/remote.html`) with made-up channels. Record them again when the remote changes
- `img/cover.jpg`: the cover picture, Moraine Lake by Stephan, public domain (https://commons.wikimedia.org/wiki/File:Moraine_Lake_17092005.jpg), the same photo as the Pi's default cover
- `img/og.png`: the link preview image
- `fonts/`: Inter and JetBrains Mono, subset to Latin, both under the SIL Open Font License (texts included)
- `.assetsignore`: keeps this README out of the deployed site
- `_headers`: cache and security headers (CSP, HSTS, no framing); the CSP allows `*.posthog.com` for analytics; Cloudflare applies it on Pages and on Workers static assets

## Run it locally

```
python3 -m http.server 8000 --directory site
```

then open http://localhost:8000. The page uses root paths (`/style.css`), so open it through a server, not as a file.

## Deploy

skipper.ad is a Cloudflare Worker named `skipper` that serves this folder as static assets. It is connected to this repo and deploys on every push to `main`. The settings are under the Worker's Settings → Builds:

- Production branch: `main`. Root directory: `/`. Build command: empty.
- Deploy command: `npx wrangler deploy --assets=./site --name=skipper`, plus a compatibility date.

`wrangler.jsonc` in the repo root tells it to run `site-worker/index.js` for any path that isn't a file here. That's only the kit waitlist. To try both locally: `npx wrangler dev`.

The page's link-preview tags (`og:image`, `og:url`, canonical) point at https://skipper.ad. Change them in `index.html` if the domain changes.

## Kit waitlist

The "I don't have a Pi" tab records each signup as a response to the "Skipper kit waitlist" survey in the Skipper PostHog project (Surveys → Skipper kit waitlist). `demo.js` posts to `/api/waitlist` on skipper.ad, and `site-worker/index.js` passes it to PostHog, so ad blockers and Do Not Track don't stop a signup.

Each signup gets a throwaway visitor id and no person profile, so it isn't linked to a visit. The same email signing up twice counts once. It only sends from skipper.ad; previews and forks don't. The survey and question ids in `site-worker/index.js` must match the survey.

## Analytics

`analytics.js` loads PostHog on skipper.ad only (localhost, previews and forks send nothing). It's light on visitors: no cookies (localStorage), no person profiles, Do Not Track respected, IPs dropped by the project, inputs masked in replays. It turns on pageviews, web analytics, autocapture, heatmaps, dead clicks, web vitals, errors and session replay, plus these events. It watches the page from outside, so `demo.js` doesn't call it.

| event | when | properties |
| --- | --- | --- |
| `demo_viewed` | the demo is half on screen, once per visit | |
| `demo_slider_dragged` | a drag (or arrow-key nudge) of the before/after line ends | `method`, `drag_number`, `from`, `to` |
| `demo_ad_viewed` | a fake ad cuts in while the demo is on screen (max 12 per visit) | `ad` (palace, predicto, lineup), `view_number` |
| `install_command_copied` | the one-line install command is copied | `method` (button, select) |
| `prompt_copied` | the coding-agent prompt is copied | `method` (button, select) |
| `copy_failed` | a Copy button couldn't reach the clipboard | `target` |
| `sd_image_download_clicked` | the SD card image download link | `placement` |
| `github_clicked` | any other link to the repo | `placement`, `target` (repo, issues, releases, docs, pulls, license) |
| `anchor_clicked` | an in-page link (nav, hero buttons) | `placement`, `to` |
| `section_viewed` | a section with an id scrolls into view, once per visit | `section` |

The PostHog project is "Skipper". To point the site somewhere else, change `TOKEN` (and `HOST` for EU) at the top of `analytics.js`. Nothing on the Pi or in the player reports to PostHog.
