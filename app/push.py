"""Firebase 푸시 알림 (#102). Firebase Cloud Messaging(FCM) HTTP v1로 휴대폰·PC 브라우저에 알림을 보낸다.

받는 사람과 알림
- 학생(고른 식당만): 그날 그 끼니 첫 배식 사진, 품절, 공지
- 식당(사장님): 끝난 끼니의 리포트(반영된 학생 의견을 끼니마다 묶어서. 의견마다 따로 알리지 않는다), 끼니 시작 30분·15분 전까지 메뉴나 배식 사진이 없을 때

기기마다 받은 토큰을 push_tokens에 적는다. 한 브라우저는 학생 화면과 식당 화면이 같은 토큰을 쓰므로 (토큰, 역할)로 나눠 적는다.
같은 알림을 두 번 보내지 않도록 보내기 전에 push_sent에 이름(key)을 먼저 적고, 이미 있으면 보내지 않는다.
FIREBASE_PROJECT_ID나 서비스 계정 파일이 없으면 아무것도 보내지 않는다 (나머지 기능은 그대로 된다).
서비스 계정 파일은 FIREBASE_SERVICE_ACCOUNT_FILE, 없으면 시트에 쓰는 GOOGLE_SERVICE_ACCOUNT_FILE을 쓴다 (같은 구글 프로젝트라면 하나로 된다).
"""

import asyncio
import logging
import os
from datetime import date, datetime, timedelta
from functools import cache

from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

from app import seed, sheets
from app.ai import meal_name
from app.db import KST, connect, today

log = logging.getLogger(__name__)

TICK_SECONDS = 60
REMIND_BEFORE = (30, 15)  # 끼니 시작 몇 분 전에 메뉴가 없으면 사장님께 알릴지


@cache
def _session():
    project = os.environ.get("FIREBASE_PROJECT_ID")
    key_file = os.environ.get("FIREBASE_SERVICE_ACCOUNT_FILE") or os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE")
    if not (project and key_file):
        return None
    creds = service_account.Credentials.from_service_account_file(key_file, scopes=["https://www.googleapis.com/auth/firebase.messaging"])
    return AuthorizedSession(creds), f"https://fcm.googleapis.com/v1/projects/{project}/messages:send"


def enabled() -> bool:
    return _session() is not None


def claim(db, key: str) -> bool:
    """이 알림을 아직 안 보냈으면 보냈다고 적고 True. 이미 보냈으면 False."""
    return db.execute("INSERT INTO push_sent (key) VALUES (%s) ON CONFLICT DO NOTHING RETURNING key", (key,)).fetchone() is not None


def _tokens(db, role: str, cafeteria_id: int) -> list[str]:
    rows = db.execute("SELECT token FROM push_tokens WHERE role = %s AND %s = ANY(cafeteria_ids)", (role, cafeteria_id))
    return [r["token"] for r in rows]


# 식당별 아이콘 (Azik-FE public/icons/{이름}-192.png, src/lib/homeIcon.ts 의 OWNER_ICONS 와 같은 이름)
OWNER_ICONS = {"교수회관": "faculty", "6호관": "bldg6", "1호관": "bldg1", "백두관": "baekdu"}


def send(tokens: list[str], title: str, body: str, url: str, tag: str, icon: str | None = None):
    """토큰마다 알림 하나를 보낸다. 앱을 지웠거나 알림을 끈 기기의 토큰은 지운다.
    알림 모양은 화면의 서비스 워커(sw.js)가 data를 읽어 만든다 (아이폰 Safari도 같은 방식)."""
    s = _session()
    if not (s and tokens):
        return
    http, url_send = s
    gone = []
    for token in tokens:
        message = {
            "token": token,
            "data": {"title": title, "body": body, "url": url, "tag": tag} | ({"icon": icon} if icon else {}),
            # 끼니 알림은 한 시간이 지나면 의미가 없다. 그 사이 꺼져 있던 기기에는 보내지 않는다
            "webpush": {"headers": {"Urgency": "high", "TTL": "3600"}},
        }
        try:
            r = http.post(url_send, json={"message": message}, timeout=10)
            if r.status_code in (400, 404) and ("UNREGISTERED" in r.text or "registration token" in r.text):
                gone.append(token)
            elif r.status_code >= 400:
                log.warning("푸시 실패 %s: %s", r.status_code, r.text[:200])
        except Exception:
            log.exception("푸시 실패")
    if gone:
        with connect() as db:
            db.execute("DELETE FROM push_tokens WHERE token = ANY(%s)", (gone,))


