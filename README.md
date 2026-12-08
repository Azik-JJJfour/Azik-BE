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

## 실행

```bash
.venv/bin/uvicorn app.main:app --reload
```

http://localhost:8000/docs 에서 API를 눌러보며 확인할 수 있다.

## 테스트

```bash
createdb azik_test       # 처음 한 번. 테스트할 때마다 이 DB를 비우고 다시 채운다
.venv/bin/python -m pytest
```
