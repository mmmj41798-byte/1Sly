
# 1iSly My Accounts — Implementation Plan

## Phase 1: Local Verification (Current)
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

## Phase 3: Free Automatic Gallery Sync (Discord -> GitHub Actions -> Cloudflare R2)
- [ ] Create free Cloudflare R2 bucket for gallery photos + `gallery.json`.
- [ ] Create Discord bot (token only, no 24/7 server) with `View Channel` + `Read Message History` on one dedicated gallery channel.
- [ ] Add `sync_gallery.py` that paginates ALL messages (`limit=100` + `before`), downloads new images (`{attachment_id}.ext`) to R2, removes deleted messages' images from R2, and updates `gallery.json` in R2 only when changed.
- [ ] Add `.github/workflows/sync-gallery.yml` with `schedule` (cron) + `workflow_dispatch` using GitHub Secrets.

## Phase 4: Connect Frontend to R2
- [ ] Update `fetch('./gallery.json')` in `index.html` to point to the public R2 `gallery.json` URL (keeping local fallback).
- [ ] Test adding and deleting a photo in Discord and verify it reflects on the live site without rebuilding Pages.


