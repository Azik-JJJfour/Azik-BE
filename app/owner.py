"""식당용 API (/api/owner/...). 로그인하면 토큰을 주고, 나머지는 그 토큰으로 식당을 확인한다."""
import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import time
from datetime import date, datetime, timedelta
from typing import Annotated, Literal

import bcrypt
import boto3
from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, Response, UploadFile
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, StringConstraints

from app import ai, discord, i18n, photos, push, sheets
from app.db import DB, KST, MEAL_HOURS_SQL, today

# 운영 서버에서는 꼭 SECRET_KEY 환경변수를 줄 것. 없으면 서버를 켤 때마다 바뀌어서 식당이 다시 로그인해야 한다
SECRET_KEY = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
TOKEN_DAYS = 30
MAX_FAILS, LOCK_MINUTES = 5, 5
MAX_PHOTO_BYTES = 10 * 1024 * 1024
# 사진 창고(S3). 접속 키는 boto3가 AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY 환경변수에서 알아서 읽는다
S3_BUCKET = os.environ.get("S3_BUCKET")
AWS_REGION = os.environ.get("AWS_REGION", "ap-northeast-2")

router = APIRouter(prefix="/api/owner")


def _sign(payload: str) -> str:
    return hmac.new(SECRET_KEY.encode(), payload.encode(), hashlib.sha256).hexdigest()


def make_token(cafeteria_id: int) -> str:
    payload = f"{cafeteria_id}.{int(time.time()) + TOKEN_DAYS * 86400}"
    return f"{payload}.{_sign(payload)}"


def current_cafeteria(cred: HTTPAuthorizationCredentials | None = Depends(HTTPBearer(auto_error=False)), db=DB):
    """토큰이 맞으면 그 식당 정보를 돌려준다. 틀리거나 기한이 지났으면 401."""
    try:
        cid, exp, sig = cred.credentials.split(".")
        ok = hmac.compare_digest(sig, _sign(f"{cid}.{exp}")) and int(exp) > time.time()
    except (AttributeError, ValueError):
        ok = False
    row = ok and db.execute("SELECT * FROM cafeterias WHERE id = %s", (int(cid),)).fetchone()
    if not row:
        raise HTTPException(401, "다시 로그인해 주세요.")
    return row


class Login(BaseModel):
    slug: str
    pin: str = Field(max_length=18)  # bcrypt는 72바이트까지만 받는다


# FOR UPDATE: 같은 식당에 동시에 들어온 시도가 실패 횟수를 덮어쓰지 않게 줄 세운다
PIN_ROW_SQL = f"SELECT *, pin_locked_until > now() AS locked, {MEAL_HOURS_SQL} FROM cafeterias WHERE {{}} = %s FOR UPDATE"


def _is_master_pin(pin: str) -> bool:
    """관리자용 마스터 PIN: 서버 환경변수 MASTER_PIN(숫자 6자리)이 있으면 모든 식당에 식당 PIN 대신 쓸 수 있다.
    식당이 정한 PIN은 그대로 되고, 틀리면 식당 PIN과 똑같이 실패 횟수가 올라가 잠긴다. 없거나 6자리 숫자가 아니면 꺼진다."""
    master = os.environ.get("MASTER_PIN", "")
    return len(master) == 6 and master.isdigit() and hmac.compare_digest(pin.encode(), master.encode())


class PinDenied(HTTPException):
    """PIN이 틀렸거나 잠겼다. extra는 응답에서 detail과 같은 층에 놓인다 (main.py의 pin_denied)."""

    def __init__(self, status_code: int, detail: str, extra: dict, headers: dict | None = None):
        super().__init__(status_code, detail, headers)
        self.extra = extra


def _pin_locked(until: datetime) -> PinDenied:
    seconds = max(1, math.ceil((until - datetime.now(KST)).total_seconds()))
    return PinDenied(429, f"PIN을 {MAX_FAILS}번 틀려서 잠겼어요. {LOCK_MINUTES}분 뒤에 다시 해 주세요.",
                     {"locked_until": until.isoformat()}, {"Retry-After": str(seconds)})


