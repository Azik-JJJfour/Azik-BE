"""이미 S3에 올라간 큰 배식 사진을 한 번에 줄인다. 새로 올리는 사진은 올릴 때 줄어든다 (owner.upload_photo).

서버에서 실행한다 (S3 키가 컨테이너 환경변수에 있다):
    sudo docker exec azik-be-1 python -m app.shrink_photos          # 무엇이 바뀔지만 보여준다
    sudo docker exec azik-be-1 python -m app.shrink_photos --apply  # 실제로 줄인다

같은 이름에 줄인 사진을 다시 쓴다. 같은 사진이 작아질 뿐이라 브라우저에 남은 옛 파일이 보여도 문제가 없고,
DB의 주소를 바꾸지 않아도 된다. 이미 작은 사진은 내용은 두고 캐시 설정만 붙인다.
"""
import sys

import boto3

from app import photos
from app.owner import AWS_REGION, PHOTO_CACHE, S3_BUCKET

PREFIX = "photos/"


def main(apply: bool) -> None:
    if not S3_BUCKET:
        sys.exit("S3_BUCKET 환경변수가 없습니다.")
    s3 = boto3.client("s3", region_name=AWS_REGION)
    before = after = count = 0
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=S3_BUCKET, Prefix=PREFIX):
        for obj in page.get("Contents", []):
            key, size = obj["Key"], obj["Size"]
            head = s3.head_object(Bucket=S3_BUCKET, Key=key)
            content_type = head.get("ContentType", "image/jpeg")
            ext = "png" if content_type == "image/png" else "jpg"
            data = s3.get_object(Bucket=S3_BUCKET, Key=key)["Body"].read()
            small, _, new_type = photos.shrink(data, ext, content_type)
            changed = len(small) < size
            if not changed and head.get("CacheControl") == PHOTO_CACHE:
                continue
            count += 1
            before += size
            after += len(small) if changed else size
            print(f"{key}: {size / 1024:,.0f}KB → {(len(small) if changed else size) / 1024:,.0f}KB"
                  + ("" if changed else " (캐시 설정만)"))
            if apply:
                # 이름(확장자)은 그대로 두고 내용과 종류만 바꾼다. png였던 사진도 브라우저는 Content-Type을 따른다
                s3.put_object(Bucket=S3_BUCKET, Key=key, Body=small if changed else data,
                              ContentType=new_type if changed else content_type, CacheControl=PHOTO_CACHE)
    print(f"\n{count}장, {before / 1048576:,.1f}MB → {after / 1048576:,.1f}MB"
          + ("" if apply else "\n실제로 줄이려면 --apply 를 붙여 다시 실행하세요."))


if __name__ == "__main__":
    main("--apply" in sys.argv)
