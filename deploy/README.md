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
| `be.env` | `SECRET_KEY`, `GEMINI_API_KEY`, `S3_BUCKET`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `GOOGLE_SHEET_ID`, `GOOGLE_SERVICE_ACCOUNT_FILE=/secrets/google-service-account.json` |
| `secrets/google-service-account.json` | 구글 시트 키 (`chown 10001`, `chmod 400`) |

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

## 새 코드 올리기

PR이 main 에 병합된 뒤 서버에서 실행한다.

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
