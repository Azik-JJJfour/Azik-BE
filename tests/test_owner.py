import os

os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL", "postgresql:///azik_test")

import pytest
from fastapi.testclient import TestClient

from app.db import connect, init_schema, today
from app.main import app
from app.seed import seed


@pytest.fixture(scope="module")
def ctx():
    with connect() as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    init_schema()
    with connect() as conn:
        cafs = {name: {"slug": slug, "pin": pin} for name, slug, pin in seed(conn)}
        for r in conn.execute("SELECT id, name FROM cafeterias"):
            cafs[r["name"]]["id"] = r["id"]
        # 6호관 오늘 점심 메뉴 하나, 어제 메뉴 하나
        six = cafs["6호관"]["id"]
        cafs["6호관"]["today_item"] = conn.execute(
            "INSERT INTO menu_items (cafeteria_id, date, meal_type, name) VALUES (%s, %s, 'lunch', '떡갈비') RETURNING id",
            (six, today()),
        ).fetchone()["id"]
        cafs["6호관"]["old_item"] = conn.execute(
            "INSERT INTO menu_items (cafeteria_id, date, meal_type, name) VALUES (%s, '2026-01-01', 'lunch', '옛날메뉴') RETURNING id",
            (six,),
        ).fetchone()["id"]
    with TestClient(app) as c:
        for caf in cafs.values():
            r = c.post("/api/owner/login", json={"slug": caf["slug"], "pin": caf["pin"]})
            caf["auth"] = {"Authorization": f"Bearer {r.json()['token']}"}
        yield c, cafs


def menus_of(c, cid, day):
    body = c.get("/api/menus", params={"date": day, "cafeteria_id": cid}).json()
    return {m["meal_type"]: m["items"] for m in body["days"][0]["cafeterias"][0]["meals"]}


# ---------- 로그인 ----------

def test_login_returns_token_and_cafeteria(ctx):
    c, cafs = ctx
    six = cafs["6호관"]
    r = c.post("/api/owner/login", json={"slug": six["slug"], "pin": six["pin"]})
    assert r.status_code == 200
    assert r.json()["cafeteria"] == {"id": six["id"], "name": "6호관", "menu_fixed": False,
                                     "meal_types": ["simple", "breakfast", "lunch", "dinner"], "close_time": "19:00"}


def test_login_unknown_slug(ctx):
    c, _ = ctx
    assert c.post("/api/owner/login", json={"slug": "nope", "pin": "000000"}).status_code == 404


def test_login_locks_after_five_failures(ctx):
    c, cafs = ctx
    one = cafs["1호관"]
    wrong = "999999" if one["pin"] != "999999" else "000000"
    for _ in range(5):
        assert c.post("/api/owner/login", json={"slug": one["slug"], "pin": wrong}).status_code == 401
    # 잠긴 동안은 맞는 PIN도 막힌다
    assert c.post("/api/owner/login", json={"slug": one["slug"], "pin": one["pin"]}).status_code == 429
    # 5분이 지나면 다시 된다
    with connect() as conn:
        conn.execute("UPDATE cafeterias SET pin_locked_until = now() - interval '1 second' WHERE id = %s", (one["id"],))
    assert c.post("/api/owner/login", json={"slug": one["slug"], "pin": one["pin"]}).status_code == 200


def test_owner_api_needs_valid_token(ctx):
    c, cafs = ctx
    item = cafs["6호관"]["today_item"]
    assert c.put(f"/api/owner/sold-outs/{item}", json={}).status_code == 401
    bad = {"Authorization": "Bearer 2.9999999999.forged"}
    assert c.put(f"/api/owner/sold-outs/{item}", json={}, headers=bad).status_code == 401


# ---------- 품절 ----------

def test_sold_out_on_and_off(ctx):
    c, cafs = ctx
    six = cafs["6호관"]
    item = six["today_item"]
    r = c.put(f"/api/owner/sold-outs/{item}", json={"substitute": "콩나물국"}, headers=six["auth"])
    assert r.status_code == 200
    first_at = r.json()["at"]
    assert r.json()["substitute"] == "콩나물국"
    # 이미 품절이면 대체 메뉴만 바뀌고 시각은 그대로
    r = c.put(f"/api/owner/sold-outs/{item}", json={"substitute": "돈가스"}, headers=six["auth"])
    assert (r.json()["at"], r.json()["substitute"]) == (first_at, "돈가스")
    assert menus_of(c, six["id"], today())["lunch"][0]["sold_out"]["substitute"] == "돈가스"

    assert c.delete(f"/api/owner/sold-outs/{item}", headers=six["auth"]).status_code == 204
    assert menus_of(c, six["id"], today())["lunch"][0]["sold_out"] is None


