"""푸시 알림 (#102): 기기 등록, 식당이 올릴 때 학생 알림, 1분마다 확인하는 사장님 알림."""
import os
from datetime import datetime, time, timedelta
from types import SimpleNamespace

os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL", "postgresql:///azik_test")

import pytest
from fastapi.testclient import TestClient

from app import push
from app import sheets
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
                   "DELETE FROM notices; DELETE FROM feedbacks; DELETE FROM meal_reports; DELETE FROM menu_items WHERE date IS NOT NULL;"
                   "DELETE FROM meal_notes")
    monkeypatch.setattr(push, "_last_sheet_sync", None)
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


# ---------- 사장님 알림: 끼니 리포트 (1분마다) ----------

def feedback(cid, meal, status="accepted", created_at=None) -> int:
    with connect() as db:
        return db.execute("INSERT INTO feedbacks (kind, cafeteria_id, meal_type, content, source, status, created_at) "
                          "VALUES ('cafeteria', %s, %s, '맛있어요', 'web', %s, %s) RETURNING id",
                          (cid, meal, status, created_at or at("12:00"))).fetchone()["id"]


def set_status(fid, status):
    with connect() as db:
        db.execute("UPDATE feedbacks SET status = %s WHERE id = %s", (status, fid))


def owner_device(c, caf, token="boss"):
    c.put("/api/owner/push", json={"token": token, "on": True}, headers=caf["auth"])


def a_weekday():
    """백두관·1호관 모두 여는 평일 (공휴일·방학이 아닌 날). 리포트·미등록 알림은 그날 운영 시간을 본다"""
    return datetime(2026, 12, 16).date()  # 수요일


def report_pushes(fcm):
    return [(d["title"], d["body"]) for _, d in fcm.sent if d["tag"].startswith("report")]


def test_accepted_feedback_alone_does_not_notify(ctx, fcm):
    """의견마다 바로 알리지 않는다. 끼니가 끝나야 리포트로 묶어 알린다"""
    c, cafs = ctx
    one = cafs["1호관"]
    day = a_weekday()
    owner_device(c, one)
    feedback(one["id"], "lunch", created_at=at("12:00", day))
    push.tick(at("12:01", day))
    push.tick(at("13:59", day))
    assert fcm.sent == []


def test_report_30_minutes_after_meal_closes(ctx, fcm):
    c, cafs = ctx
    one = cafs["1호관"]
    day = a_weekday()
    owner_device(c, one)
    feedback(one["id"], "lunch", created_at=at("12:00", day))
    feedback(one["id"], "lunch", created_at=at("12:30", day))
    feedback(one["id"], "lunch", status="blocked", created_at=at("12:40", day))
    feedback(one["id"], "dinner", created_at=at("12:50", day))  # 다른 끼니
    feedback(cafs["6호관"]["id"], "lunch", created_at=at("12:00", day))  # 다른 식당
    push.tick(at("14:29", day))
    assert fcm.sent == []  # 1호관 중식은 14:00에 끝나고, 늦게 쓰는 의견을 30분 기다린다
    push.tick(at("14:30", day))
    push.tick(at("14:31", day))
    assert [d for _, d in fcm.sent] == [{"title": "12월 16일 중식 리포트가 나왔어요", "body": "학생 의견 2개를 정리했어요",
                                         "url": "/owner/feedback/reports/2026-12-16/lunch", "tag": "report-2026-12-16-lunch",
                                         "icon": "/icons/bldg1-192.png"}]  # 사장님 알림은 그 식당 아이콘


def test_report_waits_for_review_up_to_two_hours(ctx, fcm):
    c, cafs = ctx
    one = cafs["1호관"]
    day = a_weekday()
    owner_device(c, one)
    feedback(one["id"], "lunch", created_at=at("12:00", day))
    waiting = feedback(one["id"], "lunch", status="pending", created_at=at("12:30", day))
    push.tick(at("14:30", day))
    assert fcm.sent == []  # 운영진이 아직 검토하지 않은 의견이 있다
    set_status(waiting, "accepted")
    push.tick(at("14:40", day))
    assert report_pushes(fcm) == [("12월 16일 중식 리포트가 나왔어요", "학생 의견 2개를 정리했어요")]

    feedback(one["id"], "dinner", created_at=at("18:00", day))
    feedback(one["id"], "dinner", status="pending", created_at=at("18:10", day))
    push.tick(at("20:59", day))  # 석식은 19:00에 끝난다. 검토를 기다리는 의견이 있으면 2시간까지 기다린다
    assert len(fcm.sent) == 1
    push.tick(at("21:00", day))
    assert report_pushes(fcm)[1] == ("12월 16일 석식 리포트가 나왔어요", "학생 의견 1개를 정리했어요")


