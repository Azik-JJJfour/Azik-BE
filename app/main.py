import asyncio
import json
import os
import secrets
from contextlib import asynccontextmanager
from datetime import date, timedelta
from typing import Literal
from urllib.parse import urlencode
from urllib.request import urlopen
from uuid import UUID

import psycopg
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Query, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator

from app import ai, discord, i18n, photos as photo_files, push, seed, sheets
from app.db import DB, MEAL_HOURS_SQL, connect, init_schema, today
from app.owner import PinDenied, router as owner_router

MealType = Literal["simple", "breakfast", "lunch", "lunch2", "dinner"]


@asynccontextmanager
async def lifespan(app):
    init_schema()
    seed.sync_details()  # seed.py 의 위치·안내·운영 시간을 배포만 해도 반영
    i18n.save_official()  # 교수회관 메뉴판의 공식 영·중·일 이름
    with connect() as db:
        forget_old_chats(db)
    # 1분마다 끝난 끼니의 리포트를 만들고 사장님 알림(리포트·메뉴 미등록)을 보낸다. 리포트는 Firebase 설정이 없어도 만든다 (알림만 안 간다)
    # 테스트는 정해진 시각으로 push.tick을 직접 부르므로 BACKGROUND_TICK=0으로 끈다
    pusher = asyncio.create_task(push.run_forever()) if os.environ.get("BACKGROUND_TICK") != "0" else None
    yield
    if pusher:
        pusher.cancel()


app = FastAPI(title="J4 API", lifespan=lifespan)
# 로그인 토큰은 쿠키가 아니라 Authorization 헤더로 오므로 모든 주소를 열어도 된다
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
app.include_router(owner_router)
app.include_router(discord.router)


@app.exception_handler(psycopg.DataError)
def bad_value(request, exc):
    # 너무 큰 번호, NUL 글자처럼 DB가 담을 수 없는 값. 서버 잘못(500)이 아니라 입력 잘못(400)으로 답한다
    return JSONResponse({"detail": "입력값이 올바르지 않습니다."}, status_code=400)


@app.exception_handler(PinDenied)
def pin_denied(request, exc):
    return JSONResponse({"detail": exc.detail, **exc.extra}, status_code=exc.status_code, headers=exc.headers)


def _ask_later(tasks: BackgroundTasks, tr: i18n.Lookup):
    """아직 번역이 없는 글은 이번엔 한국어로 보내고, 답을 보낸 뒤 번역을 건다."""
    for kind, texts in tr.missing().items():
        tasks.add_task(i18n.ensure, texts, kind)


@app.get("/api/cafeterias")
def list_cafeterias(tasks: BackgroundTasks, lang: i18n.Lang | None = None, db=DB):
    rows = db.execute(
        f"SELECT id, name, menu_fixed, meal_types, close_time, open_weekdays, location, directions, info, {MEAL_HOURS_SQL} FROM cafeterias ORDER BY id"
    ).fetchall()
    for r in rows:
        r["close_time"] = r["close_time"].strftime("%H:%M")
    # 화면은 meal_hours의 요일로 '운영 중'을 정하므로, 오늘 쉬는 끼니는 오늘 요일을 뺀다. 식당이 오늘 메뉴를 올렸으면 여는 것이다
    day = today()
    served = {(m["cafeteria_id"], m["meal_type"]) for m in db.execute("SELECT cafeteria_id, meal_type FROM menu_items WHERE date = %s", (day,))}
    for r in rows:
        for h in r["meal_hours"]:
            if seed.off_note(r["name"], day, h["meal_type"]) and (r["id"], h["meal_type"]) not in served:
                h["weekdays"] = [w for w in h["weekdays"] if w != day.isoweekday()]
    if lang:
        # 번역은 *_tr 칸에 따로 넣는다. 원문은 그대로 두어 한국어 이름을 함께 보여줄 수 있게 한다
        tr = i18n.Lookup(db, lang, {"text": i18n.cafeteria_texts(db)})
        for r in rows:
            r |= {"name_tr": tr.name(r["name"]), "location_tr": tr.name(r["location"]),
                  "directions_tr": tr.name(r["directions"]), "info_tr": [tr.name(x) for x in r["info"]]}
            for h in r["meal_hours"]:
                h |= {"price_label_tr": tr.name(h["price_label"]), "note_tr": tr.name(h["note"])}
        _ask_later(tasks, tr)
    return rows


