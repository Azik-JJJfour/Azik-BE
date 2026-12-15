import io

from PIL import Image

from app import photos


def jpeg(w, h, **kw):
    out = io.BytesIO()
    # 무늬가 있어야 압축이 덜 돼서 실제 사진처럼 크다
    img = Image.effect_noise((w, h), 80).convert("RGB")
    img.save(out, "JPEG", quality=98, **kw)
    return out.getvalue()


def test_big_photo_is_resized_and_smaller():
    data = jpeg(4000, 3000)
    small, ext, ctype = photos.shrink(data, "jpg", "image/jpeg")
    img = Image.open(io.BytesIO(small))
    assert (ext, ctype, img.format) == ("jpg", "image/jpeg", "JPEG")
    assert max(img.size) == photos.MAX_SIDE and img.size == (1600, 1200)
    assert len(small) < len(data) / 3


def test_rotated_phone_photo_keeps_direction():
    # 폰이 세로로 찍으면 픽셀은 가로로 두고 EXIF에 '90도 돌려 보라'고 적는다
    exif = Image.Exif()
    exif[0x0112] = 6
    small, _, _ = photos.shrink(jpeg(4000, 3000, exif=exif), "jpg", "image/jpeg")
    img = Image.open(io.BytesIO(small))
    assert img.size == (1200, 1600)
    assert 0x0112 not in img.getexif()


def test_png_with_transparency_becomes_jpeg():
    out = io.BytesIO()
    Image.effect_noise((2400, 1800), 80).convert("RGBA").save(out, "PNG")
    small, ext, ctype = photos.shrink(out.getvalue(), "png", "image/png")
    assert (ext, ctype) == ("jpg", "image/jpeg")
    assert Image.open(io.BytesIO(small)).mode == "RGB"


def test_small_photo_and_unreadable_data_are_left_alone():
    out = io.BytesIO()
    Image.new("RGB", (800, 600), "orange").save(out, "JPEG")
    data = out.getvalue()
    assert photos.shrink(data, "jpg", "image/jpeg") == (data, "jpg", "image/jpeg")
    junk = b"\x89PNG\r\n\x1a\n" + b"0" * 100
    assert photos.shrink(junk, "png", "image/png") == (junk, "png", "image/png")


def test_public_url_uses_cdn_only_for_our_bucket(monkeypatch):
    monkeypatch.setattr(photos, "_S3_BASE", "https://bucket.s3.ap-southeast-2.amazonaws.com/")
    s3 = "https://bucket.s3.ap-southeast-2.amazonaws.com/photos/3/2026-12-15-lunch-ab12cd34.jpg"
    monkeypatch.setattr(photos, "PHOTO_BASE_URL", "")
    assert photos.public_url(s3) == s3
    monkeypatch.setattr(photos, "PHOTO_BASE_URL", "https://d123.cloudfront.net")
    assert photos.public_url(s3) == "https://d123.cloudfront.net/photos/3/2026-12-15-lunch-ab12cd34.jpg"
    assert photos.public_url("https://example.com/a.jpg") == "https://example.com/a.jpg"