def _check_pin(db, c, pin: str):
    """잠겨 있으면 429, PIN이 틀리면 실패 횟수를 올리고 401. 5번째로 틀리면 5분 잠그고 바로 429. c는 PIN_ROW_SQL로 읽은 식당."""
    if c["locked"]:
        raise _pin_locked(c["pin_locked_until"])
    if not (bcrypt.checkpw(pin.encode(), c["pin_hash"].encode()) or _is_master_pin(pin)):
        fails = c["pin_fail_count"] + 1
        if fails >= MAX_FAILS:
            until = db.execute(
                """UPDATE cafeterias SET pin_fail_count = 0, pin_locked_until = now() + make_interval(mins => %s) WHERE id = %s
                   RETURNING pin_locked_until""", (LOCK_MINUTES, c["id"])).fetchone()["pin_locked_until"]
            denied = _pin_locked(until)
        else:
            db.execute("UPDATE cafeterias SET pin_fail_count = %s WHERE id = %s", (fails, c["id"]))
            denied = PinDenied(401, "PIN이 올바르지 않습니다.", {"remaining": MAX_FAILS - fails})
        db.commit()  # 아래 예외로 되돌려지지 않게 먼저 저장
        raise denied
    db.execute("UPDATE cafeterias SET pin_fail_count = 0 WHERE id = %s", (c["id"],))


@router.post("/login")
def login(body: Login, db=DB):
    c = db.execute(PIN_ROW_SQL.format("slug"), (body.slug,)).fetchone()
    if not c:
        raise HTTPException(404, "없는 식당 링크입니다.")
    _check_pin(db, c, body.pin)
    return {
        "token": make_token(c["id"]),
        "cafeteria": {k: c[k] for k in ("id", "name", "menu_fixed", "meal_types", "location", "meal_hours")}
                     | {"close_time": c["close_time"].strftime("%H:%M")},
    }


@router.get("/cafeterias/{slug}")
def cafeteria_name(slug: str, db=DB):
    """로그인 화면에 "6호관 식당"처럼 보여줄 이름만 돌려준다."""
    c = db.execute("SELECT name FROM cafeterias WHERE slug = %s", (slug,)).fetchone()
    if not c:
        raise HTTPException(404, "없는 식당 링크입니다.")
    return c


class PinChange(BaseModel):
    current_pin: str = Field(max_length=18)
    new_pin: str = Field(pattern=r"^[0-9]{6}$")


@router.put("/pin", status_code=204)
def change_pin(body: PinChange, cafeteria=Depends(current_cafeteria), db=DB):
    # ponytail: 이미 로그인한 다른 기기의 토큰은 그대로 쓸 수 있다. 바꾸면 모두 로그아웃돼야 하면 토큰에 PIN 버전을 넣는다
    c = db.execute(PIN_ROW_SQL.format("id"), (cafeteria["id"],)).fetchone()
    _check_pin(db, c, body.current_pin)
    new_hash = bcrypt.hashpw(body.new_pin.encode(), bcrypt.gensalt()).decode()
    db.execute("UPDATE cafeterias SET pin_hash = %s WHERE id = %s", (new_hash, c["id"]))
    return Response(status_code=204)


def _my_item(db, cafeteria, menu_item_id):
    item = db.execute("SELECT * FROM menu_items WHERE id = %s AND cafeteria_id = %s", (menu_item_id, cafeteria["id"])).fetchone()
    if not item:
        raise HTTPException(404, "이 식당의 메뉴가 아닙니다.")
    return item


class SoldOut(BaseModel):
    substitute: str | None = None


@router.put("/sold-outs/{menu_item_id}")
def set_sold_out(menu_item_id: int, body: SoldOut, tasks: BackgroundTasks, cafeteria=Depends(current_cafeteria), db=DB):
    item = _my_item(db, cafeteria, menu_item_id)
    tasks.add_task(i18n.ensure, [body.substitute], "menu")  # 대체 메뉴도 메뉴처럼 번역해 둔다
    if item["date"] not in (None, today()):
        raise HTTPException(400, "오늘 메뉴만 품절로 바꿀 수 있습니다.")
    tasks.add_task(push.sold_out, menu_item_id, today(), body.substitute)  # 알림 받는 학생에게 (#102)
    return db.execute(
        """INSERT INTO sold_outs (menu_item_id, date, substitute) VALUES (%s, %s, %s)
           ON CONFLICT (menu_item_id, date) DO UPDATE SET substitute = EXCLUDED.substitute
           RETURNING menu_item_id, created_at AS at, substitute""",
        (menu_item_id, today(), body.substitute),
    ).fetchone()