@app.get("/api/menus")
def get_menus(
    tasks: BackgroundTasks,
    day: date | None = Query(None, alias="date"),
    start: date | None = Query(None, alias="from"),
    end: date | None = Query(None, alias="to"),
    cafeteria_id: int | None = None,
    meal_type: MealType | None = None,
    lang: i18n.Lang | None = None,
    db=DB,
):
    if start or end:
        if day or not (start and end):
            raise HTTPException(400, "기간은 from과 to를 함께 써야 하고, date와 같이 쓸 수 없습니다.")
        if not 0 <= (end - start).days < 14:
            raise HTTPException(400, "기간은 from ≤ to, 최대 14일입니다.")
    else:
        start = end = day or today()

    p = {"start": start, "end": end, "cid": cafeteria_id, "meal": meal_type}
    cafeterias = db.execute(
        "SELECT id, name, meal_types, open_weekdays FROM cafeterias WHERE %(cid)s::int IS NULL OR id = %(cid)s ORDER BY id", p
    ).fetchall()
    # date가 NULL인 행 = 고정 메뉴/사진. 운영 요일이면 어느 날짜든 붙는다
    items = db.execute(
        """SELECT id, cafeteria_id, date, meal_type, name, corner FROM menu_items
           WHERE (date BETWEEN %(start)s AND %(end)s OR date IS NULL)
             AND (%(cid)s::int IS NULL OR cafeteria_id = %(cid)s)
             AND (%(meal)s::text IS NULL OR meal_type = %(meal)s)
           ORDER BY sort_order, id""", p
    ).fetchall()
    basic, unknown = i18n.basics(db, [i["name"] for i in items])
    sold_outs = {
        (r["menu_item_id"], r["date"]): {"at": r["created_at"], "substitute": r["substitute"]}
        for r in db.execute("SELECT * FROM sold_outs WHERE date BETWEEN %(start)s AND %(end)s", p)
    }
    notices = {}  # (식당, 날짜, 끼니) → 올린 순서대로의 공지 목록
    for r in db.execute("SELECT * FROM notices WHERE date BETWEEN %(start)s AND %(end)s ORDER BY created_at, id", p):
        notices.setdefault((r["cafeteria_id"], r["date"], r["meal_type"]), []).append(
            {"id": r["id"], "at": r["created_at"], "content": r["content"]})
    photos = {}  # (식당, 날짜, 끼니) → 대표 사진이 맨 앞, 나머지는 올린 순서
    for r in db.execute(
        """SELECT id, cafeteria_id, date, meal_type, image_url, created_at, is_main FROM food_photos
           WHERE date BETWEEN %(start)s AND %(end)s OR date IS NULL ORDER BY is_main DESC, created_at, id""", p
    ):
        photos.setdefault((r["cafeteria_id"], r["date"], r["meal_type"]), []).append(
            {"id": r["id"], "url": photo_files.public_url(r["image_url"]), "at": r["created_at"]})
    notes = {
        (r["cafeteria_id"], r["date"], r["meal_type"]): r["note"]
        for r in db.execute("SELECT * FROM meal_notes WHERE date BETWEEN %(start)s AND %(end)s", p)
    }

    days = []
    for n in range((end - start).days + 1):
        d = start + timedelta(days=n)
        out = []
        for c in cafeterias:
            open_today = d.isoweekday() in c["open_weekdays"]
            meals = []
            for mt in c["meal_types"]:
                if meal_type and mt != meal_type:
                    continue
                mine = [i for i in items if i["cafeteria_id"] == c["id"] and i["meal_type"] == mt]
                todays = [i for i in mine if i["date"] == d]
                off = seed.off_note(c["name"], d, mt) if open_today else None  # 공휴일·방학
                if off and not todays:
                    notes.setdefault((c["id"], d, mt), off)  # 식당이 그날 메뉴나 안내를 올렸으면 그것을 따른다
                fixed_today = open_today and not off
                if fixed_today:
                    todays += [i for i in mine if i["date"] is None]
                pics = photos.get((c["id"], d, mt)) or (photos.get((c["id"], None, mt), []) if fixed_today else [])
                posted = notices.get((c["id"], d, mt), [])
                note = notes.get((c["id"], d, mt))
                # 메뉴가 없는 끼니도 공지("오늘 저녁은 쉬어요")나 안내("미운영")가 있으면 내보낸다
                if todays or pics or posted or note:
                    meals.append({
                        "meal_type": mt,
                        "note": note,
                        "notices": posted,
                        # 대표 사진. 사진을 여러 장 보여주지 않는 곳(홈 카드, MCP)은 이것만 쓴다
                        "photo_url": pics[0]["url"] if pics else None,
                        "photo_uploaded_at": pics[0]["at"] if pics else None,
                        "photos": pics,
                        # basic: 밥·김치 같은 기본 반찬이면 true (학생 화면이 메인 메뉴를 앞에 두고 아래로 내린다). 아직 모르면 null
                        "items": [{"id": i["id"], "name": i["name"], "corner": i["corner"], "fixed": i["date"] is None,
                                   "sold_out": sold_outs.get((i["id"], d)), "basic": basic.get(i["name"].strip())}
                                  for i in todays],
                    })
            out.append({"id": c["id"], "name": c["name"], "meals": meals})
        days.append({"date": d, "cafeterias": out})
    if unknown:
        tasks.add_task(i18n.ensure, unknown, "menu")  # 기본 반찬인지 아직 모르는 메뉴는 답을 보낸 뒤 AI에 맡긴다
    if lang:
        _add_translations(db, lang, days, items, sold_outs, notices, notes, tasks)
    return {"days": days}


