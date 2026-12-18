"""푸시 알림 (#102): 기기 등록, 식당이 올릴 때 학생 알림, 1분마다 확인하는 사장님 알림."""
import os
from datetime import datetime, time, timedelta
from types import SimpleNamespace

os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL", "postgresql:///azik_test")

import pytest
from fastapi.testclient import TestClient

from app import push
from app.db import KST, connect, init_schema, today
from app.main import app
from app.seed import seed

JPG = b"\xff\xd8\xff\xe0" + b"0" * 100


@pytest.fixture(scope="module")
def ctx():
    with connect() as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    init_schema()
    with connect() as conn:
        cafs = {name: {"slug": slug, "pin": pin} for name, slug, pin in seed(conn)}
        for r in conn.execute("SELECT id, name FROM cafeterias"):
            cafs[r["name"]]["id"] = r["id"]
    with TestClient(app) as c:
        for caf in cafs.values():
            r = c.post("/api/owner/login", json={"slug": caf["slug"], "pin": caf["pin"]})
            caf["auth"] = {"Authorization": f"Bearer {r.json()['token']}"}
        yield c, cafs


@pytest.fixture(autouse=True)
def fcm(monkeypatch):
    """진짜 FCM 대신 보낸 알림을 fcm.sent에 모은다. fcm.gone에 있는 토큰은 앱을 지운 기기처럼 404로 답한다."""
    fcm = SimpleNamespace(sent=[], gone=set())

    def post(url, json, timeout):
        m = json["message"]
        if m["token"] in fcm.gone:
            return SimpleNamespace(status_code=404, text='{"error": {"status": "NOT_FOUND", "details": [{"errorCode": "UNREGISTERED"}]}}')
        fcm.sent.append((m["token"], m["data"]))
        return SimpleNamespace(status_code=200, text="{}")

    monkeypatch.setattr(push, "_session", lambda: (SimpleNamespace(post=post), "fake"))
    monkeypatch.setattr("app.owner.put_photo", lambda key, data, ct: f"https://fake-s3/{key}")
    with connect() as db:
        db.execute("DELETE FROM push_tokens; DELETE FROM push_sent; DELETE FROM food_photos; DELETE FROM sold_outs;"
                   "DELETE FROM notices; DELETE FROM feedbacks; DELETE FROM menu_items WHERE date IS NOT NULL; DELETE FROM meal_notes")
    return fcm


def at(hhmm: str, day=None) -> datetime:
    return datetime.combine(day or today(), time.fromisoformat(hhmm), KST)


def tokens(role):
    with connect() as db:
        return {r["token"]: r["cafeteria_ids"] for r in db.execute("SELECT * FROM push_tokens WHERE role = %s", (role,))}


# ---------- 기기 등록 ----------

def test_student_subscribe_and_unsubscribe(ctx):
    c, cafs = ctx
    one, six = cafs["1호관"]["id"], cafs["6호관"]["id"]
    assert c.put("/api/push", json={"token": "t1", "cafeteria_ids": [one, six, one]}).status_code == 204
    assert tokens("student") == {"t1": sorted([one, six])}
    assert c.put("/api/push", json={"token": "t1", "cafeteria_ids": [six]}).status_code == 204
    assert tokens("student") == {"t1": [six]}
    assert c.put("/api/push", json={"token": "t1", "cafeteria_ids": [9999]}).status_code == 404
    assert c.put("/api/push", json={"token": "t1", "cafeteria_ids": []}).status_code == 204
    assert tokens("student") == {}


def test_owner_subscribe_needs_login_and_keeps_student_row(ctx):
    c, cafs = ctx
    one = cafs["1호관"]
    assert c.put("/api/owner/push", json={"token": "t1", "on": True}).status_code == 401
    c.put("/api/push", json={"token": "t1", "cafeteria_ids": [cafs["6호관"]["id"]]})
    assert c.put("/api/owner/push", json={"token": "t1", "on": True}, headers=one["auth"]).status_code == 204
    assert tokens("owner") == {"t1": [one["id"]]}
    assert tokens("student") == {"t1": [cafs["6호관"]["id"]]}  # 같은 브라우저의 학생 알림은 그대로
    c.put("/api/owner/push", json={"token": "t1", "on": False}, headers=one["auth"])
    assert tokens("owner") == {}


# ---------- 학생 알림 ----------

