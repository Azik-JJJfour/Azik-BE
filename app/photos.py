"""배식 사진을 학생 화면에 알맞은 크기로 줄인다.

폰 원본(3~4MB)을 그대로 두면 학생 화면에서 한 장에 몇 초씩 걸린다. 긴 변을 MAX_SIDE로 줄이고 JPEG로 다시 저장하면
보통 200~400KB가 된다. 화면에서는 가장 커도 폭 1120px 정도로 보이므로 1600px이면 레티나에서도 충분하다.
"""
import io
import os

from PIL import Image, ImageOps, UnidentifiedImageError

MAX_SIDE = 1600
QUALITY = 82
# 사진을 내보낼 CDN 주소 (CloudFront, 예: https://d123.cloudfront.net). 없으면 S3 주소를 그대로 쓴다.
# DB에는 S3 주소를 저장해 두고, 학생·식당에게 돌려줄 때만 앞부분을 CDN 주소로 바꾼다 (예전 사진도 같이 바뀐다)
PHOTO_BASE_URL = os.environ.get("PHOTO_BASE_URL", "").rstrip("/")
_S3_BASE = f"https://{os.environ.get('S3_BUCKET')}.s3.{os.environ.get('AWS_REGION', 'ap-northeast-2')}.amazonaws.com/"


def public_url(url: str) -> str:
    """S3 사진 주소를 CDN 주소로 바꾼다. CDN이 없거나 다른 곳의 주소면 그대로 둔다."""
    if PHOTO_BASE_URL and url.startswith(_S3_BASE):
        return f"{PHOTO_BASE_URL}/{url[len(_S3_BASE):]}"
    return url


# 이보다 작고 이미 충분히 작은 사진은 다시 압축하지 않는다 (화질만 떨어진다)
SMALL_BYTES = 400 * 1024


def shrink(data: bytes, ext: str, content_type: str) -> tuple[bytes, str, str]:
    """사진을 줄여 (내용, 확장자, 종류)를 돌려준다. 읽지 못하거나 이미 작은 사진이면 받은 그대로 돌려준다."""
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except (UnidentifiedImageError, OSError):
        return data, ext, content_type
    if len(data) <= SMALL_BYTES and max(img.size) <= MAX_SIDE:
        return data, ext, content_type
    # 폰 사진은 돌려 찍은 방향이 EXIF에만 적혀 있다. 픽셀을 실제로 돌려 놓고 EXIF(위치 정보 포함)는 버린다
    img = ImageOps.exif_transpose(img)
    img.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
    if img.mode != "RGB":
        # 투명한 부분이 있는 png는 흰 바탕에 얹는다 (JPEG에는 투명이 없다)
        rgba = img.convert("RGBA")
        img = Image.new("RGB", rgba.size, "white")
        img.paste(rgba, mask=rgba.split()[3])
    out = io.BytesIO()
    img.save(out, "JPEG", quality=QUALITY, optimize=True, progressive=True)
    return out.getvalue(), "jpg", "image/jpeg"
