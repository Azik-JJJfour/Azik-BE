<p align="center">
  <img src="https://raw.githubusercontent.com/Azik-JJJfour/.github/main/profile/images/hero.png" alt="JBOB" width="560">
</p>

# Azik-BE

**JBOB의 서버**입니다. JBOB은 제주대 학생식당 네 곳의 오늘 메뉴, 품절, 대체 메뉴를 식당이 직접 올리고 학생이 바로 보는 서비스예요.
서비스 소개와 전체 구조는 [조직 README](https://github.com/Azik-JJJfour)에 있습니다.

| 저장소 | 하는 일 |
|---|---|
| [Azik-FE](https://github.com/Azik-JJJfour/Azik-FE) | 학생·식당 웹 화면, Claude 대화 속 JBOB 카드 |
| **Azik-BE** (여기) | 메뉴·품절·의견 API, AI 연동, 운영 도구, 서버 배포 |
| [Azik-MCP](https://github.com/Azik-JJJfour/Azik-MCP) | Claude·ChatGPT 같은 AI 앱이 JBOB을 부르는 MCP 서버 |

Python FastAPI + PostgreSQL. 하는 일:

- 식당별 메뉴·품절·긴급 공지·배식 사진(S3 + CloudFront), 끼니별 운영 시간
- 식당 로그인(식당 전용 링크 + PIN), 주간 식단표 사진을 AI로 읽어 메뉴 초안 만들기
- JBOB 채팅(하루 한도, 봇 확인), 메뉴 이름 번역, 학생 의견 욕설 필터 (Claude 또는 Gemini)
- 학생 의견·평가를 디스코드(반영·보류·차단 버튼)와 구글 시트로 운영진에게 보내기, 식당 리포트
- 푸시 알림(Firebase), 자동 배포·DB 백업 ([`deploy/`](deploy/README.md))

설계 문서: [`docs/api-spec.md`](docs/api-spec.md), [`docs/db-schema.md`](docs/db-schema.md)

## 처음 한 번

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
createdb azik            # 로컬 PostgreSQL 15 이상
.venv/bin/python -m app.seed   # 식당 4곳 + 고정 메뉴. 식당 링크와 PIN이 출력되니 꼭 적어둘 것 (다시 실행하면 위치·운영 시간만 맞춤)
```

다른 DB를 쓰려면 `DATABASE_URL` 환경변수를 준다. 예: `DATABASE_URL=postgresql://user:pw@host/azik`

운영 서버에서는 식당 로그인 토큰용 비밀 열쇠 `SECRET_KEY`도 꼭 준다 (`python3 -c "import secrets; print(secrets.token_hex(32))"`로 만들기).
없으면 서버를 켤 때마다 열쇠가 바뀌어 식당이 다시 로그인해야 한다.

음식 사진을 올리려면 S3 설정이 필요하다: `S3_BUCKET`(운영은 `azik-food-photos-syd`, 시드니 지역, `photos/` 폴더만 공개 읽기), `AWS_REGION`(운영은 `ap-southeast-2`. 비우면 `ap-northeast-2`), `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`. 접근 키는 로컬 개발에서만 쓴다. 운영 서버(EC2, 시드니)는 인스턴스에 붙인 IAM 역할로 접근해서 키를 두지 않고, 이 역할은 버킷의 `photos/` 아래에만 쓸 수 있다.

메뉴판 읽기(`POST /api/owner/menus/parse`)에 들어온 사진·글과 AI 초안은 같은 버킷의 `photos/parse-logs/식당id/날짜/시각-무작위/` 아래에 남는다. 서버 IAM 역할이 `photos/` 아래에만 쓸 수 있어서 여기에 둔다. `photos/`는 공개 읽기지만 폴더 이름 끝의 무작위 32글자 때문에 주소를 짐작할 수 없고, 버킷 목록은 공개가 아니다. 메뉴가 엉뚱한 끼니로 들어갔을 때 원인을 찾는 용도라, 버킷 수명 주기 규칙으로 `photos/parse-logs/`를 30일 뒤 지운다.
접속 키 파일(`*accessKeys.csv`)은 깃에 올라가지 않게 막아 두었다. 절대 커밋하지 말 것.

챗봇·메뉴판 읽기·의견 필터는 클로드나 제미나이 중 하나를 쓴다 (묻는 내용은 `app/ai.py`, 호출은 `app/claude.py`·`app/gemini.py`).
`AI_PROVIDER`에 `claude` 또는 `gemini`를 적어 고른다. 안 적으면 `CLAUDE_API_KEY`가 있을 때 클로드, 없으면 제미나이를 쓴다.

- 클로드: `CLAUDE_API_KEY`가 필요하다 (Claude Console에서 발급). 비용을 줄이려고 메뉴판 읽기는 `CLAUDE_MODEL`(기본 `claude-opus-5-5`, 충분히 생각), 챗봇·의견 필터는 `CLAUDE_LIGHT_MODEL`(기본 `claude-haiku-5-5`, 짧게 생각)로 묻는다. 큰 모델이 거절하면 서버가 다른 클로드 모델로 다시 묻는다.
- 제미나이: `GEMINI_API_KEY`가 필요하다 (Google AI Studio에서 발급). 모델은 `GEMINI_MODEL`로 바꿀 수 있다. 쉼표로 여러 개를 적으면 앞 모델이 붐비거나 한도가 찼을 때 다음 모델로 넘어간다 (기본 `gemini-3.5-flash,gemini-3.6-flash,gemini-3.8-flash,gemini-3.5-flash-lite`).

열쇠가 없거나 AI가 응답하지 않으면 챗봇·메뉴판 읽기는 `503`, 의견은 필터 없이 `pending`으로 저장된다.

챗봇 하루 한도가 비정상적으로 빨리 줄면(10분에 50개, `CHAT_RUSH_PER_10MIN`) 그날은 봇 확인을 거치게 하려면 Cloudflare Turnstile 열쇠가 필요하다.
Cloudflare 대시보드 → Turnstile에서 위젯을 만들고(호스트 이름에 화면 주소를 넣는다) `TURNSTILE_SITE_KEY`, `TURNSTILE_SECRET_KEY`를 적는다. 둘 중 하나라도 없으면 봇 확인 없이 돈다.
봇 확인만 빌려 쓰는 바깥 서비스라서, 서버나 화면을 Cloudflare로 옮기지 않아도 된다.

구글 시트(관리자가 의견을 보고 보류·반영을 고르는 곳)를 쓰려면:

1. Google Cloud 콘솔에서 프로젝트를 만들고 **Google Sheets API**를 켠다
2. 서비스 계정을 만들고 JSON 키를 내려받아 프로젝트 폴더에 `google-service-account.json`으로 둔다 (깃에 올라가지 않는다)
3. 시트를 만들고 1행에 `id · 접수 시각 · 종류 · 식당 · 끼니 · 내용 · 경로 · 상태`를 적는다. H열(상태)에 드롭다운 `대기 / 차단 / 보류 / 반영`을 걸어 둔다
4. 시트를 서비스 계정 이메일(`...@...iam.gserviceaccount.com`)에 **편집자**로 공유한다
5. `GOOGLE_SHEET_ID`(시트 주소의 `/d/`와 `/edit` 사이)와 `GOOGLE_SERVICE_ACCOUNT_FILE`을 `.env`에 적는다

둘 중 하나라도 없으면 시트 없이 돈다 (의견 저장은 그대로 된다).

새 의견을 디스코드로 바로 받으려면 (의견이 들어올 때마다 종류·식당·끼니·내용과 시트 링크가 올라온다. 욕설로 막힌 의견은 '차단됨'을 붙여서):

- 알림만: 채널 설정 → 연동 → 웹후크에서 주소를 만들어 `DISCORD_FEEDBACK_URL`에 적는다
- 버튼(반영·보류·차단)으로 바로 처리: Discord Developer Portal에서 앱을 만들고 봇을 서버에 초대한 뒤 `DISCORD_BOT_TOKEN`(봇 토큰, 비밀), `DISCORD_PUBLIC_KEY`(공개 키), `DISCORD_CHANNEL_ID`(알림 채널 ID)를 적는다. 포털의 Interactions Endpoint URL에는 `https://<서버 주소>/api/discord/interactions`를 넣는다. 버튼을 누르면 DB와 시트의 상태가 같이 바뀐다. 운영진만 보는 비공개 채널을 쓴다 (채널을 볼 수 있으면 누구나 버튼을 누를 수 있다)

봇 설정이 있으면 봇으로, 없으면 웹후크로 보낸다. 둘 다 없으면 보내지 않는다.

푸시 알림(#102, Firebase Cloud Messaging)을 보내려면 `FIREBASE_PROJECT_ID`(Firebase 프로젝트 ID)를 적는다. 서비스 계정 파일은 `FIREBASE_SERVICE_ACCOUNT_FILE`, 없으면 `GOOGLE_SERVICE_ACCOUNT_FILE`을 쓴다. 그 서비스 계정에 'Firebase Cloud Messaging API 관리자' 역할을 준다. 둘 중 하나라도 없으면 알림 없이 돈다.

이 열쇠들은 프로젝트 폴더의 `.env` 파일에 한 줄에 하나씩 적어 두면 편하다 (`.env`는 깃에 올라가지 않는다).

```
AI_PROVIDER=claude
CLAUDE_API_KEY=...
GEMINI_API_KEY=...
SECRET_KEY=...
# 관리자용 마스터 PIN (숫자 6자리, 없으면 꺼짐)
MASTER_PIN=...
TURNSTILE_SITE_KEY=...
TURNSTILE_SECRET_KEY=...
GOOGLE_SHEET_ID=...
GOOGLE_SERVICE_ACCOUNT_FILE=google-service-account.json
DISCORD_FEEDBACK_URL=...
DISCORD_BOT_TOKEN=...
DISCORD_PUBLIC_KEY=...
DISCORD_CHANNEL_ID=...
FIREBASE_PROJECT_ID=...
```

## 실행

```bash
set -a; source .env; set +a      # .env의 값을 이 터미널에 불러온다 (터미널을 새로 열 때마다)
.venv/bin/uvicorn app.main:app --reload
```

http://localhost:8000/docs 에서 API를 눌러보며 확인할 수 있다.

## 테스트

```bash
createdb azik_test       # 처음 한 번. 테스트할 때마다 이 DB를 비우고 다시 채운다
.venv/bin/python -m pytest
```