def test_first_photo_of_meal_notifies_subscribed_students_once(ctx, fcm):
    c, cafs = ctx
    one, six = cafs["1호관"], cafs["6호관"]
    c.put("/api/push", json={"token": "fan", "cafeteria_ids": [one["id"]]})
    c.put("/api/push", json={"token": "other", "cafeteria_ids": [six["id"]]})
    with connect() as db:
        for i, name in enumerate(["돈가스", "백미밥", "미소국", "샐러드", "김치", "요구르트"]):
            db.execute("INSERT INTO menu_items (cafeteria_id, date, meal_type, name, sort_order) VALUES (%s, %s, 'lunch', %s, %s)",
                       (one["id"], today(), name, i))
    send = lambda: c.post("/api/owner/photos", data={"meal_type": "lunch"}, files={"image": ("a.jpg", JPG)}, headers=one["auth"])
    assert send().status_code == 201
    assert fcm.sent == [("fan", {"title": "1호관 중식 사진이 올라왔어요", "body": "돈가스, 백미밥, 미소국, 샐러드 외 2개",
                                 "url": f"/cafeterias/{one['id']}", "tag": f"photo-{one['id']}-lunch"})]
    send()  # 같은 끼니 두 번째 사진
    with connect() as db:
        db.execute("DELETE FROM food_photos")
    send()  # 지우고 다시 올려도
    assert len(fcm.sent) == 1


def test_sold_out_and_notice_notify_students(ctx, fcm):
    c, cafs = ctx
    six = cafs["6호관"]
    c.put("/api/push", json={"token": "fan", "cafeteria_ids": [six["id"]]})
    with connect() as db:
        item = db.execute("INSERT INTO menu_items (cafeteria_id, date, meal_type, name) VALUES (%s, %s, 'lunch', '떡갈비') RETURNING id",
                          (six["id"], today())).fetchone()["id"]
    c.put(f"/api/owner/sold-outs/{item}", json={"substitute": "돈가스"}, headers=six["auth"])
    c.put(f"/api/owner/sold-outs/{item}", json={"substitute": "치킨"}, headers=six["auth"])  # 대체만 바꾸면 다시 안 보낸다
    c.post("/api/owner/notices", json={"meal_type": "dinner", "content": "오늘 저녁은 쉬어요"}, headers=six["auth"])
    assert [(d["title"], d["body"]) for _, d in fcm.sent] == [
        ("6호관 중식 품절", "떡갈비 품절 · 대신 돈가스"),
        ("6호관 석식 공지", "오늘 저녁은 쉬어요"),
    ]


def test_gone_device_token_is_removed(ctx, fcm):
    c, cafs = ctx
    six = cafs["6호관"]
    c.put("/api/push", json={"token": "old", "cafeteria_ids": [six["id"]]})
    c.put("/api/push", json={"token": "new", "cafeteria_ids": [six["id"]]})
    fcm.gone.add("old")
    c.post("/api/owner/notices", json={"meal_type": "lunch", "content": "줄이 길어요"}, headers=six["auth"])
    assert [t for t, _ in fcm.sent] == ["new"]
    assert set(tokens("student")) == {"new"}


def test_nothing_is_sent_without_firebase(ctx, fcm, monkeypatch):
    c, cafs = ctx
    six = cafs["6호관"]
    monkeypatch.setattr(push, "_session", lambda: None)
    c.put("/api/push", json={"token": "fan", "cafeteria_ids": [six["id"]]})
    c.post("/api/owner/notices", json={"meal_type": "lunch", "content": "줄이 길어요"}, headers=six["auth"])
    assert fcm.sent == []


# ---------- 사장님 알림 (1분마다) ----------

def feedback(cid, meal, status="accepted", created_at=None):
    with connect() as db:
        db.execute("INSERT INTO feedbacks (kind, cafeteria_id, meal_type, content, source, status, created_at) "
                   "VALUES ('cafeteria', %s, %s, '맛있어요', 'web', %s, %s)", (cid, meal, status, created_at or at("12:00")))


def owner_device(c, caf, token="boss"):
    c.put("/api/owner/push", json={"token": token, "on": True}, headers=caf["auth"])


def a_weekday():
    """백두관·1호관 모두 여는 평일 (공휴일·방학이 아닌 날). 리포트·미등록 알림은 그날 운영 시간을 본다"""
    return datetime(2026, 12, 16).date()  # 수요일


def test_accepted_feedback_notifies_owner_once(ctx, fcm):
    c, cafs = ctx
    one = cafs["1호관"]
    owner_device(c, one)
    feedback(one["id"], "lunch", status="pending", created_at=datetime.now(KST))
    push.tick(at("10:00"))
    assert fcm.sent == []  # 운영진이 반영하기 전에는 안 보낸다
    with connect() as db:
        db.execute("UPDATE feedbacks SET status = 'accepted'")
    feedback(one["id"], "dinner", created_at=datetime.now(KST))
    push.tick(at("10:00"))
    push.tick(at("10:01"))
    assert [(t, d["title"], d["body"]) for t, d in fcm.sent] == [("boss", "학생 의견이 새로 왔어요", "새 의견 2개를 확인해 보세요")]