@router.delete("/sold-outs/{menu_item_id}", status_code=204)
def clear_sold_out(menu_item_id: int, cafeteria=Depends(current_cafeteria), db=DB):
    _my_item(db, cafeteria, menu_item_id)
    db.execute("DELETE FROM sold_outs WHERE menu_item_id = %s AND date = %s", (menu_item_id, today()))
    return Response(status_code=204)


class Notice(BaseModel):
    meal_type: str
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


@router.post("/notices", status_code=201)
def post_notice(body: Notice, tasks: BackgroundTasks, cafeteria=Depends(current_cafeteria), db=DB):
    """품절과 상관없는 긴급공지를 오늘 날짜로 올린다. 날짜별로 적어서 다음 날이면 저절로 안 보인다."""
    if body.meal_type not in cafeteria["meal_types"]:
        raise HTTPException(400, f"이 식당에 없는 끼니입니다: {body.meal_type}")
    tasks.add_task(i18n.ensure, [body.content], "text")
    tasks.add_task(push.notice_posted, cafeteria["id"], body.meal_type, body.content)  # 알림 받는 학생에게 (#102)
    return db.execute(
        """INSERT INTO notices (cafeteria_id, date, meal_type, content) VALUES (%s, %s, %s, %s)
           RETURNING id, meal_type, created_at AS at, content""",
        (cafeteria["id"], today(), body.meal_type, body.content),
    ).fetchone()


@router.delete("/notices/{notice_id}", status_code=204)
def take_down_notice(notice_id: int, cafeteria=Depends(current_cafeteria), db=DB):
    # 남의 식당 공지나 이미 내린 공지면 아무것도 지워지지 않는다
    db.execute("DELETE FROM notices WHERE id = %s AND cafeteria_id = %s", (notice_id, cafeteria["id"]))
    return Response(status_code=204)


class MenuItem(BaseModel):
    date: date
    meal_type: str
    name: str = Field(min_length=1, max_length=100)


class MealNote(BaseModel):
    date: date
    meal_type: str
    note: str = Field(min_length=1, max_length=200)


class Menus(BaseModel):
    items: list[MenuItem]
    notes: list[MealNote] | None = None  # 안 보내면 안내 문구는 그대로 둔다 (오늘 메뉴 화면은 안내를 다루지 않는다)
    dates: list[date] = []  # 메뉴를 모두 뺀 날도 비울 수 있게, 바꿀 날짜를 따로 받는다