def _add_translations(db, lang, days, items, sold_outs, notices, notes, tasks):
    """메뉴 응답에 번역을 *_tr 칸으로 붙인다. 메뉴는 어떤 음식인지 설명(description)도 붙는다. 번역이 없으면 null."""
    tr = i18n.Lookup(db, lang, {
        "menu": [i["name"] for i in items] + [s["substitute"] for s in sold_outs.values()],
        "text": [i["corner"] for i in items] + [n["content"] for ns in notices.values() for n in ns]
                + list(notes.values()) + [c["name"] for d in days for c in d["cafeterias"]],
    })
    for d in days:
        for c in d["cafeterias"]:
            c["name_tr"] = tr.name(c["name"])
            for m in c["meals"]:
                m["note_tr"] = tr.name(m["note"])
                m["notices"] = [n | {"content_tr": tr.name(n["content"])} for n in m["notices"]]
                for i in m["items"]:
                    i |= {"name_tr": tr.name(i["name"]), "name_roman": tr.roman(i["name"]), "description": tr.description(i["name"]),
                          "corner_tr": tr.name(i["corner"])}
                    if i["sold_out"]:
                        i["sold_out"] = i["sold_out"] | {"substitute_tr": tr.name(i["sold_out"]["substitute"])}
    _ask_later(tasks, tr)


# 로그인이 없어 사람마다 정확히 셀 수 없으므로, 서비스 전체의 하루 한도로 AI 요금과 도배를 막는다
FEEDBACK_TOTAL_PER_DAY = int(os.environ.get("FEEDBACK_TOTAL_PER_DAY", "300"))  # web, mcp 각각
CHAT_TOTAL_PER_DAY = int(os.environ.get("CHAT_TOTAL_PER_DAY", "500"))


class Replaces(BaseModel):
    id: int
    edit_key: str = Field(min_length=1, max_length=100)


