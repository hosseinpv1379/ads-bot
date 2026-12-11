from io import BytesIO

import pytest
from PIL import Image

from adsbot.domain.media import (
    MediaValidationError,
    validate_media_payload,
)


def make_image(width: int, height: int, image_format: str = "JPEG") -> bytes:
    stream = BytesIO()
    Image.new("RGB", (width, height), color=(40, 100, 180)).save(stream, format=image_format)
    return stream.getvalue()


def make_box(kind: bytes, payload: bytes) -> bytes:
    return (len(payload) + 8).to_bytes(4, "big") + kind + payload


def make_mp4(width: int = 640, height: int = 360, duration: int = 5) -> bytes:
    ftyp = make_box(b"ftyp", b"isom\x00\x00\x02\x00isom")
    mvhd = make_box(
        b"mvhd",
        b"\x00\x00\x00\x00" + b"\x00" * 8 + (1000).to_bytes(4, "big")
        + (duration * 1000).to_bytes(4, "big"),
    )
    hdlr = make_box(b"hdlr", b"\x00" * 8 + b"vide")
    tkhd = make_box(
        b"tkhd",
        (width << 16).to_bytes(4, "big") + (height << 16).to_bytes(4, "big"),
    )
    trak = make_box(b"trak", tkhd + make_box(b"mdia", hdlr))
    return ftyp + make_box(b"moov", mvhd + trak)


def test_valid_ad_photo_and_website_photo_are_accepted() -> None:
    ad_photo = validate_media_payload(make_image(640, 360), "photo")
    site_photo = validate_media_payload(make_image(150, 150, "PNG"), "website_photo")
    assert (ad_photo.mime_type, ad_photo.width, ad_photo.height) == ("image/jpeg", 640, 360)
    assert (site_photo.mime_type, site_photo.width, site_photo.height) == ("image/png", 150, 150)


@pytest.mark.parametrize(
    ("payload", "kind", "code"),
    [
        (make_image(639, 359), "photo", "MEDIA_AD_PHOTO_DIMENSIONS_INVALID"),
        (make_image(640, 480), "photo", "MEDIA_AD_PHOTO_DIMENSIONS_INVALID"),
        (make_image(149, 150), "website_photo", "MEDIA_WEBSITE_PHOTO_DIMENSIONS_INVALID"),
        (make_image(640, 360, "GIF"), "photo", "MEDIA_IMAGE_FORMAT_INVALID"),
        (b"not an image", "photo", "MEDIA_IMAGE_INVALID"),
        (b"x" * (5 * 1024 * 1024 + 1), "photo", "MEDIA_SIZE_INVALID"),
        (b"", "video", "MEDIA_SIZE_INVALID"),
        (b"not an mp4 file", "video", "MEDIA_VIDEO_INVALID"),
        (make_mp4(duration=2), "video", "MEDIA_VIDEO_DURATION_INVALID"),
        (make_mp4(width=640, height=480), "video", "MEDIA_VIDEO_DIMENSIONS_INVALID"),
    ],
)
def test_invalid_media_is_rejected_with_a_stable_code(
    payload: bytes, kind: str, code: str
) -> None:
    with pytest.raises(MediaValidationError, match=code):
        validate_media_payload(payload, kind)  # type: ignore[arg-type]


def test_valid_mp4_metadata_is_read() -> None:
    media = validate_media_payload(make_mp4(), "video")
    assert media.mime_type == "video/mp4"
    assert (media.width, media.height, media.duration) == (640, 360, 5)
