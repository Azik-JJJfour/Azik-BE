# J4 백엔드

제주대 식당 메뉴 품절 확인 서비스의 서버 (Python FastAPI + PostgreSQL).
설계 문서: [`docs/api-spec.md`](docs/api-spec.md), [`docs/db-schema.md`](docs/db-schema.md)

## 처음 한 번

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
createdb azik            # 로컬 PostgreSQL 15 이상
.venv/bin/python -m app.seed   # 식당 3곳 + 고정 메뉴. 식당 링크와 PIN이 출력되니 꼭 적어둘 것
```

다른 DB를 쓰려면 `DATABASE_URL` 환경변수를 준다. 예: `DATABASE_URL=postgresql://user:pw@host/azik`

운영 서버에서는 식당 로그인 토큰용 비밀 열쇠 `SECRET_KEY`도 꼭 준다 (`python3 -c "import secrets; print(secrets.token_hex(32))"`로 만들기).
없으면 서버를 켤 때마다 열쇠가 바뀌어 식당이 다시 로그인해야 한다.

음식 사진을 올리려면 S3 설정이 필요하다: `S3_BUCKET`(`azik-food-photos-jnu`, 서울 지역, `photos/` 폴더만 공개 읽기), `AWS_REGION`(기본 `ap-northeast-2`), `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`.
접속 키 파일(`*accessKeys.csv`)은 깃에 올라가지 않게 막아 두었다. 절대 커밋하지 말 것.

제미나이(챗봇·메뉴판 읽기·의견 필터)를 쓰려면 `GEMINI_API_KEY`가 필요하다 (Google AI Studio에서 발급). 모델은 `GEMINI_MODEL`로 바꿀 수 있다 (기본 `gemini-3.5-flash`).
열쇠가 없거나 제미나이가 응답하지 않으면 챗봇·메뉴판 읽기는 `503`, 의견은 필터 없이 `pending`으로 저장된다.

이 열쇠들은 프로젝트 폴더의 `.env` 파일에 한 줄에 하나씩 적어 두면 편하다 (`.env`는 깃에 올라가지 않는다).

```
GEMINI_API_KEY=...
SECRET_KEY=...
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