class Feedback(BaseModel):
    kind: Literal["cafeteria", "service"]
    cafeteria_id: int | None = None
    meal_type: MealType | None = None
    content: str = Field(min_length=1, max_length=1000)
    source: Literal["web", "mcp"]
    replaces: Replaces | None = None  # 고친 평가면 앞 의견 번호와 그때 받은 수정 열쇠

    @model_validator(mode="after")
    def cafeteria_needs_id(self):
        if self.kind == "cafeteria" and self.cafeteria_id is None:
            raise ValueError("식당 의견에는 cafeteria_id가 필요합니다.")
        return self


@app.post("/api/feedbacks", status_code=201)
def create_feedback(body: Feedback, tasks: BackgroundTasks, db=DB):
    if body.cafeteria_id is not None and not db.execute("SELECT 1 FROM cafeterias WHERE id = %s", (body.cafeteria_id,)).fetchone():
        raise HTTPException(404, "없는 식당입니다.")
    sent = db.execute("SELECT count(*) AS n FROM feedbacks WHERE source = %s AND created_at >= current_date", (body.source,)).fetchone()["n"]
    if sent >= FEEDBACK_TOTAL_PER_DAY:
        raise HTTPException(429, "오늘은 의견을 더 받을 수 없어요. 내일 다시 보내 주세요.")
    db.commit()  # AI 판단을 기다리는 동안(최대 수십 초) 트랜잭션을 열어 두지 않는다
    # 욕설·인신공격이면 blocked로 기록만 남긴다. AI가 응답하지 않으면 pending (사람이 시트에서 한 번 더 본다)
    status = "blocked" if ai.is_abusive(body.content) else "pending"
    # 로그인이 없으니 이 열쇠를 가진 브라우저만 이 의견을 고칠 수 있다 (번호만으로는 남의 의견을 내릴 수 없게)
    edit_key = secrets.token_urlsafe(16)
    row = db.execute(
        """INSERT INTO feedbacks (kind, cafeteria_id, meal_type, content, source, status, edit_key)
           VALUES (%(kind)s, %(cafeteria_id)s, %(meal_type)s, %(content)s, %(source)s, %(status)s, %(edit_key)s) RETURNING id""",
        body.model_dump(exclude={"replaces"}) | {"status": status, "edit_key": edit_key},
    ).fetchone()
    # 고친 평가면 앞 의견을 내린다. 열쇠가 틀리거나 이미 내린 의견이면 그대로 둔다 (새 의견은 그대로 받는다)
    if body.replaces:
        old = db.execute(
            """UPDATE feedbacks SET status = 'replaced', reviewed_at = now(), sheet_stale = true
               WHERE id = %s AND edit_key = %s AND status <> 'replaced' RETURNING id, kind""",
            (body.replaces.id, body.replaces.edit_key),
        ).fetchone()
        if old:
            tasks.add_task(sheets.set_status, old["id"], "replaced", old["kind"])
    # 시트에는 답을 보낸 뒤에 쓴다 (학생이 시트 연결을 기다리지 않게)
    saved = db.execute(f"{sheets.ROW_SQL} WHERE f.id = %s", (row["id"],)).fetchone()
    tasks.add_task(sheets.append, [saved])
    # 디스코드에도 바로 알린다. 욕설로 막힌 의견도 '차단됨'을 붙여 보낸다 (잘못 막혔으면 시트에서 상태를 바꾼다)
    tasks.add_task(discord.notify, saved)
    # 차단돼도 똑같이 pending으로 답한다 (알려주면 표현만 바꿔 다시 보내기 쉬워서)
    return {"id": row["id"], "status": "pending", "edit_key": edit_key}


class PushSubscription(BaseModel):
    token: str = Field(min_length=1, max_length=4096)
    cafeteria_ids: list[int] = Field(max_length=10)


