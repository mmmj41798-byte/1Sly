#!/usr/bin/env python3
"""Sync the dedicated Discord gallery channel into the static site.

Card-free pipeline (100% free, no Cloudflare R2):
    Discord channel -> this script (GitHub Actions) -> images/gallery/ + gallery.json
    -> commit & push -> Cloudflare Pages auto-deploy

Safety rules:
  * Every Discord page is fetched BEFORE anything on disk is touched. Any API error
    aborts with a non-zero exit code and leaves the existing gallery intact.
  * Only attachment-id files inside images/gallery/ are ever deleted. The 8 starter
    photos in images/ are never touched.
  * gallery.json always ends with the 8 starter photos, so the gallery is never empty.

Environment variables:
  DISCORD_BOT_TOKEN    Bot token (GitHub Secret)
  DISCORD_CHANNEL_ID   Gallery channel ID (GitHub Secret)
"""

from __future__ import annotations

import io
import json
import os
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests
from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parent.parent
GALLERY_DIR = ROOT / "images" / "gallery"
GALLERY_JSON = ROOT / "gallery.json"

# Starter photos that ship with the site. They live in images/ and are NEVER deleted
# or modified by this script; they always sit at the end of gallery.json.
STARTER_PHOTOS = [
    "./images/car.jpg",
    "./images/biker.jpg",
    "./images/store_peace.jpg",
    "./images/store_pose.jpg",
    "./images/selfie.jpg",
    "./images/window.jpg",
    "./images/office.jpg",
    "./images/balcony_side.jpg",
]

API_BASE = "https://discord.com/api/v10"
IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif")
SYNCED_SUFFIXES = (".webp", ".gif")
MAX_WIDTH = 1280
WEBP_QUALITY = 80
REQUEST_TIMEOUT = 30
MAX_RATE_LIMIT_RETRIES = 3


# --------------------------------------------------------------------------- #
# Discord REST API
# --------------------------------------------------------------------------- #
def api_get(url: str, headers: dict[str, str], params: dict[str, Any] | None = None) -> requests.Response:
    """GET a URL, retrying briefly on 429. Any other non-200 raises RuntimeError."""
    for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
        try:
            resp = requests.get(url, headers=headers, params=params, timeout=REQUEST_TIMEOUT)
        except requests.RequestException as exc:
            raise RuntimeError(f"Request failed for {url}: {exc}") from exc

        if resp.status_code == 429 and attempt < MAX_RATE_LIMIT_RETRIES:
            wait = 1.0
            try:
                wait = float(resp.json().get("retry_after", wait))
            except ValueError:
                pass
            time.sleep(min(wait, 30.0) + 0.5)
            continue

        if resp.status_code != 200:
            body = resp.text[:300] if resp.text else ""
            raise RuntimeError(f"Discord API error {resp.status_code} for {url}: {body}")
        return resp

    raise RuntimeError("Rate limited by Discord; giving up.")


def fetch_all_messages(channel_id: str, headers: dict[str, str]) -> list[dict[str, Any]]:
    """Page through the whole channel (limit=100 + before=) until an empty page.

    Discord returns messages newest-first. Raises RuntimeError on any API error so
    the caller can abort before touching the existing gallery.
    """
    messages: list[dict[str, Any]] = []
    before: str | None = None

    while True:
        params: dict[str, Any] = {"limit": 100}
        if before is not None:
            params["before"] = before

        resp = api_get(f"{API_BASE}/channels/{channel_id}/messages", headers, params)
        try:
            page = resp.json()
        except ValueError as exc:
            raise RuntimeError(f"Invalid JSON from Discord: {exc}") from exc
        if not isinstance(page, list):
            raise RuntimeError(f"Unexpected Discord response: {str(page)[:300]}")

        if not page:
            break

        messages.extend(page)
        print(f"[diag] fetched page: {len(page)} message(s), cursor before={before!r}")
        next_before = str(page[-1].get("id") or "")
        if not next_before or next_before == before:
            raise RuntimeError("Discord pagination did not advance (repeated cursor); aborting.")
        before = next_before

    return messages


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def classify_attachment(att: dict[str, Any]) -> tuple[bool, str]:
    """Decide if an attachment is an image. Returns (accepted, human-readable reason).

    Accepts based on BOTH the Discord content_type (image/*) AND the filename /
    URL extension (.jpg, .jpeg, .png, .webp, .gif).
    """
    filename = str(att.get("filename") or "").strip()
    ctype = str(att.get("content_type") or "").split(";")[0].strip().lower()
    url = str(att.get("url") or "").strip()
    lower_name = filename.lower()
    url_path = urlsplit(url).path.lower() if url else ""

    if not url:
        return False, "missing attachment url"

    if ctype.startswith("image/"):
        return True, f"content_type {ctype!r} starts with 'image/'"
    if lower_name.endswith(IMAGE_EXTENSIONS):
        return True, f"filename {filename!r} has an accepted image extension"
    if url_path.endswith(IMAGE_EXTENSIONS):
        return True, f"attachment url path {url_path!r} has an accepted image extension"

    return False, f"not an image (filename={filename!r}, content_type={ctype or None!r})"


