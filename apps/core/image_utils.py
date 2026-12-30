"""Shared image validation, decompression-bomb protection, and metadata stripping."""
from __future__ import annotations

import io
import threading
import uuid

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from PIL import Image, ImageOps, UnidentifiedImageError

ALLOWED_IMAGE_FORMATS: dict[str, tuple[str, str]] = {
    "JPEG": ("jpg", "image/jpeg"),
    "PNG": ("png", "image/png"),
    "WEBP": ("webp", "image/webp"),
}

_PILLOW_PIXEL_LIMIT_LOCK = threading.Lock()
_LANCZOS = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)


def _read_uploaded_bytes(uploaded_file, max_bytes: int) -> bytes:
    """Read uploaded image bytes while enforcing a strict maximum byte size."""
    if uploaded_file is None:
        raise ValidationError("No image file was provided.")

    declared_size = getattr(uploaded_file, "size", None)
    if isinstance(declared_size, int) and declared_size > max_bytes:
        max_mb = max_bytes / (1024 * 1024)
        raise ValidationError(f"Image file is too large (maximum {max_mb:.1f} MB).")

    if hasattr(uploaded_file, "seek"):
        try:
            uploaded_file.seek(0)
        except OSError:
            pass

    data = uploaded_file.read(max_bytes + 1)
    if not data:
        raise ValidationError("Uploaded image file is empty.")
    if len(data) > max_bytes:
        max_mb = max_bytes / (1024 * 1024)
        raise ValidationError(f"Image file is too large (maximum {max_mb:.1f} MB).")
    return data


def _prepare_clean_image(img: Image.Image, target_format: str) -> Image.Image:
    """Normalize color mode and rebuild pixel buffer so EXIF/ICC/comment metadata is stripped."""
    if target_format == "JPEG":
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            background = Image.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.split()[-1])
            img = background
        elif img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
    elif target_format == "PNG":
        if img.mode == "P" and "transparency" in img.info:
            img = img.convert("RGBA")
        elif img.mode not in ("RGB", "RGBA", "L", "LA"):
            img = img.convert("RGBA" if "A" in img.mode else "RGB")
    elif target_format == "WEBP":
        if img.mode == "P" and "transparency" in img.info:
            img = img.convert("RGBA")
        elif img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGBA" if "A" in img.mode else "RGB")

    # Reconstruct a brand-new Image from raw pixel bytes to guarantee zero metadata survives.
    return Image.frombytes(img.mode, img.size, img.tobytes())


def validate_and_sanitize_image(
    uploaded_file,
    *,
    max_bytes: int = 5 * 1024 * 1024,
    max_width: int = 2048,
    max_height: int = 2048,
    max_pixels: int = 16_000_000,
) -> tuple[ContentFile, str]:
    """Validate an uploaded image and re-encode it stripped of EXIF/ICC/comment metadata.

    Allows only JPEG, PNG, and WEBP. Rejects SVG, TIFF, EPS, PSD, HTML, polyglots,
    oversized files, and decompression bombs. Returns ``(ContentFile, mime_type)``.
    """
    raw_bytes = _read_uploaded_bytes(uploaded_file, max_bytes=max_bytes)

    with _PILLOW_PIXEL_LIMIT_LOCK:
        previous_max_pixels = Image.MAX_IMAGE_PIXELS
        Image.MAX_IMAGE_PIXELS = max_pixels
        try:
            with Image.open(io.BytesIO(raw_bytes)) as opened:
                img_format = (opened.format or "").upper()
                if img_format not in ALLOWED_IMAGE_FORMATS:
                    raise ValidationError(
                        "Unsupported image format. Please upload a JPEG, PNG, or WEBP image."
                    )

                width, height = opened.size
                if width <= 0 or height <= 0 or (width * height) > max_pixels:
                    raise ValidationError("Image dimensions exceed allowed limits.")

                opened.load()
                transposed = ImageOps.exif_transpose(opened)
                transposed.thumbnail((max_width, max_height), _LANCZOS)
                clean_img = _prepare_clean_image(transposed, img_format)
        except (Image.DecompressionBombError, UnidentifiedImageError, OSError, ValueError) as exc:
            raise ValidationError(
                "Invalid or unsupported image file. Please upload a valid JPEG, PNG, or WEBP image."
            ) from exc
        finally:
            Image.MAX_IMAGE_PIXELS = previous_max_pixels

    ext, mime_type = ALLOWED_IMAGE_FORMATS[img_format]
    buf = io.BytesIO()
    save_kwargs: dict[str, object] = {}
    if img_format == "JPEG":
        save_kwargs = {"quality": 85, "optimize": True}
    elif img_format == "PNG":
        save_kwargs = {"optimize": True}
    elif img_format == "WEBP":
        save_kwargs = {"quality": 85, "method": 4}

    try:
        clean_img.save(buf, format=img_format, **save_kwargs)
    except (OSError, ValueError) as exc:
        raise ValidationError("Could not process the uploaded image.") from exc

    output_bytes = buf.getvalue()
    if len(output_bytes) > max_bytes:
        max_mb = max_bytes / (1024 * 1024)
        raise ValidationError(f"Processed image exceeds the maximum size of {max_mb:.1f} MB.")

    filename = f"{uuid.uuid4().hex}.{ext}"
    return ContentFile(output_bytes, name=filename), mime_type