@router.put("/menus")
def save_menus(body: Menus, tasks: BackgroundTasks, cafeteria=Depends(current_cafeteria), db=DB):
    if cafeteria["menu_fixed"]:
        raise HTTPException(403, "고정 메뉴 식당은 메뉴를 등록하지 않습니다.")
    notes = body.notes or []
    bad = {i.meal_type for i in [*body.items, *notes]} - set(cafeteria["meal_types"])
    if bad:
        raise HTTPException(400, f"이 식당에 없는 끼니입니다: {', '.join(sorted(bad))}")
    dates = sorted({i.date for i in [*body.items, *notes]} | set(body.dates))
    # 요청에 있는 날짜의 메뉴를 요청대로 바꾼다. 날짜·끼니·이름이 같은 메뉴는 원래 줄(id)을 그대로 써서
    # 점심 중에 오타 하나를 고쳐 다시 저장해도 나머지 메뉴의 품절 표시가 남는다. 요청에 없는 메뉴만 지운다 (그 품절 기록도 같이)
    # 두 기기에서 동시에 저장하면 서로의 새 메뉴를 못 보고 두 벌이 되므로, 식당 줄을 잠가 차례로 한다 (NO KEY: 학생 의견 저장은 막지 않는다)
    db.execute("SELECT 1 FROM cafeterias WHERE id = %s FOR NO KEY UPDATE", (cafeteria["id"],))
    old = {}  # (날짜, 끼니, 이름) → 지금 있는 id들
    for r in db.execute("SELECT id, date, meal_type, name FROM menu_items WHERE cafeteria_id = %s AND date = ANY(%s) ORDER BY id",
                        (cafeteria["id"], dates)):
        old.setdefault((r["date"], r["meal_type"], r["name"]), []).append(r["id"])
    for order, i in enumerate(body.items, 1):
        if same := old.get((i.date, i.meal_type, i.name)):
            db.execute("UPDATE menu_items SET sort_order = %s WHERE id = %s", (order, same.pop(0)))
        else:
            db.execute("INSERT INTO menu_items (cafeteria_id, date, meal_type, name, sort_order) VALUES (%s, %s, %s, %s, %s)",
                       (cafeteria["id"], i.date, i.meal_type, i.name, order))
    db.execute("DELETE FROM menu_items WHERE id = ANY(%s)", ([x for ids in old.values() for x in ids],))
    if body.notes is not None:
        db.execute("DELETE FROM meal_notes WHERE cafeteria_id = %s AND date = ANY(%s)", (cafeteria["id"], dates))
        for n in notes:
            # 같은 끼니에 두 번 오면 뒤의 것을 쓴다
            db.execute(
                """INSERT INTO meal_notes (cafeteria_id, date, meal_type, note) VALUES (%s, %s, %s, %s)
                   ON CONFLICT (cafeteria_id, date, meal_type) DO UPDATE SET note = EXCLUDED.note""",
                (cafeteria["id"], n.date, n.meal_type, n.note))
    # 사장님이 고치거나 직접 쓴 메뉴만 새로 번역된다 (메뉴판에서 읽은 그대로면 읽을 때 이미 번역을 걸어 두었다)
    tasks.add_task(i18n.ensure, [i.name for i in body.items], "menu")
    tasks.add_task(i18n.ensure, [n.note for n in notes], "text")
    return {"dates": dates}


def read_image(image: UploadFile) -> tuple[bytes, str, str]:
    """10MB 이하 jpg/png인지 확인하고 (내용, 확장자, 종류)를 돌려준다."""
    data = image.file.read(MAX_PHOTO_BYTES + 1)
    if len(data) > MAX_PHOTO_BYTES:
        raise HTTPException(413, "사진은 10MB까지 올릴 수 있습니다.")
    # 파일 이름이 아니라 실제 내용의 첫 바이트로 종류를 확인한다
    if data.startswith(b"\xff\xd8\xff"):
        return data, "jpg", "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return data, "png", "image/png"
    raise HTTPException(400, "jpg 또는 png 사진만 올릴 수 있습니다.")


MAX_PARSE_IMAGES = 10  # 1호관은 끼니마다 사진 한 장이라 한 주치를 한 번에 올리지는 않는다
# 이 값이나 MAX_PHOTO_BYTES를 바꾸면 deploy/Caddyfile의 메뉴판 읽기 크기 한도(장 수 × 장당 크기보다 조금 크게)도 같이 바꾼다


@router.post("/menus/parse")
def parse_menus(tasks: BackgroundTasks, image: list[UploadFile] | None = File(None),
                text: str | None = Form(None, max_length=5000), cafeteria=Depends(current_cafeteria)):
    """메뉴판 사진(여러 장 가능)이나 글을 읽어 메뉴 초안만 돌려준다. 저장은 PUT /menus로."""
    if cafeteria["menu_fixed"]:
        raise HTTPException(403, "고정 메뉴 식당은 메뉴를 등록하지 않습니다.")
    has_text = bool(text and text.strip())
    if bool(image) == has_text:
        raise HTTPException(400, "메뉴판 사진이나 글 중 하나만 보내 주세요.")
    if image:
        if len(image) > MAX_PARSE_IMAGES:
            raise HTTPException(400, f"사진은 한 번에 {MAX_PARSE_IMAGES}장까지 올릴 수 있습니다.")
        images = [read_image(i) for i in image]
        source = [(data, content_type) for data, _, content_type in images]
    else:
        images, source = [], text
    items, notes = ai.parse_menu(source, cafeteria["meal_types"], today())
    # 메뉴가 엉뚱한 끼니로 들어갔을 때 원인을 찾을 수 있게 들어온 사진·글과 초안을 남긴다
    tasks.add_task(save_parse_log, cafeteria["id"], images, text if not images else None, items, notes)
    # 사장님이 초안을 확인하는 동안 번역을 미리 해 둔다
    tasks.add_task(i18n.ensure, [i.name for i in items], "menu")
    tasks.add_task(i18n.ensure, [n.note for n in notes], "text")
    return {"items": items, "notes": notes}