def is_image_attachment(att: dict[str, Any]) -> bool:
    return classify_attachment(att)[0]


def diagnose_messages(channel_id: str, messages: list[dict[str, Any]]) -> None:
    """TEMPORARY diagnostics: dump everything Discord returned for every message."""
    print(f"[diag] channel read: DISCORD_CHANNEL_ID={channel_id}")
    print(f"[diag] endpoint: GET {API_BASE}/channels/{channel_id}/messages?limit=100 (paginated with before=)")
    print(f"[diag] total messages fetched: {len(messages)}")
    for idx, msg in enumerate(messages):
        atts = msg.get("attachments") or []
        embeds = msg.get("embeds") or []
        author = msg.get("author") or {}
        print(
            f"[diag] --- message[{idx}] id={msg.get('id')} channel_id={msg.get('channel_id')} "
            f"type={msg.get('type')} timestamp={msg.get('timestamp')} "
            f"attachments={len(atts)} embeds={len(embeds)} "
            f"author={author.get('username')!r} bot={author.get('bot')}"
        )
        print(f"[diag]     content: {msg.get('content')!r}")
        print(f"[diag]     embeds: {json.dumps(embeds, ensure_ascii=False)[:4000]}")
        if msg.get("sticker_items"):
            print(f"[diag]     sticker_items: {json.dumps(msg.get('sticker_items'), ensure_ascii=False)[:1000]}")
        for a_idx, att in enumerate(atts):
            accepted, reason = classify_attachment(att)
            print(
                f"[diag]     attachment[{a_idx}] id={att.get('id')} filename={att.get('filename')!r} "
                f"content_type={att.get('content_type')!r} size={att.get('size')} "
                f"width={att.get('width')} height={att.get('height')}"
            )
            print(f"[diag]     attachment[{a_idx}] url={att.get('url')!r}")
            print(f"[diag]     attachment[{a_idx}] -> {'ACCEPTED' if accepted else 'SKIPPED'}: {reason}")
        if not atts:
            print("[diag]     (message has 0 attachments)")