def to_students(cafeteria_id: int, title: str, body: str, url: str, tag: str):
    with connect() as db:
        tokens = _tokens(db, "student", cafeteria_id)
    send(tokens, title, body, url, tag)


def to_owner(cafeteria_id: int, title: str, body: str, url: str, tag: str):
    """사장님 알림에는 그 식당 아이콘을 붙인다 (학생 알림은 화면이 학생 아이콘을 쓴다)."""
    with connect() as db:
        tokens = _tokens(db, "owner", cafeteria_id)
        c = db.execute("SELECT name FROM cafeterias WHERE id = %s", (cafeteria_id,)).fetchone()
    name = OWNER_ICONS.get(c["name"]) if c else None
    send(tokens, title, body, url, tag, f"/icons/{name}-192.png" if name else None)


def _short_date(d: date) -> str:
    return f"{d.month}월 {d.day}일"


def _names(names: list[str], limit: int = 4) -> str:
    return ", ".join(names[:limit]) + (f" 외 {len(names) - limit}개" if len(names) > limit else "")


# ---------- 식당이 올리는 순간 보내는 학생 알림 (BackgroundTasks로 부른다) ----------

def photo_posted(cafeteria_id: int, meal_type: str, day: date):
    """그날 그 끼니 첫 배식 사진이 올라오면 학생에게 알린다. 지우고 다시 올려도 한 번만."""
    if not enabled():
        return
    with connect() as db:
        if not claim(db, f"photo:{cafeteria_id}:{day}:{meal_type}"):
            return
        c = db.execute("SELECT name, meal_types FROM cafeterias WHERE id = %s", (cafeteria_id,)).fetchone()
        items = [r["name"] for r in db.execute(
            "SELECT name FROM menu_items WHERE cafeteria_id = %s AND date = %s AND meal_type = %s ORDER BY sort_order, id",
            (cafeteria_id, day, meal_type))]
    meal = meal_name(meal_type, c["meal_types"])
    to_students(cafeteria_id, f"{c['name']} {meal} 사진이 올라왔어요", _names(items) or "오늘 배식 사진을 확인해 보세요",
                f"/cafeterias/{cafeteria_id}", f"photo-{cafeteria_id}-{meal_type}")


def sold_out(menu_item_id: int, day: date, substitute: str | None):
    """메뉴가 품절되면 학생에게 알린다. 대체 메뉴만 바꿔 다시 저장하면 보내지 않는다."""
    if not enabled():
        return
    with connect() as db:
        if not claim(db, f"soldout:{menu_item_id}:{day}"):
            return
        r = db.execute(
            """SELECT m.name, m.meal_type, c.id, c.name AS cafeteria, c.meal_types
               FROM menu_items m JOIN cafeterias c ON c.id = m.cafeteria_id WHERE m.id = %s""", (menu_item_id,)).fetchone()
    if not r:
        return
    body = f"{r['name']} 품절" + (f" · 대신 {substitute}" if substitute else "")
    to_students(r["id"], f"{r['cafeteria']} {meal_name(r['meal_type'], r['meal_types'])} 품절", body,
                f"/cafeterias/{r['id']}", f"soldout-{menu_item_id}")