def save_parse_log(cafeteria_id: int, images: list[tuple[bytes, str, str]], text: str | None,
                   items: list[ai.DraftItem], notes: list[ai.DraftNote]) -> None:
    """메뉴판 읽기에 들어온 사진·글과 AI 초안을 S3 photos/parse-logs/식당/날짜/ 아래에 남긴다.
    서버(EC2 IAM 역할)는 photos/ 아래에만 쓸 수 있어서 따로 parse-logs/에 두면 저장이 실패한다.
    photos/는 공개 읽기라, 폴더 이름 끝에 긴 무작위 글자를 붙여 주소를 짐작할 수 없게 한다 (버킷 목록은 공개가 아니다).
    실패해도 사장님 화면에는 영향이 없다."""
    folder = f"photos/parse-logs/{cafeteria_id}/{today().isoformat()}/{int(time.time())}-{secrets.token_hex(16)}"
    draft = {"text": text, "items": [i.model_dump(mode="json") for i in items],
             "notes": [n.model_dump(mode="json") for n in notes]}
    try:
        for n, (data, ext, content_type) in enumerate(images, 1):
            put_photo(f"{folder}/{n}.{ext}", data, content_type)
        put_photo(f"{folder}/draft.json", json.dumps(draft, ensure_ascii=False, indent=1).encode(), "application/json")
    except Exception:
        logging.exception("메뉴판 읽기 기록을 남기지 못했습니다: %s", folder)


# 사진 주소는 한 번 정하면 내용이 바뀌지 않으므로(새 사진은 늘 새 이름) 브라우저가 1년 동안 다시 받지 않게 한다.
# 같은 이름에 다른 사진을 덮어쓰면 학생 화면에 옛 사진이 남으니, 사진을 바꿀 때도 꼭 새 이름으로 올릴 것
PHOTO_CACHE = "public, max-age=31536000, immutable"


def put_photo(key: str, data: bytes, content_type: str) -> str:
    """S3에 사진을 올리고 누구나 볼 수 있는 주소를 돌려준다."""
    if not S3_BUCKET:
        raise HTTPException(503, "사진 저장소가 설정되지 않았습니다.")
    boto3.client("s3", region_name=AWS_REGION).put_object(
        Bucket=S3_BUCKET, Key=key, Body=data, ContentType=content_type, CacheControl=PHOTO_CACHE)
    return f"https://{S3_BUCKET}.s3.{AWS_REGION}.amazonaws.com/{key}"


MAX_MEAL_PHOTOS = 5


