import os
from datetime import date

os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL", "postgresql:///azik_test")

import pytest
from fastapi.testclient import TestClient

from app import main
from app.db import connect, init_schema
from app.main import app
from app.seed import seed

MON, TUE, SAT = "2026-12-07", "2026-12-08", "2026-12-12"


@pytest.fixture(scope="module")
def client():
    with connect() as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    init_schema()
    with connect() as conn:
        seed(conn)
        ids = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM cafeterias")}
        six, one = ids["6호관"], ids["1호관"]
        # 6호관 화요일 점심 메뉴 2개, 떡갈비는 화요일에 품절
        tteok = conn.execute(
            "INSERT INTO menu_items (cafeteria_id, date, meal_type, name, sort_order) VALUES (%s, %s, 'lunch', '떡갈비', 1) RETURNING id",
            (six, TUE),
        ).fetchone()["id"]
        conn.execute("INSERT INTO menu_items (cafeteria_id, date, meal_type, name, sort_order) VALUES (%s, %s, 'lunch', '소고기무국', 2)", (six, TUE))
        conn.execute("INSERT INTO sold_outs (menu_item_id, date, substitute) VALUES (%s, %s, '돈가스')", (tteok, TUE))
        conn.execute("INSERT INTO food_photos (cafeteria_id, date, meal_type, image_url) VALUES (%s, %s, 'lunch', 'https://x/6.jpg')", (six, TUE))
        # 1호관 화요일 점심 정식 1개
        conn.execute("INSERT INTO menu_items (cafeteria_id, date, meal_type, name) VALUES (%s, %s, 'lunch', '제육정식')", (one, TUE))
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def school_day(monkeypatch):
    """오늘을 학기 중 평일로 고정한다. 공휴일·방학에 테스트를 돌려도(배포도 이 테스트를 거친다) 운영 시간이 그대로 나오게"""
    monkeypatch.setattr(main, "today", lambda: date.fromisoformat(TUE))


def meals_of(body, name, day=0):
    caf = next(c for c in body["days"][day]["cafeterias"] if c["name"] == name)
    return {m["meal_type"]: m for m in caf["meals"]}


def test_cafeterias(client):
    body = client.get("/api/cafeterias").json()
    assert [c["name"] for c in body] == ["교수회관", "6호관", "1호관", "백두관"]
    assert body[0] == {"id": body[0]["id"], "name": "교수회관", "menu_fixed": True, "meal_types": ["lunch"],
                       "close_time": "15:00", "open_weekdays": [1, 2, 3, 4, 5], "location": "교수회관", "directions": None,
                       "info": body[0]["info"],
                       "meal_hours": [{"meal_type": "lunch", "weekdays": [1, 2, 3, 4, 5], "open": "10:30", "close": "15:00",
                                       "price_label": "8,000원 (잇츠미 조합원 7,000원)", "note": None}]}
    # 6호관 점심은 주말에 일찍 끝나서 두 줄, 끼니 순서대로
    six = body[1]["meal_hours"]
    assert [h["meal_type"] for h in six] == ["simple", "breakfast", "lunch", "lunch", "dinner"]
    assert [(h["weekdays"], h["close"]) for h in six if h["meal_type"] == "lunch"] == [([1, 2, 3, 4, 5], "13:30"), ([6, 7], "13:00")]


def test_baekdu_hall_lunch_is_two_meals(client):
    """백두관: 점심이 정식(lunch)·일품(lunch2) 둘, 조식 없음. 금요일은 정식만 (일품·석식은 월~목)"""
    bd = next(c for c in client.get("/api/cafeterias").json() if c["name"] == "백두관")
    assert bd["meal_types"] == ["lunch", "lunch2", "dinner"] and bd["open_weekdays"] == [1, 2, 3, 4, 5]
    hours = {h["meal_type"]: h for h in bd["meal_hours"]}
    assert (hours["lunch"]["weekdays"], hours["lunch"]["open"], hours["lunch"]["close"], hours["lunch"]["note"]) == (
        [1, 2, 3, 4, 5], "11:00", "14:30", "식권 14:00 마감")
    assert hours["lunch2"]["weekdays"] == [1, 2, 3, 4] and hours["dinner"]["weekdays"] == [1, 2, 3, 4]
    assert hours["lunch2"]["price_label"].startswith("7,000원")
    with connect() as conn:
        bid = conn.execute("SELECT id FROM cafeterias WHERE name = '백두관'").fetchone()["id"]
        conn.execute("INSERT INTO menu_items (cafeteria_id, date, meal_type, name) VALUES (%s, %s, 'lunch2', '돈가스')", (bid, TUE))
    assert meals_of(client.get("/api/menus", params={"date": TUE}).json(), "백두관")["lunch2"]["items"][0]["name"] == "돈가스"


def test_startup_syncs_details(client):
    """서버가 켜지면 seed.py 의 찾아오는 길·이용 안내로 맞춘다 (손으로 seed 를 돌리지 않아도 배포만 하면 반영)"""
    with connect() as conn:
        conn.execute("UPDATE cafeterias SET directions = NULL, info = '{예전 문장이에요}'")
    with TestClient(app):  # 서버를 다시 켠다
        pass
    body = client.get("/api/cafeterias").json()
    assert body[2]["directions"] == "지하 1층, GS25 편의점 안쪽"
    assert body[0]["info"][0] == "외부인 이용 가능"