def test_report_after_meal_closes(ctx, fcm):
    c, cafs = ctx
    one = cafs["1호관"]
    day = a_weekday()
    owner_device(c, one)
    feedback(one["id"], "lunch", created_at=at("12:00", day))
    feedback(one["id"], "lunch", created_at=at("12:30", day))
    with connect() as db:
        db.execute("UPDATE feedbacks SET pushed_at = now()")  # 의견 알림은 따로 본다
    push.tick(at("13:59", day))
    assert fcm.sent == []  # 1호관 중식은 14:00에 끝난다
    push.tick(at("14:00", day))
    push.tick(at("14:01", day))
    assert [d for _, d in fcm.sent] == [{"title": "12월 16일 중식 리포트가 나왔어요", "body": "학생 의견 2개를 정리했어요",
                                         "url": "/owner/feedback/reports/2026-12-16/lunch", "tag": "report-2026-12-16-lunch"}]


def test_reports_list(ctx):
    c, cafs = ctx
    one = cafs["1호관"]
    feedback(one["id"], "lunch", created_at=at("12:00"))
    feedback(one["id"], "lunch", created_at=at("12:10"))
    feedback(one["id"], "breakfast", created_at=at("08:00"))
    feedback(one["id"], "dinner", created_at=at("18:00") - timedelta(days=1))
    feedback(one["id"], "dinner", status="blocked")
    feedback(cafs["6호관"]["id"], "lunch")
    r = c.get("/api/owner/reports", headers=one["auth"])
    assert [(x["date"], x["meal_type"], x["count"]) for x in r.json()] == [
        (str(today()), "breakfast", 1), (str(today()), "lunch", 2), (str(today() - timedelta(days=1)), "dinner", 1)]


def test_menu_reminders_30_and_15_minutes_before(ctx, fcm):
    c, cafs = ctx
    one = cafs["1호관"]
    day = a_weekday()
    owner_device(c, one)
    push.tick(at("06:59", day))
    assert fcm.sent == []
    push.tick(at("07:00", day))  # 07:30 간편식·조식 30분 전
    push.tick(at("07:05", day))
    push.tick(at("07:15", day))  # 15분 전
    assert [(d["title"], d["body"], d["url"]) for _, d in fcm.sent] == [
        ("간편식·조식 시작 30분 전이에요", "오늘 메뉴가 아직 없어요. 메뉴를 올려 주세요", "/owner/menu"),
        ("간편식·조식 시작 15분 전이에요", "오늘 메뉴가 아직 없어요. 메뉴를 올려 주세요", "/owner/menu"),
    ]


def test_reminder_asks_for_photo_when_menu_is_up_and_stops_when_both_are(ctx, fcm):
    c, cafs = ctx
    one = cafs["1호관"]
    day = a_weekday()
    owner_device(c, one)
    with connect() as db:
        db.execute("INSERT INTO menu_items (cafeteria_id, date, meal_type, name) VALUES (%s, %s, 'lunch', '돈가스')", (one["id"], day))
    push.tick(at("10:30", day))  # 11:00 중식 30분 전: 메뉴는 있고 사진이 없다
    with connect() as db:
        db.execute("INSERT INTO food_photos (cafeteria_id, date, meal_type, image_url) VALUES (%s, %s, 'lunch', 'x')", (one["id"], day))
    push.tick(at("10:45", day))  # 15분 전: 둘 다 있다
    assert [d["body"] for _, d in fcm.sent] == ["배식 사진을 올리면 학생들에게 알림이 가요"]


def test_no_reminder_for_closed_or_fixed_meals(ctx, fcm):
    c, cafs = ctx
    one, prof, baekdu = cafs["1호관"], cafs["교수회관"], cafs["백두관"]
    for caf in (one, prof, baekdu):
        owner_device(c, caf, token=caf["slug"])
    with connect() as db:
        db.execute("INSERT INTO meal_notes (cafeteria_id, date, meal_type, note) VALUES (%s, %s, 'lunch', '미운영')", (one["id"], a_weekday()))
    sent_to = lambda: {t for t, _ in fcm.sent}
    push.tick(at("10:30", a_weekday()))  # 1호관 중식은 미운영이라 올렸고, 교수회관(11:00 전)은 고정 메뉴
    assert sent_to() == {baekdu["slug"]}  # 백두관 11:00 정식은 알린다
    push.tick(at("07:00", datetime(2026, 12, 19).date()))  # 토요일: 1호관 아침 휴무
    push.tick(at("16:30", datetime(2026, 12, 23).date()))  # 방학: 백두관 석식 미운영 (1호관 석식은 알린다)
    assert [d["title"] for t, d in fcm.sent if t == baekdu["slug"]] == ["중식-정식 시작 30분 전이에요"]
    assert [d["title"] for t, d in fcm.sent if t == one["slug"]] == ["석식 시작 30분 전이에요"]
    assert prof["slug"] not in sent_to()