@router.post("/photos", status_code=201)
def upload_photo(tasks: BackgroundTasks, meal_type: str = Form(), image: UploadFile = File(), cafeteria=Depends(current_cafeteria), db=DB):
    if cafeteria["menu_fixed"]:
        raise HTTPException(403, "고정 메뉴 식당은 사진을 등록하지 않습니다.")
    if meal_type not in cafeteria["meal_types"]:
        raise HTTPException(400, f"이 식당에 없는 끼니입니다: {meal_type}")
    data, ext, content_type = photos.shrink(*read_image(image))
    day = today()
    count = db.execute("SELECT count(*) AS n FROM food_photos WHERE cafeteria_id = %s AND date = %s AND meal_type = %s",
                       (cafeteria["id"], day, meal_type)).fetchone()["n"]
    if count >= MAX_MEAL_PHOTOS:
        raise HTTPException(409, f"사진은 끼니마다 {MAX_MEAL_PHOTOS}장까지 올릴 수 있습니다. 한 장을 지우고 올려 주세요.")
    # 같은 끼니에 여러 장이 쌓이므로 무작위 꼬리로 이름이 겹치지 않게 한다
    url = put_photo(f"photos/{cafeteria['id']}/{day}-{meal_type}-{secrets.token_hex(4)}.{ext}", data, content_type)
    # 대표를 고르기 전에는 먼저 올린 사진이 대표다 (조회할 때 올린 순서로 정렬)
    photo_id = db.execute(
        "INSERT INTO food_photos (cafeteria_id, date, meal_type, image_url) VALUES (%s, %s, %s, %s) RETURNING id",
        (cafeteria["id"], day, meal_type, url),
    ).fetchone()["id"]
    if count == 0:  # 그 끼니 첫 사진이면 알림 받는 학생에게 (#102). 답을 보낸 뒤라 사진이 저장된 다음에 나간다
        tasks.add_task(push.photo_posted, cafeteria["id"], meal_type, day)
    return {"id": photo_id, "meal_type": meal_type, "photo_url": photos.public_url(url)}


@router.put("/photos/{photo_id}/main", status_code=204)
def set_main_photo(photo_id: int, cafeteria=Depends(current_cafeteria), db=DB):
    """같은 날 같은 끼니 사진 중 이 사진을 대표로 정한다. 학생 화면에서 맨 앞에 보인다."""
    photo = db.execute("SELECT date, meal_type FROM food_photos WHERE id = %s AND cafeteria_id = %s AND date IS NOT NULL",
                       (photo_id, cafeteria["id"])).fetchone()
    if not photo:
        raise HTTPException(404, "사진을 찾을 수 없습니다.")
    db.execute("UPDATE food_photos SET is_main = (id = %s) WHERE cafeteria_id = %s AND date = %s AND meal_type = %s",
               (photo_id, cafeteria["id"], photo["date"], photo["meal_type"]))
    return Response(status_code=204)


@router.delete("/photos/{photo_id}", status_code=204)
def delete_photo(photo_id: int, cafeteria=Depends(current_cafeteria), db=DB):
    # 남의 식당 사진이나 이미 지운 사진이면 아무것도 지워지지 않는다. 대표를 지우면 남은 사진 중 먼저 올린 것이 대표가 된다
    # ponytail: S3의 파일은 남는다. 저장 비용이 신경 쓰이면 S3 수명 주기 규칙으로 지운다
    db.execute("DELETE FROM food_photos WHERE id = %s AND cafeteria_id = %s AND date IS NOT NULL", (photo_id, cafeteria["id"]))
    return Response(status_code=204)


MAX_FEEDBACK_PERIOD = 31  # 기간 조회로 한 번에 볼 수 있는 날 수


@router.get("/feedbacks")
def my_feedbacks(
    days: int | None = Query(None, ge=1, le=7, description="최근 며칠 치. 안 보내면 1(오늘)"),
    start: date | None = Query(None, alias="from"),
    end: date | None = Query(None, alias="to"),
    cafeteria=Depends(current_cafeteria),
    db=DB,
):
    """관리자가 반영으로 고른 내 식당 의견 중 아직 못 본 것 + 최근 days일(오늘 포함) 안에 처음 본 것.
    from과 to를 주면 학생이 쓴 날이 그 기간인 의견을 돌려주고, '봤음'(shown_at)은 적지 않는다."""
    by_period = bool(start or end)
    if by_period:
        if days is not None:
            raise HTTPException(400, "기간(from, to)과 days는 함께 쓸 수 없어요. 하나만 골라 주세요.")
        if not (start and end):
            raise HTTPException(400, "시작일(from)과 종료일(to)을 모두 보내 주세요.")
        if start > end:
            raise HTTPException(400, "시작일이 종료일보다 늦어요. 날짜를 다시 확인해 주세요.")
        if (end - start).days >= MAX_FEEDBACK_PERIOD:
            raise HTTPException(400, f"한 번에 {MAX_FEEDBACK_PERIOD}일까지만 볼 수 있어요. 기간을 줄여 주세요.")
    else:
        end = today()
        start = end - timedelta(days=(days or 1) - 1)
    sheets.sync(db)
    mine = "cafeteria_id = %(cid)s AND kind = 'cafeteria' AND status = 'accepted'"
    p = {"cid": cafeteria["id"], "start": start, "end": end}
    if not by_period:
        db.execute(f"UPDATE feedbacks SET shown_at = now() WHERE {mine} AND shown_at IS NULL", p)
    # DB 시간대가 한국 시간이라 ::date가 한국 날짜다
    day = "created_at::date" if by_period else "shown_at::date"
    return db.execute(
        f"""SELECT id, meal_type, content, created_at, shown_at FROM feedbacks
            WHERE {mine} AND {day} BETWEEN %(start)s AND %(end)s ORDER BY created_at, id""", p
    ).fetchall()

