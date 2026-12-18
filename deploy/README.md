# 서버 배포

```
학생 ── HTTPS ──> EC2 Caddy(443) ┬─ /api → be(8000) ── db
                                 └─ /mcp → mcp(8001) ── be
```

비밀 값은 저장소가 아니라 서버의 `/opt/azik` 에만 둔다.

| 서버에만 있는 파일 | 내용 |
|---|---|
| `db.env` | `POSTGRES_USER=azik`, `POSTGRES_DB=azik`, `POSTGRES_PASSWORD` |
| `site.env` | `SITE_HOST=16-178-142-166.sslip.io` (비밀은 아니지만 서버마다 다름) |
| `be.env` | `SECRET_KEY`, `MASTER_PIN`(관리자용 마스터 PIN, 숫자 6자리. 모든 식당에 식당 PIN 대신 들어갈 수 있다. 없으면 꺼짐), `CLAUDE_API_KEY`(또는 `GEMINI_API_KEY`), `AI_PROVIDER`(`claude`/`gemini`, 없으면 클로드 열쇠가 있을 때 클로드), `S3_BUCKET`, `AWS_REGION`, `GOOGLE_SHEET_ID`, `GOOGLE_SERVICE_ACCOUNT_FILE=/secrets/google-service-account.json`, `PHOTO_BASE_URL`(사진 CDN 주소, 예: `https://d13t6tilwmbjew.cloudfront.net`. 없으면 S3 주소로 내보낸다), `DISCORD_FEEDBACK_URL`(새 의견을 알릴 디스코드 웹후크 주소. 배포 알림 `discord.url`과 다른 채널을 쓴다), `DISCORD_BOT_TOKEN`·`DISCORD_PUBLIC_KEY`·`DISCORD_CHANNEL_ID`(의견 알림에 반영·보류·차단 버튼을 달 때. 있으면 웹후크 대신 봇으로 보낸다) |
| `discord.url` | 배포 알림을 보낼 디스코드 웹훅 주소 (`chmod 600`) |
| `secrets/google-service-account.json` | 구글 시트 키 (`chown 10001`, `chmod 400`) |

S3 는 EC2 에 붙인 IAM 역할로 접근하므로 AWS 키를 두지 않는다.

## 처음 한 번

```bash
sudo -i
cd /opt/azik
git clone https://github.com/Azik-JJJfour/Azik-BE.git
git clone https://github.com/Azik-JJJfour/Azik-MCP.git
mkdir -p secrets
touch be.env && chmod 600 be.env   # 위 표의 값을 적는다
echo 'SITE_HOST=16-178-142-166.sslip.io' > site.env
Azik-BE/deploy/deploy.sh
docker exec azik-be-1 python -m app.seed   # 식당 링크와 PIN이 나온다. 꼭 적어 두고 공개된 곳에 올리지 않는다
echo '0 19 * * * root /opt/azik/Azik-BE/deploy/backup.sh' > /etc/cron.d/azik-backup   # 매일 새벽 4시(한국)
```

## 이미 올라간 큰 사진 줄이기 (한 번만)

새로 올리는 배식 사진은 올릴 때 긴 변 1600px로 줄어든다 (`app/photos.py`). 그 전에 올라간 폰 원본(3~4MB)은 아래로 한 번 줄인다. (2026-12-15에 한 번 줄였다)

```sh
sudo docker exec azik-be-1 python -m app.shrink_photos           # 무엇이 바뀔지만 보여준다
sudo docker exec azik-be-1 python -m app.shrink_photos --apply   # 실제로 줄인다
```

## 새 코드 올리기 (CI/CD)

PR이 `main` 에 병합되면 저절로 배포된다.

```
main 병합 → GitHub Actions 테스트 → 서버가 1분마다 확인 → DB 백업 → 배포 → 디스코드 알림
```

- 테스트가 실패한 커밋은 배포하지 않는다
- 배포에 실패하면 이전 버전으로 되돌린다. 그 커밋은 다시 시도하지 않으니 고쳐서 새로 병합한다
- 실패한 새 코드가 DB 구조(표·칸·제약)를 바꿨으면 DB도 배포 직전 백업으로 되돌린다. 이때 배포하던 몇 분 사이에 들어온 의견 등은 사라질 수 있고, 디스코드 알림에 그렇게 적힌다. 구조가 그대로면 DB는 건드리지 않는다
- 새 Caddyfile 은 띄우기 전에 검사한다. 틀렸으면 배포 실패로 보고 이전 버전으로 되돌린다
- 메뉴판 읽기(`/api/owner/menus/parse`)만 요청 크기를 110MB까지 받고(사진 10장 × 10MB), 나머지 주소는 20MB까지 받는다
- 서버가 GitHub 를 확인하러 나가는 방식이라 SSH 를 열거나 GitHub 에 서버 키를 넣지 않는다
- 배포 기록 보기: `journalctl -t azik-deploy`

처음 한 번 켜는 법 (디스코드 웹훅 주소는 비밀이므로 서버의 `discord.url` 에만 둔다):

```bash
echo '* * * * * root /opt/azik/Azik-BE/deploy/auto_deploy.py 2>&1 | logger -t azik-deploy' > /etc/cron.d/azik-deploy
```

잠시 끄려면 `/etc/cron.d/azik-deploy` 를 지운다. 직접 배포하려면:

```bash
sudo /opt/azik/Azik-BE/deploy/deploy.sh
```

## 주소 바꾸기

`sslip.io` 는 주소에 적힌 IP로 연결해 주는 무료 서비스다. 서버 IP가 바뀌거나 도메인을 사면 `site.env` 의 `SITE_HOST` 를 고치고
`deploy.sh` 를 다시 실행한다. Vercel 의 `VITE_API_BASE`, `VITE_MCP_URL` 도 같이 바꾼다.

## 백업 되돌리기

지금 DB 내용을 덮어쓰므로 조심한다.

```bash
sudo sh -c 'docker exec -i azik-db-1 pg_restore -U azik -d azik --clean --if-exists < /opt/azik/backups/파일이름.dump'
```

백업이 같은 서버에 있어서, 서버 자체가 사라지면 백업도 사라진다.