@app.put("/api/push", status_code=204)
def subscribe_push(body: PushSubscription, db=DB):
    """학생 기기가 알림 받을 식당을 정한다 (#102). 빈 목록이면 이 기기의 학생 알림을 모두 끈다."""
    ids = sorted(set(body.cafeteria_ids))
    if ids and len(db.execute("SELECT id FROM cafeterias WHERE id = ANY(%s)", (ids,)).fetchall()) != len(ids):
        raise HTTPException(404, "없는 식당입니다.")
    if ids:
        db.execute(
            """INSERT INTO push_tokens (token, role, cafeteria_ids) VALUES (%s, 'student', %s)
               ON CONFLICT (token, role) DO UPDATE SET cafeteria_ids = EXCLUDED.cafeteria_ids, updated_at = now()""",
            (body.token, ids))
    else:
        db.execute("DELETE FROM push_tokens WHERE token = %s AND role = 'student'", (body.token,))
    return Response(status_code=204)


CHAT_PER_DAY = 2
# 질문이 이만큼 빨리 몰린 날에는 봇 확인(Cloudflare Turnstile)을 통과해야 답한다. 열쇠 둘이 없으면 확인 없이 돈다
CHAT_RUSH_PER_10MIN = int(os.environ.get("CHAT_RUSH_PER_10MIN", "50"))
TURNSTILE_SITE_KEY = os.environ.get("TURNSTILE_SITE_KEY")  # 화면에 넘기는 공개 열쇠
TURNSTILE_SECRET_KEY = os.environ.get("TURNSTILE_SECRET_KEY")


# "내일", "금요일 저녁" 같은 질문에도 답하게 오늘부터 한 주 치 메뉴를 넘긴다 (하이쿠 기준 질문 하나에 2원쯤)
CHAT_DAYS = 7
CHAT_SKIP = {"id", "photo_url", "photo_uploaded_at", "photos"}  # 챗봇 답에 쓰지 않아 토큰만 드는 값


def _for_chat(v):
    """챗봇에 넘길 정보에서 CHAT_SKIP 값을 뺀다."""
    if isinstance(v, dict):
        return {k: _for_chat(x) for k, x in v.items() if k not in CHAT_SKIP}
    if isinstance(v, list):
        return [_for_chat(x) for x in v]
    return v


def _is_human(token: str | None) -> bool:
    """화면의 봇 확인이 내준 통과증이 진짜인지 Cloudflare에 묻는다. 통과증은 한 번만 쓸 수 있다."""
    if not token:
        return False
    form = urlencode({"secret": TURNSTILE_SECRET_KEY, "response": token}).encode()
    try:
        with urlopen("https://challenges.cloudflare.com/turnstile/v0/siteverify", form, timeout=5) as r:
            return json.load(r)["success"] is True
    except (OSError, ValueError, KeyError):
        # 봇이 몰린 날이라, 확인할 수 없다고 그냥 들여보내지 않는다
        raise HTTPException(503, "지금은 사람인지 확인할 수 없어요. 잠시 뒤 다시 물어봐 주세요.")


class Chat(BaseModel):
    message: str = Field(min_length=1, max_length=500)
    turnstile_token: str | None = Field(None, max_length=2048)  # 봇 확인을 통과한 화면이 받아 오는 통과증
    lang: i18n.Lang | None = None  # 학생이 고른 화면 언어. 주면 그 언어로 답한다


CHAT_KEEP_DAYS = 7  # 개인정보 처리방침에 적은 보관 기간


def forget_old_chats(db):
    """브라우저 번호별 질문 횟수와 질문 시각을 CHAT_KEEP_DAYS일이 지나면 지운다 (서버가 켜질 때와 질문이 올 때마다)"""
    db.execute("DELETE FROM chat_usage WHERE date < %s", (today() - timedelta(days=CHAT_KEEP_DAYS),))
    db.execute("DELETE FROM chat_log WHERE at < now() - make_interval(days => %s)", (CHAT_KEEP_DAYS,))