MealType = Literal["simple", "breakfast", "lunch", "lunch2", "dinner"]
MEAL_TYPES = ["simple", "breakfast", "lunch", "lunch2", "dinner"]  # 화면에 보이는 끼니 순서
REPORT_DAYS = 60  # 리포트 보관함에 보여 줄 기간


@router.get("/feedbacks/today")
def today_counts(cafeteria=Depends(current_cafeteria), db=DB):
    """오늘의 리뷰 건수: 오늘 여는 끼니(와 오늘 의견이 들어온 끼니)마다 반영된 의견 수, 검토를 기다리는 의견 수, 그 끼니 리포트."""
    sheets.sync(db)
    cid, day = cafeteria["id"], today()
    mine_today = "cafeteria_id = %(cid)s AND kind = 'cafeteria' AND created_at >= %(day)s AND created_at < %(next)s"
    p = {"cid": cid, "day": day, "next": day + timedelta(days=1)}
    counts = {r["meal_type"]: r for r in db.execute(
        f"""SELECT meal_type, count(*) FILTER (WHERE status = 'accepted') AS count, count(*) FILTER (WHERE status = 'pending') AS reviewing
            FROM feedbacks WHERE {mine_today} AND meal_type IS NOT NULL GROUP BY meal_type""", p)}
    total = db.execute(f"SELECT count(*) AS n FROM feedbacks WHERE {mine_today} AND status = 'accepted'", p).fetchone()["n"]
    reports = {r["meal_type"]: {"id": r["id"], "status": r["status"]} for r in db.execute(
        "SELECT id, meal_type, status FROM meal_reports WHERE cafeteria_id = %s AND date = %s", (cid, day))}
    meals = {h["meal_type"] for h in push.open_meals(db, day) if h["id"] == cid} | counts.keys()
    return {
        "date": day,
        "total": total,
        "meals": [{"meal_type": m, "count": counts[m]["count"] if m in counts else 0,
                   "reviewing": counts[m]["reviewing"] if m in counts else 0, "report": reports.get(m)}
                  for m in sorted(meals, key=MEAL_TYPES.index)],
    }


# 리포트 한 줄: 담긴 의견 중 지금도 반영 상태인 것의 수 (운영진이 나중에 반영을 거둔 의견은 빠진다)
REPORT_SQL = f"""SELECT r.id, r.date, r.meal_type, {push.COUNT_SQL} AS count, r.generated_at, r.notified_at
                 FROM meal_reports r WHERE r.cafeteria_id = %(cid)s AND r.status = 'ready'"""


@router.get("/reports")
def my_reports(
    days: int = Query(REPORT_DAYS, ge=1, le=REPORT_DAYS, description="최근 며칠 치(오늘 포함). 안 보내면 60"),
    cafeteria=Depends(current_cafeteria),
    db=DB,
):
    """리포트 보관함: 최근 days일 동안 반영된 의견이 담긴 끼니 리포트 (최신부터, 같은 날은 끼니 순서로).
    리포트는 서버가 끼니가 끝나면 만든다 (app/push.py)."""
    rows = db.execute(f"{REPORT_SQL} AND r.date > %(since)s",
                      {"cid": cafeteria["id"], "since": today() - timedelta(days=days)}).fetchall()
    return sorted((r for r in rows if r["count"]),
                  key=lambda r: (-r["date"].toordinal(), MEAL_TYPES.index(r["meal_type"])))