def test_seed_adds_missing_cafeteria_only(client):
    """나중에 더한 식당(백두관)만 새로 만들고 PIN을 낸다. 이미 있는 식당의 링크·PIN은 그대로"""
    with connect() as conn:
        before = {r["name"]: (r["slug"], r["pin_hash"]) for r in conn.execute("SELECT name, slug, pin_hash FROM cafeterias")}
        bid = conn.execute("SELECT id FROM cafeterias WHERE name = '백두관'").fetchone()["id"]
        for t in ("menu_items", "meal_hours"):
            conn.execute(f"DELETE FROM {t} WHERE cafeteria_id = %s", (bid,))
        conn.execute("DELETE FROM cafeterias WHERE id = %s", (bid,))
        created = seed(conn)
        after = {r["name"]: (r["slug"], r["pin_hash"]) for r in conn.execute("SELECT name, slug, pin_hash FROM cafeterias")}
    assert [name for name, _, _ in created] == ["백두관"] and len(created[0][2]) == 6
    assert {k: v for k, v in after.items() if k != "백두관"} == {k: v for k, v in before.items() if k != "백두관"}


def test_seed_again_fills_details_without_duplicates(client):
    with connect() as conn:
        conn.execute("UPDATE cafeterias SET location = NULL, meal_types = '{lunch}'")
        assert seed(conn) == []  # 식당은 다시 만들지 않는다
    body = client.get("/api/cafeterias").json()
    assert body[1]["location"] == "학생생활관 6호관"
    assert body[2]["directions"] == "지하 1층, GS25 편의점 안쪽"
    assert "외부인 이용 가능" in body[0]["info"] and body[3]["info"][-1].startswith("방학 중")
    assert len(body[1]["meal_hours"]) == 5
    # 나중에 더한 끼니(1호관 간편식)도 이미 있는 식당에 들어간다
    assert body[2]["meal_types"] == ["simple", "breakfast", "lunch", "dinner"]


def test_fixed_menu_only_on_open_weekdays(client):
    weekday = meals_of(client.get("/api/menus", params={"date": MON}).json(), "교수회관")
    assert len(weekday["lunch"]["items"]) == 6
    assert meals_of(client.get("/api/menus", params={"date": SAT}).json(), "교수회관") == {}


def test_dated_menu_with_sold_out_and_photo(client):
    lunch = meals_of(client.get("/api/menus", params={"date": TUE}).json(), "6호관")["lunch"]
    assert lunch["photo_url"] == "https://x/6.jpg"
    assert lunch["photo_uploaded_at"].endswith("+09:00")
    assert [p["url"] for p in lunch["photos"]] == ["https://x/6.jpg"]
    assert meals_of(client.get("/api/menus", params={"date": TUE}).json(), "1호관")["lunch"]["photo_uploaded_at"] is None
    tteok, soup = lunch["items"]
    assert (tteok["name"], tteok["sold_out"]["substitute"]) == ("떡갈비", "돈가스")
    assert tteok["sold_out"]["at"].endswith("+09:00")
    assert soup == {"id": soup["id"], "name": "소고기무국", "corner": None, "fixed": False, "sold_out": None, "basic": soup["basic"]}


def test_fixed_menu_corners(client):
    items = meals_of(client.get("/api/menus", params={"date": MON}).json(), "교수회관")["lunch"]["items"]
    assert [i["corner"] for i in items] == ["돌담 밥상"] * 4 + ["돌담 국수"] * 2


def test_one_shows_only_daily_menu(client):
    """1호관은 상시 메뉴 없이 식당이 올린 정식만 나온다."""
    lunch = meals_of(client.get("/api/menus", params={"date": TUE}).json(), "1호관")["lunch"]
    assert [(i["name"], i["fixed"]) for i in lunch["items"]] == [("제육정식", False)]
    assert meals_of(client.get("/api/menus", params={"date": MON}).json(), "1호관") == {}


def test_old_one_fixed_menus_are_removed_on_start(client):
    """예전에 넣은 1호관 상시 메뉴는 서버가 켜질 때 지워지고, 교수회관 고정 메뉴는 그대로다."""
    with connect() as conn:
        one = conn.execute("SELECT id FROM cafeterias WHERE name = '1호관'").fetchone()["id"]
        item = conn.execute(
            "INSERT INTO menu_items (cafeteria_id, date, meal_type, name) VALUES (%s, NULL, 'lunch', '소불고기덮밥') RETURNING id", (one,)
        ).fetchone()["id"]
        conn.execute("INSERT INTO sold_outs (menu_item_id, date) VALUES (%s, %s)", (item, TUE))
    init_schema()
    with connect() as conn:
        assert not conn.execute("SELECT 1 FROM menu_items WHERE cafeteria_id = %s AND date IS NULL", (one,)).fetchone()
        assert not conn.execute("SELECT 1 FROM sold_outs WHERE menu_item_id = %s", (item,)).fetchone()
    assert len(meals_of(client.get("/api/menus", params={"date": MON}).json(), "교수회관")["lunch"]["items"]) == 6


