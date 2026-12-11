"""اعتبارسنجی مستقل از تلگرام برای عکس و ویدئوی تبلیغ."""

import struct
import warnings
from collections.abc import Iterator
from dataclasses import dataclass
from io import BytesIO
from typing import Literal

from PIL import Image, UnidentifiedImageError

MediaKind = Literal["photo", "video", "website_photo"]

_MAX_BYTES: dict[MediaKind, int] = {
    "photo": 5 * 1024 * 1024,
    "video": 20 * 1024 * 1024,
    "website_photo": 1024 * 1024,
}


def max_media_bytes(kind: MediaKind) -> int:
    return _MAX_BYTES[kind]


class MediaValidationError(ValueError):
    """Localized by code at the bot boundary; file contents stay out of logs."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class MediaInfo:
    mime_type: str
    width: int
    height: int
    duration: float | None = None


def validate_media_payload(data: bytes, kind: MediaKind) -> MediaInfo:
    if not data or len(data) > _MAX_BYTES[kind]:
        raise MediaValidationError("MEDIA_SIZE_INVALID")
    if kind == "video":
        try:
            width, height, duration = _mp4_metadata(data)
        except MediaValidationError:
            raise
        if width < 640 or height <= 0 or abs(width / height - 16 / 9) > 0.02:
            raise MediaValidationError("MEDIA_VIDEO_DIMENSIONS_INVALID")
        if not 3 <= duration <= 60:
            raise MediaValidationError("MEDIA_VIDEO_DURATION_INVALID")
        return MediaInfo("video/mp4", width, height, duration)

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data)) as image:
                image_format = image.format
                width, height = image.size
                image.verify()
    except (
        OSError,
        ValueError,
        UnidentifiedImageError,
        Image.DecompressionBombWarning,
        Image.DecompressionBombError,
    ):
        raise MediaValidationError("MEDIA_IMAGE_INVALID") from None
    if image_format not in {"JPEG", "PNG"}:
        raise MediaValidationError("MEDIA_IMAGE_FORMAT_INVALID")
    if kind == "website_photo":
        if width < 150 or height < 150:
            raise MediaValidationError("MEDIA_WEBSITE_PHOTO_DIMENSIONS_INVALID")
    elif width < 640 or height <= 0 or abs(width / height - 16 / 9) > 0.02:
        raise MediaValidationError("MEDIA_AD_PHOTO_DIMENSIONS_INVALID")
    mime = "image/jpeg" if image_format == "JPEG" else "image/png"
    return MediaInfo(mime, width, height)


def _boxes(data: bytes, start: int, end: int) -> Iterator[tuple[bytes, int, int]]:
    cursor = start
    while cursor + 8 <= end:
        size = struct.unpack_from(">I", data, cursor)[0]
        box_type = data[cursor + 4 : cursor + 8]
        header_size = 8
        if size == 1:
            if cursor + 16 > end:
                return
            size = struct.unpack_from(">Q", data, cursor + 8)[0]
            header_size = 16
        elif size == 0:
            size = end - cursor
        if size < header_size or cursor + size > end:
            return
        payload_start = cursor + header_size
        payload_end = cursor + size
        yield box_type, payload_start, payload_end
        cursor = payload_end


def _find_box(data: bytes, start: int, end: int, box_type: bytes) -> tuple[int, int] | None:
    return next(
        ((payload_start, payload_end) for name, payload_start, payload_end in _boxes(data, start, end)
         if name == box_type),
        None,
    )


def _mp4_metadata(data: bytes) -> tuple[int, int, float]:
    if len(data) < 12 or data[4:8] != b"ftyp":
        raise MediaValidationError("MEDIA_VIDEO_INVALID")
    moov = _find_box(data, 0, len(data), b"moov")
    if moov is None:
        raise MediaValidationError("MEDIA_VIDEO_METADATA_MISSING")
    moov_start, moov_end = moov
    movie_header = _find_box(data, moov_start, moov_end, b"mvhd")
    if movie_header is None:
        raise MediaValidationError("MEDIA_VIDEO_METADATA_MISSING")
    header_start, header_end = movie_header
    if header_start >= header_end:
        raise MediaValidationError("MEDIA_VIDEO_METADATA_INVALID")
    version = data[header_start]
    if version == 0 and header_end - header_start >= 20:
        timescale = struct.unpack_from(">I", data, header_start + 12)[0]
        duration = struct.unpack_from(">I", data, header_start + 16)[0]
    elif version == 1 and header_end - header_start >= 32:
        timescale = struct.unpack_from(">I", data, header_start + 20)[0]
        duration = struct.unpack_from(">Q", data, header_start + 24)[0]
    else:
        raise MediaValidationError("MEDIA_VIDEO_METADATA_INVALID")
    if timescale == 0:
        raise MediaValidationError("MEDIA_VIDEO_METADATA_INVALID")

    for box_type, track_start, track_end in _boxes(data, moov_start, moov_end):
        if box_type != b"trak":
            continue
        media = _find_box(data, track_start, track_end, b"mdia")
        if media is None:
            continue
        media_start, media_end = media
        handler = _find_box(data, media_start, media_end, b"hdlr")
        track_header = _find_box(data, track_start, track_end, b"tkhd")
        if handler is None or track_header is None:
            continue
        handler_start, handler_end = handler
        if handler_end - handler_start < 12 or data[handler_start + 8 : handler_start + 12] != b"vide":
            continue
        track_start, track_end = track_header
        if track_end - track_start < 8:
            continue
        width_raw, height_raw = struct.unpack_from(">II", data, track_end - 8)
        width, height = width_raw >> 16, height_raw >> 16
        return width, height, duration / timescale
    raise MediaValidationError("MEDIA_VIDEO_DIMENSIONS_MISSING")