@router.get("/reports/{day}/{meal_type}")
def report_detail(day: date, meal_type: MealType, cafeteria=Depends(current_cafeteria), db=DB):
    """끼니 리포트 하나와 담긴 의견. late는 리포트를 확정한 뒤에 반영된 의견."""
    r = db.execute(f"{REPORT_SQL} AND r.date = %(day)s AND r.meal_type = %(meal)s",
                   {"cid": cafeteria["id"], "day": day, "meal": meal_type}).fetchone()
    if not (r and r["count"]):
        raise HTTPException(404, "이 끼니의 리포트가 없어요.")
    r["feedbacks"] = db.execute(
        """SELECT id, content, created_at, shown_at, added_late AS late FROM feedbacks
           WHERE report_id = %s AND status = 'accepted' ORDER BY created_at, id""", (r["id"],)).fetchall()
    return r


class OwnerPush(BaseModel):
    token: str = Field(min_length=1, max_length=4096)
    on: bool


@router.put("/push", status_code=204)
def subscribe_push(body: OwnerPush, cafeteria=Depends(current_cafeteria), db=DB):
    """이 기기에서 내 식당 알림(끼니 리포트·메뉴 미등록)을 켜거나 끈다 (#102).
    한 기기는 한 식당 알림만 받는다 (다른 식당으로 로그인해 켜면 그 식당으로 바뀐다)."""
    if body.on:
        db.execute(
            """INSERT INTO push_tokens (token, role, cafeteria_ids) VALUES (%s, 'owner', %s)
               ON CONFLICT (token, role) DO UPDATE SET cafeteria_ids = EXCLUDED.cafeteria_ids, updated_at = now()""",
            (body.token, [cafeteria["id"]]))
    else:
        db.execute("DELETE FROM push_tokens WHERE token = %s AND role = 'owner'", (body.token,))
    return Response(status_code=204)


# ---------- 운영진(JBOB 팀)에게 요청 ----------

REQUESTS_PER_DAY = 20  # 식당 하나가 하루에 보낼 수 있는 요청 수 (실수로 여러 번 눌러도 채널이 넘치지 않게)


class OwnerRequest(BaseModel):
    kind: Literal["bug", "feature", "etc"]  # 오류 · 기능 요청 · 기타
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


@router.post("/requests", status_code=201)
def send_request(body: OwnerRequest, tasks: BackgroundTasks, cafeteria=Depends(current_cafeteria), db=DB):
    """식당이 운영진에게 오류·기능 요청을 보낸다. 시트 '식당서비스의견' 탭에 적고 디스코드에 알린다."""
    sent = db.execute("SELECT count(*) AS n FROM owner_requests WHERE cafeteria_id = %s AND created_at >= current_date",
                      (cafeteria["id"],)).fetchone()["n"]
    if sent >= REQUESTS_PER_DAY:
        raise HTTPException(429, "오늘은 요청을 더 보낼 수 없어요. 내일 다시 보내 주세요.")
    row = db.execute("INSERT INTO owner_requests (cafeteria_id, kind, content) VALUES (%s, %s, %s) RETURNING id",
                     (cafeteria["id"], body.kind, body.content)).fetchone()
    saved = db.execute(f"{sheets.REQUEST_ROW_SQL} WHERE r.id = %s", (row["id"],)).fetchone()
    # 시트와 디스코드에는 답을 보낸 뒤에 쓴다 (식당이 기다리지 않게)
    tasks.add_task(sheets.append_requests, [saved])
    tasks.add_task(discord.notify_request, saved)
    return {"id": row["id"], "status": "open"}


@router.get("/requests")
def my_requests(cafeteria=Depends(current_cafeteria), db=DB):
    """내 식당이 보낸 요청과 처리 상태 (최근 20개). 시트에서 바꾼 상태를 먼저 옮긴다."""
    sheets.sync_requests(db)
    return db.execute(
        "SELECT id, kind, content, status, created_at, handled_at FROM owner_requests WHERE cafeteria_id = %s ORDER BY id DESC LIMIT 20",
        (cafeteria["id"],),
    ).fetchall()
