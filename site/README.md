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

The "Get a kit" tab posts emails to `/api/waitlist`, a Pages Function in `functions/api/waitlist.js` (at the repo root, next to `site/`). It keeps one key per email in a KV namespace and nothing else: no IP, no user agent, no analytics id.

To turn it on: Workers & Pages → KV → create a namespace (for example `skipper-waitlist`), then in the Pages project go to Settings → Bindings → add a KV namespace binding named `WAITLIST`, and redeploy. Until then the form says the waitlist isn't open yet. To read the list: `npx wrangler kv key list --namespace-id <id>`.
