"""이미 S3에 올라간 큰 배식 사진을 한 번에 줄인다. 새로 올리는 사진은 올릴 때 줄어든다 (owner.upload_photo).

서버에서 실행한다 (S3 키와 DB 주소가 컨테이너 환경변수에 있다):
    sudo docker exec azik-be-1 python -m app.shrink_photos          # 무엇이 바뀔지만 보여준다
    sudo docker exec azik-be-1 python -m app.shrink_photos --apply  # 실제로 줄인다

서버 역할에는 S3 목록 보기(ListBucket) 권한이 없어서, DB에 적힌 사진 주소로 공개 사진을 받아 줄인다.
같은 이름에 줄인 사진을 다시 쓴다. 같은 사진이 작아질 뿐이라 브라우저·CDN에 남은 옛 파일이 보여도 문제가 없고,
DB의 주소를 바꾸지 않아도 된다.
"""
import sys
import urllib.request

import boto3

from app import photos
from app.db import connect
from app.owner import AWS_REGION, PHOTO_CACHE, S3_BUCKET


def main(apply: bool) -> None:
    if not S3_BUCKET:
        sys.exit("S3_BUCKET 환경변수가 없습니다.")
    base = f"https://{S3_BUCKET}.s3.{AWS_REGION}.amazonaws.com/"
    with connect() as conn:
        urls = sorted({r["image_url"] for r in conn.execute("SELECT image_url FROM food_photos")})
    s3 = boto3.client("s3", region_name=AWS_REGION)
    count = before = after = 0
    for url in urls:
        if not url.startswith(base):
            print(f"건너뜀 (이 버킷 사진이 아님): {url}")
            continue
        key = url[len(base):]
        with urllib.request.urlopen(url, timeout=30) as res:
            data, content_type = res.read(), res.headers.get("Content-Type", "image/jpeg")
        small, _, new_type = photos.shrink(data, "png" if content_type == "image/png" else "jpg", content_type)
        changed = len(small) < len(data)
        count += 1
        before += len(data)
        after += len(small) if changed else len(data)
        print(f"{key}: {len(data) / 1024:,.0f}KB → {(len(small) if changed else len(data)) / 1024:,.0f}KB")
        if apply:
            # 이름(확장자)은 그대로 두고 내용과 종류만 바꾼다. 브라우저는 확장자가 아니라 Content-Type을 따른다
            s3.put_object(Bucket=S3_BUCKET, Key=key, Body=small if changed else data,
                          ContentType=new_type if changed else content_type, CacheControl=PHOTO_CACHE)
    print(f"\n{count}장, {before / 1048576:,.1f}MB → {after / 1048576:,.1f}MB"
          + ("" if apply else "\n실제로 줄이려면 --apply 를 붙여 다시 실행하세요."))


if __name__ == "__main__":
    main("--apply" in sys.argv)