def test_range_and_filters(client):
    body = client.get("/api/menus", params={"from": MON, "to": TUE, "cafeteria_id": 1, "meal_type": "lunch"}).json()
    assert [d["date"] for d in body["days"]] == [MON, TUE]
    assert [c["name"] for c in body["days"][0]["cafeterias"]] == ["교수회관"]


def test_bad_ranges(client):
    assert client.get("/api/menus", params={"from": MON}).status_code == 400
    assert client.get("/api/menus", params={"from": "2026-12-01", "to": "2026-12-15"}).status_code == 400
    assert client.get("/api/menus", params={"from": TUE, "to": MON}).status_code == 400
    assert client.get("/api/menus", params={"meal_type": "brunch"}).status_code == 422


def test_unstorable_values_are_not_server_errors(client):
    client = TestClient(app, raise_server_exceptions=False)
    assert client.get("/api/menus", params={"date": "9999-12-31"}).status_code == 200
    assert client.get("/api/menus", params={"cafeteria_id": 99999999999}).status_code == 400
    assert client.post("/api/feedbacks", json={"kind": "service", "content": "a\0b", "source": "web"}).status_code == 400
    assert client.post("/api/owner/login", json={"slug": "x", "pin": "1" * 100}).status_code == 422


def test_cors_allows_frontend(client):
    r = client.options(
        "/api/chat",
        headers={"Origin": "https://azik.example", "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "x-client-id"},
    )
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "*"
    assert "x-client-id" in r.headers["access-control-allow-headers"].lower()


# ---------- 쉬는 날 (seed.py HOLIDAYS · VACATION) ----------

XMAS, VACATION_TUE, TERM_TUE = "2026-12-25", "2026-12-29", "2026-12-15"


def hours_today(client, monkeypatch, day):
    """오늘이 day일 때 GET /api/cafeterias 의 {식당: {끼니: 요일들}}"""
    monkeypatch.setattr(main, "today", lambda: date.fromisoformat(day))
    return {c["name"]: {h["meal_type"]: h["weekdays"] for h in c["meal_hours"]} for c in client.get("/api/cafeterias").json()}


def test_fixed_menu_is_hidden_on_holidays(client):
    """성탄절은 금요일이지만 교수회관이 쉰다. 고정 메뉴 대신 휴무 안내만 나온다"""
    lunch = meals_of(client.get("/api/menus", params={"date": XMAS}).json(), "교수회관")["lunch"]
    assert (lunch["items"], lunch["note"]) == ([], "공휴일 휴무")


def test_vacation_meals_say_they_are_off(client):
    """백두관은 방학에 일품·석식만 쉰다. 학기 중에는 안내가 없다"""
    off = meals_of(client.get("/api/menus", params={"date": VACATION_TUE}).json(), "백두관")
    assert {m: v["note"] for m, v in off.items()} == {"lunch2": "방학 중 미운영", "dinner": "방학 중 미운영"}
    assert meals_of(client.get("/api/menus", params={"date": TERM_TUE}).json(), "백두관") == {}


def test_registered_menu_wins_over_closed_note(client, monkeypatch):
    """쉬는 날로 적혀 있어도 식당이 메뉴를 올렸으면 여는 것이다"""
    with connect() as conn:
        bid = conn.execute("SELECT id FROM cafeterias WHERE name = '백두관'").fetchone()["id"]
        conn.execute("INSERT INTO menu_items (cafeteria_id, date, meal_type, name) VALUES (%s, '2026-12-30', 'dinner', '카레')", (bid,))
    dinner = meals_of(client.get("/api/menus", params={"date": "2026-12-30"}).json(), "백두관")["dinner"]
    assert ([i["name"] for i in dinner["items"]], dinner["note"]) == (["카레"], None)
    assert hours_today(client, monkeypatch, "2026-12-30")["백두관"] == {"lunch": [1, 2, 3, 4, 5], "lunch2": [1, 2, 4], "dinner": [1, 2, 3, 4]}


def test_meal_hours_skip_today_when_closed(client, monkeypatch):
    """화면은 meal_hours의 요일로 '운영 중'을 정하므로, 오늘 쉬는 끼니는 오늘 요일을 뺀다"""
    xmas = hours_today(client, monkeypatch, XMAS)
    assert xmas["교수회관"] == {"lunch": [1, 2, 3, 4]}
    assert all(5 not in days for days in xmas["1호관"].values())
    assert 5 in xmas["6호관"]["dinner"]  # 공휴일에 쉰다고 확인되지 않은 식당은 그대로
    assert hours_today(client, monkeypatch, VACATION_TUE)["백두관"] == {"lunch": [1, 2, 3, 4, 5], "lunch2": [1, 3, 4], "dinner": [1, 3, 4]}
    assert hours_today(client, monkeypatch, TERM_TUE)["백두관"]["dinner"] == [1, 2, 3, 4]