def test_review_in_google_sheet_reaches_report(ctx, fcm, sheet):
    """시트에서 반영한 의견은 사장님이 화면을 열지 않아도 리포트에 담긴다"""
    c, cafs = ctx
    one = cafs["1호관"]
    day = a_weekday()
    owner_device(c, one)
    fid = feedback(one["id"], "lunch", status="pending", created_at=at("12:00", day))
    sheet.tabs[sheets.TABS["cafeteria"]].append([fid, "2026-12-16 12:00", "식당", "1호관", "중식", "맛있어요", "web", "반영"])
    push.tick(at("14:30", day))
    assert report_pushes(fcm) == [("12월 16일 중식 리포트가 나왔어요", "학생 의견 1개를 정리했어요")]


def test_meals_closed_while_server_was_off_or_before_midnight(ctx, fcm):
    """어제 끼니도 본다. 끝난 지 6시간이 넘은 리포트는 만들기만 하고 알리지 않는다 (새벽에 점심 리포트가 가지 않게)"""
    c, cafs = ctx
    one = cafs["1호관"]
    day = a_weekday()
    owner_device(c, one)
    feedback(one["id"], "lunch", created_at=at("12:00", day))
    feedback(one["id"], "dinner", created_at=at("18:00", day))
    push.tick(at("00:10", day + timedelta(days=1)))  # 서버가 오후 내내 꺼져 있다가 자정 넘어 켜졌다
    assert report_pushes(fcm) == [("12월 16일 석식 리포트가 나왔어요", "학생 의견 1개를 정리했어요")]
    with connect() as db:
        lunch = db.execute("SELECT status, notified_at FROM meal_reports WHERE cafeteria_id = %s AND date = %s AND meal_type = 'lunch'",
                           (one["id"], day)).fetchone()
    assert lunch["status"] == "ready" and lunch["notified_at"] is not None


def test_late_feedback_joins_report_and_empty_report_notifies_once(ctx, fcm):
    c, cafs = ctx
    one = cafs["1호관"]
    day = a_weekday()
    owner_device(c, one)
    feedback(one["id"], "lunch", created_at=at("12:00", day))
    push.tick(at("14:30", day))
    late = feedback(one["id"], "lunch", status="pending", created_at=at("15:00", day))  # 끼니가 끝나고 한참 뒤에 쓴 의견
    set_status(late, "accepted")
    push.tick(at("15:01", day))
    assert len(fcm.sent) == 1  # 이미 알린 리포트에 담기기만 한다

    push.tick(at("19:30", day))  # 석식: 의견이 없어 빈 리포트
    feedback(one["id"], "dinner", created_at=at("19:40", day))
    push.tick(at("19:41", day))
    push.tick(at("19:42", day))
    assert report_pushes(fcm)[1:] == [("12월 16일 석식 리포트가 나왔어요", "학생 의견 1개를 정리했어요")]

    with connect() as db:
        rows = db.execute("SELECT f.added_late FROM feedbacks f JOIN meal_reports r ON r.id = f.report_id "
                          "WHERE r.meal_type = 'lunch' ORDER BY f.created_at").fetchall()
    assert [r["added_late"] for r in rows] == [False, True]


# ---------- 사장님 화면: 오늘 의견 수 · 리포트 ----------

