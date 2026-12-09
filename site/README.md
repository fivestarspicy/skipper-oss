# site

The Skipper launch page. Plain HTML, CSS and a little JS, no build step.

- `index.html`: the page
- `style.css`: all the styles
- `demo.js`: the hero demo (a scripted ad break with a draggable before/after line) and the copy-prompt button
- `img/field.svg`, `img/cover.svg`: the broadcast and the cover picture, drawn as SVG (no photos, no video)
- `img/og.png`: the link preview image
- `fonts/`: Inter and JetBrains Mono, subset to Latin, both under the SIL Open Font License (texts included)
- `_headers`: cache headers for Cloudflare Pages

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

Once it has a domain, change the `og:image` meta tag in `index.html` to the full URL (`https://<domain>/img/og.png`); some link previews ignore relative image paths.
