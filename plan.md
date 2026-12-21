
# 1iSly My Accounts — Implementation Plan

## Phase 1: Local Verification (Done)
- [x] Final `index.html` with all 4 real links, `CATREL` badge, subtle glow, OG tags, favicon, and Load More (`GALLERY_STEP = 9`).
- [x] `gallery.json`.
- [x] `images/` folder with 11 photos (3 static + 8 gallery).
- [x] Verify all image paths and links load cleanly with zero console errors. (11/11 images exist + all referenced paths return HTTP 200 locally; 4 account links exact; inline JS syntax OK; no missing element IDs)

## Phase 2: GitHub & Cloudflare Pages Deploy
- [x] Initialize Git repo in `~/Project/1SliAc` and push to GitHub. (`main` pushed to https://github.com/mmmj41798-byte/1Sly — 11 images + index.html + gallery.json confirmed on remote)
- [x] Pre-deploy polish — absolute social meta: `og:url` = `https://1sly.pages.dev/`, `og:image` and `twitter:image` = `https://1sly.pages.dev/images/avatar.jpg` (Tailwind CDN kept as-is for now).
- [x] Pre-deploy polish — subtle micro-interactions: tactile press feedback (`scale` on `:active`) for buttons, chips, account cards, hero badges and gallery tiles; smooth chip + staggered card transition on filter switch; lightbox fade + slight scale open/close and image crossfade; hero banner two-layer crossfade; reversible `IntersectionObserver` scroll-reveal (fade + slide in/out, ratio hysteresis to avoid edge flicker) on sections, account cards and gallery tiles; full `prefers-reduced-motion` support. Verified with jsdom smoke tests (35 assertions + reduced-motion run, 0 JS errors).
- [ ] Connect repo to Cloudflare Pages (Framework preset: `None`, Build output: `/`, production domain `https://1sly.pages.dev/`).
- [ ] Verify live site on desktop and mobile (including Open Graph preview when shared).

## Phase 3: Free Automatic Gallery Sync — card-free, no R2 (Discord -> GitHub Actions -> `images/gallery/` + `gallery.json` -> Cloudflare Pages auto-deploy)
> Cloudflare R2 was dropped because it requires a credit card. The pipeline is 100% free and card-free: GitHub Actions mirrors the Discord gallery channel into the repo, and Cloudflare Pages redeploys on every push.
- [x] GitHub Secrets configured on the repo: `DISCORD_BOT_TOKEN`, `DISCORD_CHANNEL_ID` (no tokens in the repo).
- [x] Discord bot (token only, no 24/7 server) with `View Channel` + `Read Message History` on one dedicated gallery channel.
- [x] `scripts/sync_gallery.py` (Python 3, `requests` + `Pillow`):
  - reads `DISCORD_BOT_TOKEN` / `DISCORD_CHANNEL_ID` from env, exits non-zero if missing;
  - paginates ALL messages (`limit=100` + `before=`) on Discord REST API v10, aborts non-zero on any API error before touching disk (existing gallery is never wiped by a transient failure);
  - extracts image attachments (`content_type` starts with `image/` or `.jpg/.jpeg/.png/.webp/.gif`), newest-first;
  - stores synced images in `images/gallery/{attachment_id}.webp` (EXIF transpose, max width 1280px, WebP quality 80; animated GIFs preserved as `{attachment_id}.gif`);
  - skips re-downloading attachments that already exist in `images/gallery/`;
  - true mirror: deletes files in `images/gallery/` whose attachment ID is no longer in the channel (never touches the 8 starter photos in `images/`);
  - rewrites `gallery.json` as a plain array of `{"src": "..."}` (no `cat` field): synced Discord photos newest-first, then the 8 starter `./images/*.jpg` photos, and only when content actually changed.
- [x] `scripts/requirements.txt` (`requests`, `Pillow`).
- [x] `.github/workflows/sync-gallery.yml`: `schedule` (`0 */6 * * *`) + `workflow_dispatch`, `permissions: contents: write`, checkout + Python 3.12 + deps + script with secrets, commits `images/gallery` + `gallery.json` as `github-actions[bot]` only when there are staged changes.
- [x] `.gitignore` keeps `images/gallery/` tracked.
- [ ] First run of the workflow on GitHub Actions (`workflow_dispatch`) and confirm a photo added/deleted in Discord appears/disappears in the repo.

## Phase 4: Frontend Gallery (no R2 needed)
- [x] `index.html` already loads `./gallery.json` at runtime (with the built-in list as local fallback) and renders whatever `src` paths it contains — Discord photos are served from `./images/gallery/...` by Cloudflare Pages, so no URL change is required.
- [ ] After an end-to-end test (add + delete a photo in Discord -> workflow runs -> Pages redeploys), verify the change reflects on the live site without rebuilding Pages manually.