def test_today_counts(ctx, monkeypatch):
    c, cafs = ctx
    one = cafs["1호관"]
    day = a_weekday()
    monkeypatch.setattr("app.owner.today", lambda: day)
    feedback(one["id"], "breakfast", created_at=at("08:00", day))
    feedback(one["id"], "lunch", created_at=at("11:10", day))
    feedback(one["id"], "lunch", created_at=at("11:20", day))
    feedback(one["id"], "lunch", status="pending", created_at=at("11:30", day))
    feedback(one["id"], "lunch", status="blocked", created_at=at("11:40", day))
    feedback(one["id"], None, created_at=at("11:50", day))  # 끼니를 모르는 의견은 합계에만
    feedback(one["id"], "lunch", created_at=at("12:00", day - timedelta(days=1)))  # 어제
    feedback(cafs["6호관"]["id"], "lunch", created_at=at("12:00", day))
    push.tick(at("10:00", day))  # 간편식·조식(09:30에 끝남) 리포트가 나온다
    r = c.get("/api/owner/feedbacks/today", headers=one["auth"])
    assert r.status_code == 200
    body = r.json()
    assert (body["date"], body["total"]) == ("2026-12-16", 4)
    assert [(m["meal_type"], m["count"], m["reviewing"], m["report"] and m["report"]["status"]) for m in body["meals"]] == [
        ("simple", 0, 0, "empty"), ("breakfast", 1, 0, "ready"), ("lunch", 2, 1, None), ("dinner", 0, 0, None)]
    assert c.get("/api/owner/feedbacks/today").status_code == 401


def test_reports_list_and_detail(ctx, monkeypatch):
    c, cafs = ctx
    one, six = cafs["1호관"], cafs["6호관"]
    day = a_weekday()
    monkeypatch.setattr("app.owner.today", lambda: day)
    feedback(one["id"], "lunch", created_at=at("12:00", day))
    feedback(one["id"], "lunch", created_at=at("12:10", day))
    feedback(one["id"], "breakfast", created_at=at("08:00", day))
    feedback(one["id"], "dinner", created_at=at("18:00", day - timedelta(days=1)))
    feedback(one["id"], "lunch", created_at=at("12:00", day - timedelta(days=7)))  # 최근 7일 밖
    taken_back = feedback(one["id"], "dinner", created_at=at("18:00", day))
    for d in (day - timedelta(days=7), day - timedelta(days=1), day):
        push.tick(at("23:00", d))
    set_status(taken_back, "held")  # 리포트를 만든 뒤 운영진이 반영을 거두면 리포트에서 빠진다

    listed = lambda q="": [(r["date"], r["meal_type"], r["count"]) for r in c.get(f"/api/owner/reports{q}", headers=one["auth"]).json()]
    assert listed("?days=7") == [("2026-12-16", "breakfast", 1), ("2026-12-16", "lunch", 2), ("2026-12-15", "dinner", 1)]
    assert listed()[-1] == ("2026-12-09", "lunch", 1)  # 안 보내면 60일
    assert c.get("/api/owner/reports?days=0", headers=one["auth"]).status_code == 422
    assert c.get("/api/owner/reports?days=61", headers=one["auth"]).status_code == 422

    r = c.get("/api/owner/reports/2026-12-16/lunch", headers=one["auth"])
    assert r.status_code == 200
    assert (r.json()["count"], [(f["content"], f["late"]) for f in r.json()["feedbacks"]]) == (2, [("맛있어요", False)] * 2)
    assert c.get("/api/owner/reports/2026-12-16/dinner", headers=one["auth"]).status_code == 404  # 담긴 의견이 다 빠졌다
    assert c.get("/api/owner/reports/2026-12-16/lunch", headers=six["auth"]).status_code == 404  # 남의 식당
    assert c.get("/api/owner/reports/2026-12-16/brunch", headers=one["auth"]).status_code == 422


def test_first_deploy_fills_past_reports_once(ctx):
    """리포트 표를 처음 만들 때 예전 의견으로 지난 리포트를 채우고, 알린 것으로 적는다"""
    c, cafs = ctx
    one = cafs["1호관"]
    now = datetime.now(KST)
    old = feedback(one["id"], "lunch", created_at=now - timedelta(days=2))
    sent_today = feedback(one["id"], "breakfast", created_at=now)
    feedback(one["id"], "dinner", created_at=now)  # 오늘 아직 리포트 알림이 안 간 끼니는 서버가 끼니가 끝나면 만든다
    with connect() as db:
        db.execute("INSERT INTO push_sent (key) VALUES (%s)", (f"report:{one['id']}:{now.date()}:breakfast",))
    init_schema()
    feedback(one["id"], "lunch", created_at=now - timedelta(days=3))
    init_schema()  # 리포트가 이미 있으면 다시 채우지 않는다
    with connect() as db:
        rows = db.execute("SELECT f.id, r.status, r.notified_at FROM feedbacks f JOIN meal_reports r ON r.id = f.report_id").fetchall()
    assert {r["id"] for r in rows} == {old, sent_today}
    assert all(r["status"] == "ready" and r["notified_at"] for r in rows)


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