def collect_image_attachments(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """All unique image attachments across messages, newest-first."""
    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    for msg in messages:  # newest-first already
        for att in msg.get("attachments") or []:
            att_id = str(att.get("id") or "")
            if not att_id or att_id in seen:
                continue
            accepted, reason = classify_attachment(att)
            if not accepted:
                print(f"[diag] attachment {att_id} skipped: {reason}")
                continue
            print(f"[diag] attachment {att_id} accepted: {reason}")
            seen.add(att_id)
            items.append(att)
    return items


def find_existing(att_id: str) -> Path | None:
    """Existing synced file for an attachment id (so we never re-download it)."""
    for suffix in SYNCED_SUFFIXES:
        candidate = GALLERY_DIR / f"{att_id}{suffix}"
        if candidate.is_file():
            return candidate
    return None


def save_webp(raw: bytes, dest: Path) -> None:
    """EXIF-rotate, downscale to MAX_WIDTH, and save as WebP (atomic replace)."""
    with Image.open(io.BytesIO(raw)) as opened:
        img = ImageOps.exif_transpose(opened)
        has_alpha = "transparency" in img.info or img.mode in ("RGBA", "LA", "PA")
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGBA" if has_alpha else "RGB")
        if img.width > MAX_WIDTH:
            new_height = max(1, round(img.height * MAX_WIDTH / img.width))
            img = img.resize((MAX_WIDTH, new_height), Image.Resampling.LANCZOS)
        tmp = dest.with_name(dest.name + ".tmp")
        img.save(tmp, format="WEBP", quality=WEBP_QUALITY)
        os.replace(tmp, dest)


def sync_attachment(att: dict[str, Any], headers: dict[str, str]) -> Path:
    """Download one attachment and store it in images/gallery/. Returns its path."""
    att_id = str(att["id"])
    filename = str(att.get("filename") or "").lower()
    ctype = str(att.get("content_type") or "").lower()

    raw = api_get(str(att["url"]), headers).content

    wants_gif = filename.endswith(".gif") or ctype == "image/gif"
    animated_gif = False
    if wants_gif:
        with Image.open(io.BytesIO(raw)) as img:
            animated_gif = bool(getattr(img, "is_animated", False)) and getattr(img, "n_frames", 1) > 1

    if animated_gif:
        # Keep animated GIFs exactly as-is (WebP conversion would flatten them here).
        dest = GALLERY_DIR / f"{att_id}.gif"
        tmp = dest.with_name(dest.name + ".tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, dest)
        return dest

    dest = GALLERY_DIR / f"{att_id}.webp"
    save_webp(raw, dest)
    return dest


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> int:
    token = (os.environ.get("DISCORD_BOT_TOKEN") or "").strip()
    channel_id = (os.environ.get("DISCORD_CHANNEL_ID") or "").strip()
    missing = [name for name, value in (("DISCORD_BOT_TOKEN", token), ("DISCORD_CHANNEL_ID", channel_id)) if not value]
    if missing:
        print(f"ERROR: missing required env var(s): {', '.join(missing)}", file=sys.stderr)
        return 1

    headers = {"Authorization": f"Bot {token}", "User-Agent": "1iSlyGallerySync/1.0"}

    # 1) Fetch EVERYTHING first. Any failure here aborts before any disk write.
    try:
        messages = fetch_all_messages(channel_id, headers)
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        print("Aborting: existing gallery left untouched.", file=sys.stderr)
        return 1

    # TEMPORARY: dump every fetched message so we can see what Discord actually returned.
    diagnose_messages(channel_id, messages)

    attachments = collect_image_attachments(messages)
    GALLERY_DIR.mkdir(parents=True, exist_ok=True)

    # 2) Sync attachments: skip existing files, download/convert the rest.
    entries: list[Path] = []
    keep_ids: set[str] = set()
    downloaded = skipped = failed = 0

    for att in attachments:
        att_id = str(att["id"])
        keep_ids.add(att_id)

        existing = find_existing(att_id)
        if existing is not None:
            skipped += 1
            entries.append(existing)
            continue

        try:
            dest = sync_attachment(att, headers)
            downloaded += 1
            entries.append(dest)
        except Exception as exc:  # noqa: BLE001 - one bad attachment must not abort the sync
            failed += 1
            print(f"WARNING: skipping attachment {att_id} ({att.get('filename')}): {exc}", file=sys.stderr)

    # 3) True mirror: delete synced files whose attachment id is gone from Discord.
    #    Only numeric-id .webp/.gif files inside images/gallery/ are eligible.
    #    Safety: if Discord yielded ZERO usable images, skip deletion entirely so an
    #    empty/misconfigured read can never wipe the existing gallery.
    deleted: list[str] = []
    if attachments:
        for path in sorted(GALLERY_DIR.iterdir()):
            if path.is_file() and path.suffix.lower() in SYNCED_SUFFIXES and path.stem.isdigit():
                if path.stem not in keep_ids:
                    path.unlink()
                    deleted.append(path.name)
            elif path.is_file() and path.name.endswith(".tmp"):
                path.unlink(missing_ok=True)
    else:
        print("[diag] 0 image attachments found -> stale-file deletion skipped to protect the existing gallery.")

    # 4) gallery.json: synced photos (newest-first) + the 8 starter photos.
    #    Safety: when Discord yielded zero usable images, leave gallery.json untouched
    #    so existing entries are never dropped by an empty/misconfigured read.
    old_content = GALLERY_JSON.read_text(encoding="utf-8") if GALLERY_JSON.is_file() else None
    json_changed = False
    if attachments:
        gallery: list[dict[str, str]] = [{"src": f"./images/gallery/{p.name}"} for p in entries]
        gallery.extend({"src": src} for src in STARTER_PHOTOS)
        new_content = json.dumps(gallery, ensure_ascii=False, indent=2) + "\n"
        json_changed = old_content != new_content
        if json_changed:
            tmp = GALLERY_JSON.with_name(GALLERY_JSON.name + ".tmp")
            tmp.write_text(new_content, encoding="utf-8")
            os.replace(tmp, GALLERY_JSON)
    else:
        gallery = []
        if old_content:
            try:
                parsed = json.loads(old_content)
                if isinstance(parsed, list):
                    gallery = parsed
            except ValueError:
                pass
        print("[diag] 0 image attachments found -> gallery.json left unchanged.")

    for src in STARTER_PHOTOS:
        if not (ROOT / src.lstrip("./")).is_file():
            print(f"WARNING: starter photo missing on disk: {src}", file=sys.stderr)

    print(
        f"Synced gallery: {len(messages)} message(s), {len(attachments)} image attachment(s) | "
        f"downloaded={downloaded} skipped={skipped} failed={failed} deleted={len(deleted)} | "
        f"gallery.json entries={len(gallery)} changed={json_changed}"
    )
    if deleted:
        print("Deleted: " + ", ".join(deleted))
    return 0


if __name__ == "__main__":
    sys.exit(main())
