# site

The Skipper launch page. Plain HTML, CSS and a little JS, no build step.

- `index.html`: the page
- `style.css`: all the styles
- `demo.js`: the hero demo (a scripted ad break with a draggable before/after line) and the copy buttons (install command, agent prompt)
- `img/field.svg`: the broadcast, drawn as SVG
- `img/cover.jpg`: the cover picture, Moraine Lake by Stephan, public domain (https://commons.wikimedia.org/wiki/File:Moraine_Lake_17092005.jpg), the same photo as the Pi's default cover
- `img/og.png`: the link preview image
- `fonts/`: Inter and JetBrains Mono, subset to Latin, both under the SIL Open Font License (texts included)
- `.assetsignore`: keeps this README out of the deployed site
- `_headers`: cache and security headers (CSP, HSTS, no framing); Cloudflare applies it on Pages and on Workers static assets

## Run it locally

```
python3 -m http.server 8000 --directory site
```

then open http://localhost:8000. The page uses root paths (`/style.css`), so open it through a server, not as a file.

## Deploy to Cloudflare Pages

From the dashboard (deploys on every push to `main`):

1. Workers & Pages → Create → Pages → Connect to Git, and pick this repo.
2. Framework preset: None. Build command: leave empty. Build output directory: `site`.
3. Save and deploy. Add a custom domain under the project's Custom domains tab if you have one.

Or from a terminal, without connecting the repo:

```
npx wrangler pages deploy site --project-name skipper
```

The page's link-preview tags (`og:image`, `og:url`, canonical) point at https://skipper.ad. Change them in `index.html` if the domain changes.

## Kit waitlist

The "Get a kit" tab records each signup as a response to the "Skipper kit waitlist" survey in the Skipper PostHog project (Surveys → Skipper kit waitlist). `demo.js` posts straight to PostHog's capture API, so it doesn't need `analytics.js` and works with Do Not Track on. An ad blocker that blocks PostHog blocks the signup too, and the form says so.

Each signup gets a throwaway visitor id and no person profile, so it isn't linked to a visit. The same email signing up twice counts once. It only sends from skipper.ad; previews and forks don't. The survey and question ids in `demo.js` must match the survey.
