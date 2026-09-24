"""Evidence attachments for deal chat.

Uploads are the one place where users hand the server arbitrary bytes, so:
  * the extension must be on the allowlist,
  * images are re-encoded through Pillow, which strips EXIF and discards
    anything hidden alongside the pixels (a file that only pretends to be an
    image fails to open and is rejected),
  * files live in data/uploads, never under the static folder, and are served
    only through an authenticated route,
  * non-images always download rather than render.
"""
from __future__ import annotations

import hashlib
import io
import os
import re
import uuid

IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "webp", "gif"}
MIME_BY_EXTENSION = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
    "pdf": "application/pdf",
    "txt": "text/plain",
    "log": "text/plain",
    "csv": "text/csv",
    "json": "application/json",
}
MAX_IMAGE_EDGE = 2200
AVATAR_EDGE = 256
AVATAR_MAX_BYTES = 6 * 1024 * 1024
# A few KB of PNG can declare a gigapixel canvas, and decoding it is what
# costs memory. Screenshots are nowhere near this (8K is 33 million).
MAX_IMAGE_PIXELS = 40_000_000


class UploadError(Exception):
    pass


def _extension(filename: str) -> str:
    return (os.path.splitext(filename or "")[1] or "").lower().lstrip(".")


def safe_filename(filename: str) -> str:
    name = os.path.basename(filename or "").strip() or "file"
    name = re.sub(r"[^A-Za-z0-9._ -]", "_", name)
    return name[:120]


def _open_image(raw: bytes, label: str):
    """Decode an upload as an image, or refuse it. The canvas size is checked
    before any pixel is decoded, so an image bomb costs nothing to reject."""
    try:
        from PIL import Image, ImageOps
    except ImportError:                                   # pragma: no cover
        raise UploadError("Image support is unavailable on this server.")

    try:
        probe = Image.open(io.BytesIO(raw))
        width, height = probe.size
        if width * height > MAX_IMAGE_PIXELS:
            raise UploadError(f"{label}: that image is too large "
                              f"({width}x{height}).")
        probe.verify()                                    # structural check
        image = Image.open(io.BytesIO(raw))               # verify() exhausts it
        return ImageOps.exif_transpose(image)             # honour rotation, drop EXIF
    except UploadError:
        raise
    except Exception:
        raise UploadError(f"{label}: that is not a readable image.") from None


def _write(directory: str, name: str, data: bytes) -> None:
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, name), "wb") as handle:
        handle.write(data)


def _read(file_storage, label: str, limit: int, limit_text: str) -> bytes:
    """Read at most `limit` bytes; one more tells us the file is too big
    without holding an arbitrarily large body in memory."""
    raw = file_storage.read(limit + 1)
    if not raw:
        raise UploadError(f"{label}: the file is empty.")
    if len(raw) > limit:
        raise UploadError(f"{label} is too large - the limit is {limit_text}.")
    return raw


def store_avatar(file_storage, user_id: int, config) -> dict:
    """Square-cropped, re-encoded profile photo. Images only."""
    from PIL import Image, ImageOps

    original = safe_filename(getattr(file_storage, "filename", ""))
    if _extension(original) not in IMAGE_EXTENSIONS:
        raise UploadError("Profile photos must be a PNG, JPG, WEBP or GIF.")
    raw = _read(file_storage, original, AVATAR_MAX_BYTES, "6MB")

    image = _open_image(raw, original)
    try:
        image = ImageOps.fit(image.convert("RGB"), (AVATAR_EDGE, AVATAR_EDGE),
                             method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=88, optimize=True)
    except Exception:
        raise UploadError(f"{original}: that is not a readable image.") from None
    data = buffer.getvalue()

    stored_name = f"{int(user_id)}-{uuid.uuid4().hex[:12]}.jpg"
    _write(os.path.join(config.UPLOADS_DIR, "avatars"), stored_name, data)
    return {"stored_name": stored_name, "size": len(data), "mime": "image/jpeg",
            "sha256": hashlib.sha256(data).hexdigest()}


def avatar_path(stored_name: str, config) -> str:
    return os.path.join(config.UPLOADS_DIR, "avatars",
                        os.path.basename(stored_name or ""))


def store(file_storage, deal_id: int, config) -> dict:
    """Validate and persist one uploaded file. Returns a row for `attachments`."""
    original = safe_filename(getattr(file_storage, "filename", ""))
    extension = _extension(original)
    if not extension:
        raise UploadError(f"{original}: files need an extension.")
    if extension not in config.UPLOAD_ALLOWED:
        raise UploadError(
            f"{original}: .{extension} files are not allowed. Allowed: "
            + ", ".join("." + e for e in config.UPLOAD_ALLOWED))

    raw = _read(file_storage, original, int(config.UPLOAD_MAX_MB * 1024 * 1024),
                f"{config.UPLOAD_MAX_MB:g}MB")

    is_image = extension in IMAGE_EXTENSIONS
    if is_image:
        raw, extension = _sanitise_image(raw, extension, original)

    stored_name = f"{uuid.uuid4().hex}.{extension}"
    _write(os.path.join(config.UPLOADS_DIR, str(int(deal_id))), stored_name, raw)

    return {
        "filename": original,
        "stored_name": stored_name,
        "mime": MIME_BY_EXTENSION.get(extension, "application/octet-stream"),
        "kind": "image" if is_image else "file",
        "size": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def _sanitise_image(raw: bytes, extension: str, original: str):
    """Re-encode through Pillow so only real pixel data survives."""
    image = _open_image(raw, original)
    try:
        if max(image.size) > MAX_IMAGE_EDGE:
            image.thumbnail((MAX_IMAGE_EDGE, MAX_IMAGE_EDGE))
        buffer = io.BytesIO()
        if extension in ("jpg", "jpeg"):
            image.convert("RGB").save(buffer, format="JPEG", quality=88, optimize=True)
            return buffer.getvalue(), "jpg"
        image.convert("RGBA" if image.mode in ("RGBA", "LA", "P") else "RGB").save(
            buffer, format="PNG", optimize=True)
        return buffer.getvalue(), "png"
    except Exception:
        # A truncated file can pass verify() and only fail once decoded.
        raise UploadError(f"{original}: that is not a readable image.") from None


def remove(path: str) -> bool:
    """Delete a stored file; a file already gone is not an error."""
    try:
        os.remove(path)
        return True
    except OSError:
        return False


def path_for(row, config) -> str:
    return os.path.join(config.UPLOADS_DIR, str(row["deal_id"]),
                        os.path.basename(row["stored_name"]))