@app.post("/api/chat")
def chat(body: Chat, tasks: BackgroundTasks, x_client_id: UUID = Header(), db=DB):
    forget_old_chats(db)
    # 브라우저 번호는 바꿔 보낼 수 있어서 전체 한도도 같이 본다
    total = db.execute("SELECT coalesce(sum(count), 0) AS n FROM chat_usage WHERE date = %s", (today(),)).fetchone()["n"]
    if total >= CHAT_TOTAL_PER_DAY:
        return JSONResponse({"detail": "오늘 준비된 질문이 모두 끝났어요.", "guide_url": "/claude-guide"}, status_code=429)
    # 오늘 10분 안에 CHAT_RUSH_PER_10MIN개가 몰린 적이 있으면 자정까지 봇 확인을 거친다 (끄면 봇이 쉬었다가 다시 온다)
    # ponytail: 문턱 바로 아래로 천천히 보내는 봇은 못 잡는다. 그런 일이 생기면 문턱을 낮추거나 봇 확인을 항상 켠다
    if TURNSTILE_SITE_KEY and TURNSTILE_SECRET_KEY:
        rushed = db.execute(
            """SELECT 1 FROM (
                   SELECT count(*) OVER (ORDER BY at RANGE BETWEEN interval '10 minutes' PRECEDING AND CURRENT ROW) AS n
                   FROM chat_log WHERE at >= %s
               ) w WHERE n >= %s LIMIT 1""",
            (today(), CHAT_RUSH_PER_10MIN),
        ).fetchone()
        if rushed and not _is_human(body.turnstile_token):
            return JSONResponse({"detail": "사람인지 확인이 필요해요. 다시 물어봐 주세요.", "turnstile_site_key": TURNSTILE_SITE_KEY},
                                status_code=403)
    day = today()
    # 횟수를 먼저 1 올린다. 이미 다 썼으면 줄이 돌아오지 않는다 (동시에 와도 DB가 줄 세움)
    used = db.execute(
        """INSERT INTO chat_usage (client_id, date, count) VALUES (%s, %s, 1)
           ON CONFLICT (client_id, date) DO UPDATE SET count = chat_usage.count + 1 WHERE chat_usage.count < %s
           RETURNING count""",
        (str(x_client_id), day, CHAT_PER_DAY),
    ).fetchone()
    if not used:
        return JSONResponse({"detail": "오늘 질문 횟수를 다 썼어요.", "guide_url": "/claude-guide"}, status_code=429)
    logged_at = db.execute("INSERT INTO chat_log DEFAULT VALUES RETURNING at").fetchone()["at"]
    # 다른 언어로 물으면 메뉴·안내 번역(*_tr, description)도 같이 넘겨 그 이름으로 답하게 한다.
    # 화면이 한국어여도 영어로 물으면 영어 번역을 넘긴다 (질문 글자로 언어를 짐작한다)
    asked = i18n.guess_lang(body.message)
    names = None if asked == "ko" else asked or body.lang
    menus = get_menus(tasks=tasks, day=None, start=day, end=day + timedelta(days=CHAT_DAYS - 1), cafeteria_id=None, meal_type=None,
                      lang=names, db=db)
    days = [{**d, "weekday": "월화수목금토일"[date.fromisoformat(str(d["date"])).weekday()]} for d in menus["days"]]
    context = json.dumps(_for_chat({"today": day, "cafeterias": list_cafeterias(tasks=tasks, lang=names, db=db), "days": days}),
                         ensure_ascii=False, default=str)
    # AI 답을 기다리는 동안(최대 수십 초) 횟수 줄을 잠가 두지 않게 먼저 저장한다. 잠가 두면 같은 브라우저의 다음 질문이 줄 서서 기다린다
    db.commit()
    try:
        reply = ai.chat(body.message, context, body.lang, names)
    except Exception:
        # AI가 답하지 않으면 올린 횟수와 기록을 되돌린다 (학생 잘못이 아니라서). 답이 끊겨 읽지 못한 오류 등도 같다
        db.execute("UPDATE chat_usage SET count = count - 1 WHERE client_id = %s AND date = %s", (str(x_client_id), day))
        db.execute("DELETE FROM chat_log WHERE ctid = (SELECT ctid FROM chat_log WHERE at = %s LIMIT 1)", (logged_at,))
        db.commit()  # 아래 예외로 되돌려지지 않게 먼저 저장
        raise
    return {"reply": reply, "remaining": CHAT_PER_DAY - used["count"]}