def test_sold_out_fixed_menu(ctx):
    c, cafs = ctx
    prof = cafs["교수회관"]
    with connect() as conn:
        item = conn.execute("SELECT id FROM menu_items WHERE cafeteria_id = %s LIMIT 1", (prof["id"],)).fetchone()["id"]
    r = c.put(f"/api/owner/sold-outs/{item}", json={}, headers=prof["auth"])
    assert r.status_code == 200 and r.json()["substitute"] is None


def test_sold_out_rejects_others_and_old_items(ctx):
    c, cafs = ctx
    six, prof = cafs["6호관"], cafs["교수회관"]
    assert c.put(f"/api/owner/sold-outs/{six['today_item']}", json={}, headers=prof["auth"]).status_code == 404
    assert c.delete(f"/api/owner/sold-outs/{six['today_item']}", headers=prof["auth"]).status_code == 404
    assert c.put(f"/api/owner/sold-outs/{six['old_item']}", json={}, headers=six["auth"]).status_code == 400


# ---------- 메뉴 저장 ----------

def test_save_menus_replaces_only_given_dates(ctx):
    c, cafs = ctx
    six = cafs["6호관"]
    items = [
        {"date": "2026-03-02", "meal_type": "lunch", "name": "제육볶음"},
        {"date": "2026-03-02", "meal_type": "lunch", "name": "된장국"},
        {"date": "2026-03-03", "meal_type": "dinner", "name": "카레"},
    ]
    r = c.put("/api/owner/menus", json={"items": items}, headers=six["auth"])
    assert r.status_code == 200
    assert r.json() == {"dates": ["2026-03-02", "2026-03-03"]}
    assert [i["name"] for i in menus_of(c, six["id"], "2026-03-02")["lunch"]] == ["제육볶음", "된장국"]

    # 3/2만 다시 저장 → 3/2는 바뀌고 3/3은 그대로
    c.put("/api/owner/menus", json={"items": [{"date": "2026-03-02", "meal_type": "lunch", "name": "김치찌개"}]}, headers=six["auth"])
    assert [i["name"] for i in menus_of(c, six["id"], "2026-03-02")["lunch"]] == ["김치찌개"]
    assert [i["name"] for i in menus_of(c, six["id"], "2026-03-03")["dinner"]] == ["카레"]


def test_save_menus_rules(ctx):
    c, cafs = ctx
    item = {"date": "2026-03-02", "meal_type": "lunch", "name": "x"}
    assert c.put("/api/owner/menus", json={"items": [item]}, headers=cafs["교수회관"]["auth"]).status_code == 403
    # 1호관은 간편식(simple)을 안 한다
    simple = {**item, "meal_type": "simple"}
    assert c.put("/api/owner/menus", json={"items": [simple]}, headers=cafs["1호관"]["auth"]).status_code == 400


# ---------- 의견 접수 ----------

def test_feedback_saved_as_pending(ctx):
    c, cafs = ctx
    body = {"kind": "cafeteria", "cafeteria_id": cafs["6호관"]["id"], "meal_type": "lunch", "content": "맛있어요", "source": "web"}
    r = c.post("/api/feedbacks", json=body)
    assert r.status_code == 201
    assert r.json() == {"id": r.json()["id"], "status": "pending"}
    assert c.post("/api/feedbacks", json={"kind": "service", "content": "다크모드 주세요", "source": "mcp"}).status_code == 201


def test_feedback_validation(ctx):
    c, _ = ctx
    base = {"kind": "cafeteria", "content": "x", "source": "web"}
    assert c.post("/api/feedbacks", json=base).status_code == 422  # 식당 의견인데 식당이 없음
    assert c.post("/api/feedbacks", json={**base, "cafeteria_id": 9999}).status_code == 404
    assert c.post("/api/feedbacks", json={**base, "cafeteria_id": 1, "content": ""}).status_code == 422
    assert c.post("/api/feedbacks", json={**base, "cafeteria_id": 1, "content": "가" * 1001}).status_code == 422
