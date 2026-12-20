#!/bin/sh
# DB를 /opt/azik/backups 에 저장하고 7일 지난 파일은 지운다. 서버의 cron 이 매일 실행
set -eu
umask 077
dir=/opt/azik/backups
mkdir -p "$dir"
out="$dir/azik-$(date +%Y%m%d-%H%M%S).dump"
# 실패하면 반쪽 파일이 백업처럼 남지 않게, 다 받은 뒤에 이름을 바꾼다
docker exec azik-db-1 pg_dump -U azik -Fc azik > "$out.part"
mv "$out.part" "$out"
find "$dir" -name 'azik-*.dump' -mtime +7 -delete
# 만든 파일 경로. 배포가 실패하면 auto_deploy.py 가 이 파일로 DB를 되돌린다
echo "$out"