def notice_posted(cafeteria_id: int, meal_type: str, content: str):
    if not enabled():
        return
    with connect() as db:
        c = db.execute("SELECT name, meal_types FROM cafeterias WHERE id = %s", (cafeteria_id,)).fetchone()
    to_students(cafeteria_id, f"{c['name']} {meal_name(meal_type, c['meal_types'])} 공지", content,
                f"/cafeterias/{cafeteria_id}", f"notice-{cafeteria_id}-{meal_type}")


# ---------- 1분마다 확인해서 보내는 식당 알림 ----------

def open_meals(db, day: date) -> list[dict]:
    """그날 여는 끼니와 시각. 요일 휴무·공휴일·방학은 뺀다."""
    rows = db.execute(
        """SELECT c.id, c.name, c.menu_fixed, c.meal_types, h.meal_type, h.open_time, h.close_time
           FROM meal_hours h JOIN cafeterias c ON c.id = h.cafeteria_id
           WHERE %s = ANY(h.weekdays) AND %s = ANY(c.open_weekdays) AND h.meal_type = ANY(c.meal_types)""",
        (day.isoweekday(), day.isoweekday())).fetchall()
    return [r for r in rows if not seed.off_note(r["name"], day, r["meal_type"])]


# ---------- 끼니 리포트 (meal_reports) ----------
# 학생 의견을 하나씩 알리지 않고, 끼니가 끝나면 그 끼니에 반영된 의견을 리포트 하나로 묶어 사장님께 한 번 알린다.
#   ① 끝난 지 GRACE가 지난 끼니마다 리포트 줄을 만든다 (collecting)
#   ② 검토를 기다리는 의견이 있으면 시트에서 운영진이 고른 상태를 읽어온다
#   ③ 검토가 끝났거나 MAX_WAIT가 지나면 반영된 의견을 담아 확정한다 (ready / empty)
#   ④ 확정한 뒤에 반영된 의견은 그 리포트에 늦게 담는다 (added_late). empty였으면 ready가 된다
#   ⑤ 아직 안 알린 ready 리포트를 알린다 (리포트마다 한 번)

GRACE = timedelta(minutes=30)  # 끼니가 끝나고 학생이 늦게 쓰는 의견까지 기다리는 시간
MAX_WAIT = timedelta(hours=2)  # 운영진 검토를 기다리는 가장 긴 시간 (끼니가 끝난 때부터)
STALE = timedelta(hours=6)  # 끼니가 끝나고 이만큼 지난 리포트는 알리지 않는다 (서버가 꺼져 있다 켜져도 새벽에 점심 리포트가 가지 않게)
SHEET_SYNC_EVERY = timedelta(minutes=5)  # 시트 전체를 읽으므로 기다리는 의견이 있어도 이 간격보다 자주 읽지 않는다
REPORT_DAYS = 60  # 이보다 오래된 의견은 늦게 반영돼도 리포트에 담지 않는다

# 리포트 r과 같은 끼니의 식당 의견 f. 학생이 쓴 한국 날짜로 묶는다 (DB 세션 시간대가 한국이라 date를 한국 자정으로 비교한다)
SAME_MEAL = """f.kind = 'cafeteria' AND f.cafeteria_id = r.cafeteria_id AND f.meal_type = r.meal_type
               AND f.created_at >= r.date AND f.created_at < r.date + 1"""
COUNT_SQL = "(SELECT count(*) FROM feedbacks f WHERE f.report_id = r.id AND f.status = 'accepted')"

_last_sheet_sync: datetime | None = None


def _open_reports(db, now: datetime):
    """① 오늘과 어제 끼니 중 끝난 지 GRACE가 지난 것. 어제까지 보는 것은 자정을 넘기거나 서버가 꺼져 있던 끼니를 놓치지 않기 위해서다."""
    for day in (now.date() - timedelta(days=1), now.date()):
        for h in open_meals(db, day):
            closes = datetime.combine(day, h["close_time"], KST)
            if now >= closes + GRACE:
                db.execute("""INSERT INTO meal_reports (cafeteria_id, date, meal_type, closes_at) VALUES (%s, %s, %s, %s)
                              ON CONFLICT DO NOTHING""", (h["id"], day, h["meal_type"], closes))


