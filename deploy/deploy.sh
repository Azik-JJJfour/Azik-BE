#!/bin/sh
# 두 저장소의 main 을 받아 다시 빌드하고 띄운다. 서버에서 sudo 로 실행
set -eu
cd /opt/azik
# auto_deploy.py 는 받을 커밋을 직접 골라 두고 NO_PULL=1 로 부른다
if [ -z "${NO_PULL:-}" ]; then
  for repo in Azik-BE Azik-MCP; do
    git -C "$repo" pull --ff-only
  done
fi
docker compose --env-file db.env -f Azik-BE/deploy/compose.yaml up -d --build --wait
# Caddyfile 은 다시 빌드되지 않으므로 새로 읽게 한다.
# 먼저 새 Caddyfile 을 검사한다. 틀렸으면 여기서 배포를 실패로 끝내서(auto_deploy.py 가 되돌린다) 사이트가 꺼지지 않게 한다
docker compose --env-file db.env -f Azik-BE/deploy/compose.yaml run --rm --no-deps caddy caddy validate --config /etc/caddy/Caddyfile
docker compose --env-file db.env -f Azik-BE/deploy/compose.yaml up -d --force-recreate --no-deps caddy
docker image prune -f >/dev/null
