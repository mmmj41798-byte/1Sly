#!/usr/bin/env python3
"""Sync the dedicated Discord gallery and avatar channels into the static site.

Card-free pipeline (100% free, no Cloudflare R2):
    Discord channels -> this script (GitHub Actions)
    -> images/gallery/ + gallery.json
    -> images/avatar.jpg + images/hero.jpg
    -> commit & push -> Cloudflare Pages auto-deploy

Safety rules:
  * Every Discord page is fetched BEFORE anything on disk is touched. Any API error
    aborts with a non-zero exit code and leaves the existing gallery intact.
  * Only attachment-id files inside images/gallery/ are ever deleted. The 8 starter
    photos in images/ are never touched.
  * gallery.json always ends with the 8 starter photos, so the gallery is never empty.
  * Avatar messages are read only from DISCORD_AVATAR_CHANNEL_ID and must be an exact
    ``avatar`` / ``افتار`` command with exactly one valid raster image attachment.
    Avatar images only update images/avatar.jpg and images/hero.jpg; they never enter
    images/gallery/ or gallery.json. Any failure leaves the current files unchanged.

Environment variables:
  DISCORD_BOT_TOKEN           Bot token (GitHub Secret)
  DISCORD_CHANNEL_ID          Gallery channel ID (GitHub Secret)
  DISCORD_AVATAR_CHANNEL_ID   Avatar channel ID (GitHub Secret, optional)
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
from PIL import Image, ImageOps, UnidentifiedImageError

ROOT = Path(__file__).resolve().parent.parent
GALLERY_DIR = ROOT / "images" / "gallery"
GALLERY_JSON = ROOT / "gallery.json"
AVATAR_DEST = ROOT / "images" / "avatar.jpg"
HERO_DEST = ROOT / "images" / "hero.jpg"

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

# Avatar/hero sync settings. Only one image from the avatar channel is used for both
# fixed site paths; image bytes never touch gallery.json or images/gallery/.
AVATAR_COMMANDS = {"avatar", "افتار"}
AVATAR_ALLOWED_MIME_TYPES = {"image/jpeg", "image/jpg", "image/png", "image/webp", "image/gif"}
AVATAR_ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP", "GIF"}
AVATAR_MAX_WIDTH = 1280
AVATAR_MAX_DIMENSION = 8192
AVATAR_MAX_PIXELS = 25_000_000
AVATAR_MAX_BYTES = 25 * 1024 * 1024
AVATAR_JPEG_QUALITY = 85
AVATAR_BACKGROUND = (27, 17, 28)

# Application flags (https://docs.discord.com/developers/resources/application#application-object-application-flags)
# Without one of these, Discord strips content/embeds/attachments/components from
# every message the bot did not send itself (including REST responses).
FLAG_MESSAGE_CONTENT = 1 << 18            # verified / 100+ servers
FLAG_MESSAGE_CONTENT_LIMITED = 1 << 19    # under 100 servers, toggleable via API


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


def _app_flags(app: dict[str, Any]) -> int:
    return int(app.get("flags") or 0) | int(app.get("flags_new") or 0)


def ensure_message_content_intent(headers: dict[str, str]) -> bool | None:
    """Return whether Message Content Intent is enabled, enabling it if needed.

    Without this intent Discord strips content and attachments from user messages
    in REST responses. Returns True when enabled, False when it is missing and
    could not be enabled automatically, or None if metadata could not be read.
    """
    app: dict[str, Any] | None = None
    last_error = ""
    for path in ("/oauth2/applications/@me", "/applications/@me"):
        try:
            resp = api_get(f"{API_BASE}{path}", headers)
            data = resp.json()
            if isinstance(data, dict):
                app = data
                break
        except (RuntimeError, ValueError) as exc:
            last_error = str(exc)

    if app is None:
        print(f"WARNING: could not verify Message Content Intent: {last_error}", file=sys.stderr)
        return None

    flags = int(app.get("flags") or 0)
    effective = _app_flags(app)
    if effective & (FLAG_MESSAGE_CONTENT | FLAG_MESSAGE_CONTENT_LIMITED):
        return True

    print("Message Content Intent is disabled; enabling it via Discord API...")
    new_flags = flags | FLAG_MESSAGE_CONTENT_LIMITED
    last_patch_error = ""
    for path in ("/applications/@me", "/oauth2/applications/@me"):
        try:
            resp = requests.patch(
                f"{API_BASE}{path}",
                headers=headers,
                json={"flags": new_flags},
                timeout=REQUEST_TIMEOUT,
            )
        except requests.RequestException as exc:
            last_patch_error = f"request failed: {exc}"
            continue
        if resp.status_code == 200:
            try:
                updated = resp.json()
            except ValueError:
                updated = {}
            updated_effective = _app_flags(updated) if isinstance(updated, dict) else 0
            if updated_effective & (FLAG_MESSAGE_CONTENT | FLAG_MESSAGE_CONTENT_LIMITED):
                print("Message Content Intent enabled.")
                return True
            last_patch_error = "Discord did not enable the intent flag"
        else:
            last_patch_error = f"HTTP {resp.status_code}: {resp.text[:200]}"

    print(
        "ERROR: Message Content Intent is disabled and could not be enabled automatically "
        f"({last_patch_error}). Enable it at https://discord.com/developers/applications "
        "-> your app -> Bot -> Privileged Gateway Intents -> Message Content Intent -> Save Changes.",
        file=sys.stderr,
    )
    return False


def collect_image_attachments(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """All unique image attachments across messages, newest-first."""
    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    for msg in messages:  # newest-first already
        for att in msg.get("attachments") or []:
            att_id = str(att.get("id") or "")
            if not att_id or att_id in seen:
                continue
            if not classify_attachment(att)[0]:
                continue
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
# Avatar / hero sync
# --------------------------------------------------------------------------- #
def is_avatar_image_attachment(att: dict[str, Any]) -> tuple[bool, str]:
    """Check that an attachment is an acceptable raster image for avatar sync.

    SVG and non-raster MIME types are rejected explicitly; Pillow still validates
    and decodes the actual bytes before anything is written.
    """
    filename = str(att.get("filename") or "").strip()
    lower_name = filename.lower()
    ctype = str(att.get("content_type") or "").split(";")[0].strip().lower()
    url = str(att.get("url") or "").strip()
    url_path = urlsplit(url).path.lower() if url else ""

    if not url:
        return False, "missing attachment url"
    if ctype in ("image/svg+xml", "image/svg") or lower_name.endswith(".svg") or url_path.endswith(".svg"):
        return False, "SVG files are not supported"
    if ctype:
        if ctype not in AVATAR_ALLOWED_MIME_TYPES:
            return False, f"unsupported content_type {ctype!r}"
    elif not (lower_name.endswith(IMAGE_EXTENSIONS) or url_path.endswith(IMAGE_EXTENSIONS)):
        return False, f"not an accepted raster image (filename={filename!r})"
    return True, "valid raster image attachment"


def find_avatar_candidate(messages: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, int, int]:
    """Return the newest valid avatar command attachment, plus command/ignored counts."""
    commands = 0
    ignored = 0
    for msg in messages:  # newest-first already
        author = msg.get("author") or {}
        if author.get("bot"):
            continue
        content = str(msg.get("content") or "").strip()
        if content not in AVATAR_COMMANDS:
            continue
        commands += 1
        attachments = msg.get("attachments") or []
        if len(attachments) != 1:
            ignored += 1
            continue
        att = attachments[0]
        if not isinstance(att, dict) or not is_avatar_image_attachment(att)[0]:
            ignored += 1
            continue
        return att, commands, ignored
    return None, commands, ignored


def process_avatar_image(raw: bytes) -> bytes:
    """Validate, decode, EXIF-correct, bound, and re-encode an avatar as JPEG."""
    if not raw:
        raise ValueError("empty image data")
    if len(raw) > AVATAR_MAX_BYTES:
        raise ValueError(f"image is larger than {AVATAR_MAX_BYTES} bytes")

    try:
        with Image.open(io.BytesIO(raw)) as opened:
            fmt = (opened.format or "").upper()
            if fmt not in AVATAR_ALLOWED_FORMATS:
                raise ValueError(f"unsupported image format {fmt or 'unknown'!r}")
            width, height = opened.size
            if width <= 0 or height <= 0:
                raise ValueError("invalid image dimensions")
            if width > AVATAR_MAX_DIMENSION or height > AVATAR_MAX_DIMENSION:
                raise ValueError(
                    f"image dimensions {width}x{height} exceed {AVATAR_MAX_DIMENSION}px limit"
                )
            if width * height > AVATAR_MAX_PIXELS:
                raise ValueError(
                    f"image pixel count {width * height} exceeds {AVATAR_MAX_PIXELS} limit"
                )
            opened.seek(0)
            opened.load()  # force full decode so corrupt/truncated images fail here
            img = ImageOps.exif_transpose(opened)
            has_alpha = "transparency" in img.info or img.mode in ("RGBA", "LA", "PA")
            if has_alpha:
                rgba = img.convert("RGBA")
                out = Image.new("RGB", rgba.size, AVATAR_BACKGROUND)
                out.paste(rgba, mask=rgba.getchannel("A"))
            elif img.mode != "RGB":
                out = img.convert("RGB")
            else:
                out = img.copy()
            if out.width > AVATAR_MAX_WIDTH:
                new_height = max(1, round(out.height * AVATAR_MAX_WIDTH / out.width))
                out = out.resize((AVATAR_MAX_WIDTH, new_height), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            out.save(buf, format="JPEG", quality=AVATAR_JPEG_QUALITY, optimize=True)
            jpeg_data = buf.getvalue()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError(f"invalid or corrupt image: {exc}") from exc

    with Image.open(io.BytesIO(jpeg_data)) as check:
        if (check.format or "").upper() != "JPEG":
            raise ValueError("converted image is not valid JPEG")
        check.verify()
    return jpeg_data


def apply_avatar_image(jpeg_data: bytes) -> list[str]:
    """Atomically update avatar.jpg and hero.jpg in place. Returns changed filenames."""
    changes: dict[Path, bytes | None] = {}
    for dest in (AVATAR_DEST, HERO_DEST):
        old = dest.read_bytes() if dest.is_file() else None
        if old != jpeg_data:
            changes[dest] = old
    if not changes:
        return []

    tmps: dict[Path, Path] = {}
    replaced: list[Path] = []
    try:
        for dest in changes:
            tmp = dest.with_name(dest.name + ".tmp")
            tmp.write_bytes(jpeg_data)
            tmps[dest] = tmp
        for dest, tmp in list(tmps.items()):
            os.replace(tmp, dest)
            replaced.append(dest)
    except Exception:
        # If the second replace fails after the first succeeds, restore the first.
        for dest in reversed(replaced):
            old = changes[dest]
            rollback = dest.with_name(dest.name + ".rollback.tmp")
            try:
                if old is None:
                    dest.unlink(missing_ok=True)
                else:
                    rollback.write_bytes(old)
                    os.replace(rollback, dest)
            finally:
                rollback.unlink(missing_ok=True)
        raise
    finally:
        for tmp in tmps.values():
            tmp.unlink(missing_ok=True)
    return [dest.name for dest in changes]


def sync_avatar_channel(avatar_channel_id: str, gallery_channel_id: str, headers: dict[str, str]) -> None:
    """Sync the newest valid avatar command image into avatar.jpg + hero.jpg."""
    if not avatar_channel_id:
        print("Avatar sync skipped: DISCORD_AVATAR_CHANNEL_ID is not set; current avatar/hero kept.")
        return
    if not avatar_channel_id.isdigit():
        print(
            "WARNING: DISCORD_AVATAR_CHANNEL_ID is invalid (must be numeric); "
            "avatar sync skipped, current avatar/hero kept.",
            file=sys.stderr,
        )
        return
    if avatar_channel_id == gallery_channel_id:
        print(
            "WARNING: DISCORD_AVATAR_CHANNEL_ID must differ from DISCORD_CHANNEL_ID; "
            "avatar sync skipped, current avatar/hero kept.",
            file=sys.stderr,
        )
        return

    try:
        messages = fetch_all_messages(avatar_channel_id, headers)
    except RuntimeError as exc:
        print(f"WARNING: avatar channel fetch failed; current avatar/hero kept: {exc}", file=sys.stderr)
        return

    candidate, commands, ignored = find_avatar_candidate(messages)
    if candidate is None:
        print(
            f"Synced avatar: messages scanned={len(messages)} | commands={commands} ignored={ignored} | "
            "updated=False (no valid avatar command image; current avatar/hero kept)"
        )
        return

    att_id = str(candidate.get("id") or "")
    try:
        raw = api_get(str(candidate["url"]), headers).content
        jpeg_data = process_avatar_image(raw)
        changed_files = apply_avatar_image(jpeg_data)
    except Exception as exc:  # noqa: BLE001 - avatar failure must never affect gallery sync
        print(
            f"WARNING: avatar image {att_id} ({candidate.get('filename')}) skipped; "
            f"current avatar/hero kept: {exc}",
            file=sys.stderr,
        )
        return

    updated = bool(changed_files)
    print(
        f"Synced avatar: messages scanned={len(messages)} | commands={commands} ignored={ignored} | "
        f"candidate={att_id} | updated={updated} changed_files={','.join(changed_files) if changed_files else 'none'}"
    )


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
    if not channel_id.isdigit():
        print("ERROR: DISCORD_CHANNEL_ID is invalid (must be a numeric Discord channel ID).", file=sys.stderr)
        return 1

    headers = {"Authorization": f"Bot {token}", "User-Agent": "1iSlyGallerySync/1.0"}

    # 0) Make sure Discord returns message content/attachments. Without
    #    MESSAGE_CONTENT the REST API returns empty content and attachments.
    intent_ok = ensure_message_content_intent(headers)
    if intent_ok is False:
        print("Aborting: existing gallery left untouched.", file=sys.stderr)
        return 1

    # 1) Fetch EVERYTHING first. Any failure here aborts before any disk write.
    try:
        messages = fetch_all_messages(channel_id, headers)
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        print("Aborting: existing gallery left untouched.", file=sys.stderr)
        return 1

    attachments = collect_image_attachments(messages)
    GALLERY_DIR.mkdir(parents=True, exist_ok=True)
    if not attachments:
        print("INFO: no image attachments found; stale-file deletion skipped and gallery.json left unchanged.")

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

    for src in STARTER_PHOTOS:
        if not (ROOT / src.lstrip("./")).is_file():
            print(f"WARNING: starter photo missing on disk: {src}", file=sys.stderr)

    print(
        f"Synced gallery: messages scanned={len(messages)}, image attachments={len(attachments)} | "
        f"downloaded={downloaded} skipped={skipped} failed={failed} deleted={len(deleted)} | "
        f"gallery.json entries={len(gallery)} changed={json_changed}"
    )

    avatar_channel_id = (os.environ.get("DISCORD_AVATAR_CHANNEL_ID") or "").strip()
    try:
        sync_avatar_channel(avatar_channel_id, channel_id, headers)
    except Exception as exc:  # noqa: BLE001 - keep gallery sync working regardless of avatar issues
        print(f"WARNING: avatar sync failed; current avatar/hero kept: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
