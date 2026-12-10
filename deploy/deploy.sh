#!/bin/sh
# 두 저장소의 main 을 받아 다시 빌드하고 띄운다. 서버에서 sudo 로 실행
set -eu
cd /opt/azik
for repo in Azik-BE Azik-MCP; do
  git -C "$repo" pull --ff-only
done
docker compose --env-file db.env -f Azik-BE/deploy/compose.yaml up -d --build --wait
# Caddyfile 은 다시 빌드되지 않으므로 새로 읽게 한다
docker compose --env-file db.env -f Azik-BE/deploy/compose.yaml up -d --force-recreate --no-deps caddy
docker image prune -f >/dev/null