def _sync_sheet(db, now: datetime):
    """② 리포트를 만든 끼니에 운영진이 아직 검토하지 않은 의견이 있으면 시트의 상태를 읽어온다.
    디스코드 버튼은 DB에 바로 쓰지만 시트에서 고른 상태는 읽어 와야 DB에 들어온다."""
    global _last_sheet_sync
    if _last_sheet_sync and abs(now - _last_sheet_sync) < SHEET_SYNC_EVERY:
        return
    waiting = db.execute(
        f"""SELECT 1 FROM meal_reports r JOIN feedbacks f ON {SAME_MEAL}
            WHERE f.status = 'pending' AND r.date >= %s LIMIT 1""", (now.date() - timedelta(days=1),)).fetchone()
    if waiting:
        _last_sheet_sync = now
        sheets.sync(db)


def _close_reports(db, now: datetime):
    """③ 검토를 기다리는 의견이 없거나 MAX_WAIT가 지난 collecting 리포트에 반영된 의견을 담아 확정한다."""
    rows = db.execute(
        f"""SELECT r.id, r.closes_at, count(f.id) FILTER (WHERE f.status = 'pending') AS waiting
            FROM meal_reports r LEFT JOIN feedbacks f ON {SAME_MEAL}
            WHERE r.status = 'collecting' GROUP BY r.id""").fetchall()
    for r in rows:
        if r["waiting"] and now < r["closes_at"] + MAX_WAIT:
            continue
        n = len(db.execute(
            f"""UPDATE feedbacks f SET report_id = r.id FROM meal_reports r
                WHERE r.id = %s AND {SAME_MEAL} AND f.status = 'accepted' AND f.report_id IS NULL RETURNING f.id""",
            (r["id"],)).fetchall())
        db.execute("UPDATE meal_reports SET status = %s, generated_at = %s WHERE id = %s AND status = 'collecting'",
                   ("ready" if n else "empty", now, r["id"]))


def _attach_late(db, now: datetime):
    """④ 확정한 리포트의 끼니에 나중에 반영된 의견을 담는다. 담긴 의견이 생긴 empty 리포트는 ready가 되어 ⑤에서 알린다."""
    db.execute(
        f"""WITH late AS (
                UPDATE feedbacks f SET report_id = r.id, added_late = true FROM meal_reports r
                WHERE r.status <> 'collecting' AND {SAME_MEAL} AND f.status = 'accepted' AND f.report_id IS NULL
                  AND f.created_at > %s
                RETURNING r.id)
            UPDATE meal_reports SET status = 'ready' WHERE status = 'empty' AND id IN (SELECT id FROM late)""",
        (now - timedelta(days=REPORT_DAYS),))


def _report_pushes(db, now: datetime) -> list[tuple]:
    """⑤ 아직 안 알린 ready 리포트를 알린 것으로 적고 보낼 알림을 돌려준다. 너무 늦은 리포트와 담긴 의견이 다시 0개가 된 리포트는 적기만 한다."""
    rows = db.execute(
        f"""UPDATE meal_reports r SET notified_at = %s FROM cafeterias c
            WHERE r.status = 'ready' AND r.notified_at IS NULL AND c.id = r.cafeteria_id
            RETURNING r.cafeteria_id, r.date, r.meal_type, r.closes_at, c.meal_types, {COUNT_SQL} AS n""", (now,)).fetchall()
    out = []
    for r in rows:
        if not r["n"] or now - r["closes_at"] > STALE:
            continue
        day, meal = r["date"], meal_name(r["meal_type"], r["meal_types"])
        out.append((r["cafeteria_id"], f"{_short_date(day)} {meal} 리포트가 나왔어요", f"학생 의견 {r['n']}개를 정리했어요",
                    f"/owner/feedback/reports/{day}/{r['meal_type']}", f"report-{day}-{r['meal_type']}"))
    return out


def _reports(db, now: datetime) -> list[tuple]:
    _open_reports(db, now)
    _sync_sheet(db, now)
    _close_reports(db, now)
    _attach_late(db, now)
    return _report_pushes(db, now)


def _reminders(db, now: datetime) -> list[tuple]:
    """끼니 시작 30분·15분 전에 오늘 메뉴나 배식 사진이 없으면 사장님께 알린다. 시작 시각이 같은 끼니(간편식·조식)는 한 알림으로 묶는다.
    메뉴 대신 안내('미운영' 등)를 올린 끼니는 쉬는 끼니로 보고 알리지 않는다. 고정 메뉴 식당(교수회관)은 올릴 것이 없어 뺀다."""
    day = now.date()
    have_menu = {(r["cafeteria_id"], r["meal_type"]) for r in db.execute(
        "SELECT DISTINCT cafeteria_id, meal_type FROM menu_items WHERE date = %s", (day,))}
    have_photo = {(r["cafeteria_id"], r["meal_type"]) for r in db.execute(
        "SELECT DISTINCT cafeteria_id, meal_type FROM food_photos WHERE date = %s", (day,))}
    have_note = {(r["cafeteria_id"], r["meal_type"]) for r in db.execute(
        "SELECT cafeteria_id, meal_type FROM meal_notes WHERE date = %s", (day,))}
    groups = {}  # (식당, 시작 시각, 몇 분 전) → [(끼니, 없는 것)]
    for h in open_meals(db, day):
        key = (h["id"], h["meal_type"])
        if h["menu_fixed"] or key in have_note or (key in have_menu and key in have_photo):
            continue
        start = datetime.combine(day, h["open_time"], KST)
        for minutes in REMIND_BEFORE:
            # 30분 전 알림은 30~15분 전 사이에, 15분 전 알림은 15분 전~시작 사이에 보낸다 (서버가 잠깐 꺼져 있었어도 놓치지 않게)
            later = min((m for m in REMIND_BEFORE if m < minutes), default=0)
            if start - timedelta(minutes=minutes) <= now < start - timedelta(minutes=later):
                groups.setdefault((h["id"], h["open_time"], minutes), []).append((h, key in have_menu))
    out = []
    for (cid, open_time, minutes), meals in groups.items():
        if not claim(db, f"remind:{cid}:{day}:{open_time:%H%M}:{minutes}"):
            continue
        names = "·".join(meal_name(h["meal_type"], h["meal_types"]) for h, _ in meals)
        no_menu = not all(has for _, has in meals)
        title = f"{names} 시작 {minutes}분 전이에요"
        body = "오늘 메뉴가 아직 없어요. 메뉴를 올려 주세요" if no_menu else "배식 사진을 올리면 학생들에게 알림이 가요"
        out.append((cid, title, body, "/owner/menu" if no_menu else "/owner", f"remind-{open_time:%H%M}"))
    return out


def tick(now: datetime | None = None):
    """1분마다 한 번. 보낼 식당 알림을 먼저 모두 기록(commit)한 뒤 보낸다 (보내는 동안 DB를 붙잡지 않게)."""
    now = now or datetime.now(KST)
    with connect() as db:
        db.execute("DELETE FROM push_sent WHERE at < now() - interval '2 days'")  # 날짜가 들어간 이름이라 이틀 지나면 필요 없다
        out = _reports(db, now) + _reminders(db, now)
    for cid, title, body, url, tag in out:
        to_owner(cid, title, body, url, tag)


async def run_forever():
    """서버가 켜져 있는 동안 1분마다 tick. 실패해도 다음 분에 다시 한다."""
    while True:
        try:
            await asyncio.to_thread(tick)
        except Exception:
            log.exception("푸시 확인 실패")
        await asyncio.sleep(TICK_SECONDS)

