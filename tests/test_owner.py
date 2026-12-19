import io
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs

os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL", "postgresql:///azik_test")

import pytest
from fastapi.testclient import TestClient

from app import ai as ai_module, main, sheets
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


@pytest.fixture
def one_without_simple():
    """1호관에 간편식이 없던 때처럼 만들어 '이 식당에 없는 끼니' 규칙을 본다."""
    with connect() as conn:
        conn.execute("UPDATE cafeterias SET meal_types = '{breakfast,lunch,dinner}' WHERE name = '1호관'")
    yield
    with connect() as conn:
        seed(conn)


def menus_of(c, cid, day):
    body = c.get("/api/menus", params={"date": day, "cafeteria_id": cid}).json()
    return {m["meal_type"]: m["items"] for m in body["days"][0]["cafeterias"][0]["meals"]}


# ---------- 로그인 ----------

def test_login_returns_token_and_cafeteria(ctx):
    c, cafs = ctx
    six = cafs["6호관"]
    r = c.post("/api/owner/login", json={"slug": six["slug"], "pin": six["pin"]})
    assert r.status_code == 200
    caf = r.json()["cafeteria"]
    assert {k: caf[k] for k in ("id", "name", "menu_fixed", "meal_types", "close_time", "location")} == {
        "id": six["id"], "name": "6호관", "menu_fixed": False,
        "meal_types": ["simple", "breakfast", "lunch", "dinner"], "close_time": "19:00", "location": "학생생활관 6호관"}
    assert caf["meal_hours"] == c.get("/api/cafeterias").json()[1]["meal_hours"]


def test_cafeteria_name_by_slug(ctx):
    c, cafs = ctx
    assert c.get(f"/api/owner/cafeterias/{cafs['6호관']['slug']}").json() == {"name": "6호관"}
    assert c.get("/api/owner/cafeterias/nope").status_code == 404


def test_login_unknown_slug(ctx):
    c, _ = ctx
    assert c.post("/api/owner/login", json={"slug": "nope", "pin": "000000"}).status_code == 404


def test_login_locks_after_five_failures(ctx):
    c, cafs = ctx
    one = cafs["1호관"]
    wrong = "999999" if one["pin"] != "999999" else "000000"
    codes = [c.post("/api/owner/login", json={"slug": one["slug"], "pin": wrong}).status_code for _ in range(5)]
    assert codes == [401, 401, 401, 401, 429]  # 다섯 번째에 바로 잠긴 것을 알린다
    # 잠긴 동안은 맞는 PIN도 막힌다
    assert c.post("/api/owner/login", json={"slug": one["slug"], "pin": one["pin"]}).status_code == 429
    # 5분이 지나면 다시 된다
    with connect() as conn:
        conn.execute("UPDATE cafeterias SET pin_locked_until = now() - interval '1 second' WHERE id = %s", (one["id"],))
    assert c.post("/api/owner/login", json={"slug": one["slug"], "pin": one["pin"]}).status_code == 200


@pytest.mark.parametrize("api", ["login", "pin"])
def test_wrong_pin_tells_remaining_and_unlock_time(ctx, api):
    """로그인과 PIN 바꾸기 모두 남은 횟수와 풀리는 시각을 알려주고, 그 값이 DB에도 남는다."""
    c, cafs = ctx
    caf = cafs["백두관"]
    wrong = "999999" if caf["pin"] != "999999" else "000000"

    def attempt(pin):
        if api == "login":
            return c.post("/api/owner/login", json={"slug": caf["slug"], "pin": pin})
        return c.put("/api/owner/pin", headers=caf["auth"], json={"current_pin": pin, "new_pin": caf["pin"]})

    def saved():  # 서버와 다른 연결로 읽어서, 정말 저장된 값만 본다
        with connect() as conn:
            r = conn.execute("SELECT pin_fail_count, pin_locked_until FROM cafeterias WHERE id = %s", (caf["id"],)).fetchone()
        return r["pin_fail_count"], r["pin_locked_until"]

    assert saved() == (0, None)
    try:
        for fails, remaining in ((1, 4), (2, 3), (3, 2), (4, 1)):
            r = attempt(wrong)
            assert r.status_code == 401
            assert r.json() == {"detail": "PIN이 올바르지 않습니다.", "remaining": remaining}
            assert saved() == (fails, None)

        fifth = attempt(wrong)
        assert fifth.status_code == 429 and set(fifth.json()) == {"detail", "locked_until"}
        assert fifth.json()["locked_until"].endswith("+09:00")
        until = datetime.fromisoformat(fifth.json()["locked_until"])
        assert saved() == (0, until)
        assert 295 <= int(fifth.headers["retry-after"]) <= 300

        # 잠긴 지 4분이 지난 것처럼 옮기면, 처음 5분이 아니라 실제로 남은 1분을 알려준다
        with connect() as conn:
            conn.execute("UPDATE cafeterias SET pin_locked_until = pin_locked_until - interval '4 minutes' WHERE id = %s", (caf["id"],))
        again = attempt(caf["pin"])  # 잠긴 동안은 맞는 PIN도 막힌다
        assert again.status_code == 429
        assert datetime.fromisoformat(again.json()["locked_until"]) == until - timedelta(minutes=4)
        assert 50 <= int(again.headers["retry-after"]) <= 60
    finally:
        with connect() as conn:
            conn.execute("UPDATE cafeterias SET pin_fail_count = 0, pin_locked_until = NULL WHERE id = %s", (caf["id"],))


def test_master_pin_opens_every_cafeteria(ctx, monkeypatch):
    c, cafs = ctx
    login = lambda caf, pin: c.post("/api/owner/login", json={"slug": caf["slug"], "pin": pin}).status_code
    master = next(p for p in ("482910", "573021") if all(caf["pin"] != p for caf in cafs.values()))
    assert all(login(caf, master) == 401 for caf in cafs.values())  # 환경변수가 없으면 꺼져 있다
    for caf in cafs.values():  # 위에서 틀린 횟수를 되돌린다
        login(caf, caf["pin"])

    monkeypatch.setenv("MASTER_PIN", master)
    assert all(login(caf, master) == 200 for caf in cafs.values())
    assert all(login(caf, caf["pin"]) == 200 for caf in cafs.values())  # 식당 PIN도 그대로 된다
    monkeypatch.setenv("MASTER_PIN", "12345")  # 6자리 숫자가 아니면 꺼진다
    assert login(cafs["6호관"], "12345") == 401
    login(cafs["6호관"], cafs["6호관"]["pin"])


def test_change_pin(ctx):
    c, cafs = ctx
    prof = cafs["교수회관"]
    wrong = "999999" if prof["pin"] != "999999" else "000000"
    put = lambda cur, new, **kw: c.put("/api/owner/pin", json={"current_pin": cur, "new_pin": new}, **kw)
    assert put(prof["pin"], "123456").status_code == 401  # 로그인 필요
    assert put(prof["pin"], "12345", headers=prof["auth"]).status_code == 422  # 6자리 숫자만
    assert put(prof["pin"], "12345a", headers=prof["auth"]).status_code == 422
    codes = [put(wrong, "123456", headers=prof["auth"]).status_code for _ in range(5)]
    assert codes == [401, 401, 401, 401, 429]
    assert put(prof["pin"], "123456", headers=prof["auth"]).status_code == 429  # 로그인과 같이 잠긴다
    with connect() as conn:
        conn.execute("UPDATE cafeterias SET pin_locked_until = NULL WHERE id = %s", (prof["id"],))

    assert put(prof["pin"], "123456", headers=prof["auth"]).status_code == 204
    assert c.post("/api/owner/login", json={"slug": prof["slug"], "pin": prof["pin"]}).status_code == 401
    assert c.post("/api/owner/login", json={"slug": prof["slug"], "pin": "123456"}).status_code == 200
    assert put("123456", prof["pin"], headers=prof["auth"]).status_code == 204  # 다른 테스트를 위해 되돌린다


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


# ---------- 긴급공지 (품절과 상관없는 소식) ----------

def meals_today(c, cid):
    body = c.get("/api/menus", params={"cafeteria_id": cid}).json()
    return {m["meal_type"]: m for m in body["days"][0]["cafeterias"][0]["meals"]}


def test_notice_post_show_and_take_down(ctx, ai):
    c, cafs = ctx
    six, prof = cafs["6호관"], cafs["교수회관"]
    post = lambda meal, content: c.post("/api/owner/notices", json={"meal_type": meal, "content": content}, headers=six["auth"])
    assert meals_today(c, six["id"])["lunch"]["notices"] == []
    assert "dinner" not in meals_today(c, six["id"])  # 오늘 저녁은 메뉴도 사진도 없다

    r = post("lunch", "  배식이 10분 늦어져요 ")
    assert r.status_code == 201
    first = r.json()
    assert first == {"id": first["id"], "meal_type": "lunch", "at": first["at"], "content": "배식이 10분 늦어져요"}  # 앞뒤 빈칸은 뗀다
    assert first["at"].endswith("+09:00")
    second = post("lunch", "오늘 점심은 13시에 마감해요").json()
    late = post("dinner", "오늘 저녁은 쉬어요").json()

    shown = lambda n: {k: n[k] for k in ("id", "at", "content")}
    meals = meals_today(c, six["id"])
    assert meals["lunch"]["notices"] == [shown(first), shown(second)]  # 끼니별로, 올린 순서대로
    # 메뉴가 없는 끼니도 공지가 있으면 학생 화면에 나온다
    assert (meals["dinner"]["items"], meals["dinner"]["notices"]) == ([], [shown(late)])
    assert all(m["notices"] == [] for m in meals_today(c, prof["id"]).values())  # 다른 식당에는 안 보인다

    ai.answer = ai_module._ChatAnswer(off_topic=False, evidence=[], reply="네")
    assert c.post("/api/chat", json={"message": "공지 있어?"},
                  headers={"X-Client-Id": "00000000-0000-4000-8000-00000000000a"}).status_code == 200
    assert "오늘 저녁은 쉬어요" in ai.calls[-1][1]  # 챗봇도 공지를 안다

    # 남의 식당 공지는 내려지지 않는다
    assert c.delete(f"/api/owner/notices/{first['id']}", headers=prof["auth"]).status_code == 204
    assert len(meals_today(c, six["id"])["lunch"]["notices"]) == 2
    for n in (first, second, late):
        assert c.delete(f"/api/owner/notices/{n['id']}", headers=six["auth"]).status_code == 204
    assert c.delete(f"/api/owner/notices/{first['id']}", headers=six["auth"]).status_code == 204  # 이미 내린 공지를 또 내려도 된다
    meals = meals_today(c, six["id"])
    assert meals["lunch"]["notices"] == [] and "dinner" not in meals


def test_notice_shows_only_on_its_day(ctx):
    c, cafs = ctx
    six = cafs["6호관"]
    yesterday = today() - timedelta(days=1)
    with connect() as conn:
        conn.execute("INSERT INTO notices (cafeteria_id, date, meal_type, content) VALUES (%s, %s, 'lunch', '어제 공지')", (six["id"], yesterday))
    assert meals_today(c, six["id"])["lunch"]["notices"] == []
    body = c.get("/api/menus", params={"from": yesterday, "to": today(), "cafeteria_id": six["id"]}).json()
    assert [[n["content"] for m in d["cafeterias"][0]["meals"] for n in m["notices"]] for d in body["days"]] == [["어제 공지"], []]


def test_notice_rules(ctx):
    c, cafs = ctx
    six, prof = cafs["6호관"], cafs["교수회관"]
    post = lambda meal, content, caf=six: c.post("/api/owner/notices", json={"meal_type": meal, "content": content}, headers=caf["auth"])
    assert c.post("/api/owner/notices", json={"meal_type": "lunch", "content": "x"}).status_code == 401  # 로그인 필요
    assert post("lunch", "   ").status_code == 422  # 빈 공지
    assert post("lunch", "가" * 101).status_code == 422  # 100자까지
    assert post("dinner", "x", prof).status_code == 400  # 교수회관에는 저녁이 없다
    r = post("lunch", "가" * 100, prof)  # 고정 메뉴 식당도 올릴 수 있다
    assert r.status_code == 201
    assert c.delete(f"/api/owner/notices/{r.json()['id']}", headers=prof["auth"]).status_code == 204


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


def test_save_menus_keeps_unchanged_items(ctx):
    """오늘 메뉴를 고쳐 다시 저장해도 그대로인 메뉴는 id와 품절 표시가 남는다 (점심 중에 오타를 고쳐도 품절이 풀리지 않게)."""
    c, cafs = ctx
    six = cafs["6호관"]
    item = six["today_item"]  # 오늘 점심 떡갈비

    def lunch(*names):
        return c.put("/api/owner/menus", json={"items": [{"date": str(today()), "meal_type": "lunch", "name": n} for n in names]},
                     headers=six["auth"])

    assert c.put(f"/api/owner/sold-outs/{item}", json={"substitute": "돈가스"}, headers=six["auth"]).status_code == 200
    assert lunch("된장굮", "떡갈비").status_code == 200
    assert lunch("된장국", "떡갈비").status_code == 200  # 오타 고치기
    got = menus_of(c, six["id"], today())["lunch"]
    assert [(i["name"], i["sold_out"] and i["sold_out"]["substitute"]) for i in got] == [("된장국", None), ("떡갈비", "돈가스")]
    assert got[1]["id"] == item
    # 요청에서 빠진 메뉴는 지워진다
    assert lunch("떡갈비").status_code == 200
    assert [i["id"] for i in menus_of(c, six["id"], today())["lunch"]] == [item]
    c.delete(f"/api/owner/sold-outs/{item}", headers=six["auth"])


def test_save_menus_twice_at_once_does_not_double(ctx):
    """두 기기에서 같은 날 메뉴를 동시에 저장해도 메뉴가 두 벌로 겹치지 않는다."""
    c, cafs = ctx
    six = cafs["6호관"]
    for day in (f"2026-04-{n:02}" for n in range(1, 6)):  # 우연히 어긋나 통과하지 않게 여러 번
        body = {"items": [{"date": day, "meal_type": "lunch", "name": n} for n in ("카레", "김치")]}
        with ThreadPoolExecutor(2) as pool:
            sent = [pool.submit(c.put, "/api/owner/menus", json=body, headers=six["auth"]) for _ in range(2)]
        assert [s.result().status_code for s in sent] == [200, 200]
        assert [i["name"] for i in menus_of(c, six["id"], day)["lunch"]] == ["카레", "김치"]


def test_save_menus_rules(ctx, one_without_simple):
    c, cafs = ctx
    item = {"date": "2026-03-02", "meal_type": "lunch", "name": "x"}
    assert c.put("/api/owner/menus", json={"items": [item]}, headers=cafs["교수회관"]["auth"]).status_code == 403
    # 이 식당에 없는 끼니
    simple = {**item, "meal_type": "simple"}
    assert c.put("/api/owner/menus", json={"items": [simple]}, headers=cafs["1호관"]["auth"]).status_code == 400


def test_meal_notes(ctx, one_without_simple):
    """안내 문구만 있는 끼니도 학생에게 보이고, 안내를 안 보낸 저장은 안내를 지우지 않는다."""
    c, cafs = ctx
    six, day = cafs["6호관"], "2026-03-08"

    def save(**body):
        return c.put("/api/owner/menus", json={"items": [], "dates": [day], **body}, headers=six["auth"])

    def notes():
        body = c.get("/api/menus", params={"date": day, "cafeteria_id": six["id"]}).json()
        return {m["meal_type"]: (m["note"], len(m["items"])) for m in body["days"][0]["cafeterias"][0]["meals"]}

    note = {"date": day, "meal_type": "breakfast", "note": "미운영"}
    assert save(notes=[note]).status_code == 200
    assert notes() == {"breakfast": ("미운영", 0)}
    save(items=[{"date": day, "meal_type": "lunch", "name": "카레"}])
    assert notes() == {"breakfast": ("미운영", 0), "lunch": (None, 1)}
    save(notes=[])
    assert notes() == {}
    assert c.put("/api/owner/menus", json={"items": [], "notes": [note | {"meal_type": "simple"}]},
                 headers=cafs["1호관"]["auth"]).status_code == 400


# ---------- 의견 접수 ----------

def test_feedback_saved_as_pending(ctx):
    c, cafs = ctx
    body = {"kind": "cafeteria", "cafeteria_id": cafs["6호관"]["id"], "meal_type": "lunch", "content": "맛있어요", "source": "web"}
    r = c.post("/api/feedbacks", json=body)
    assert r.status_code == 201
    assert r.json() == {"id": r.json()["id"], "status": "pending", "edit_key": r.json()["edit_key"]}
    assert c.post("/api/feedbacks", json={"kind": "service", "content": "다크모드 주세요", "source": "mcp"}).status_code == 201


def test_feedback_replaces_only_with_its_key(ctx, sheet):
    """고친 평가: 그때 받은 수정 열쇠가 맞아야 앞 의견을 내린다. 같은 끼니에 다른 학생이 보낸 의견은 그대로 둔다 (#111)"""
    c, cafs = ctx
    body = {"kind": "cafeteria", "cafeteria_id": cafs["6호관"]["id"], "meal_type": "lunch", "content": "맛있어요", "source": "web"}
    mine = c.post("/api/feedbacks", json=body).json()
    other = c.post("/api/feedbacks", json=body).json()
    assert mine["edit_key"] != other["edit_key"]
    wrong = c.post("/api/feedbacks", json=body | {"replaces": {"id": other["id"], "edit_key": mine["edit_key"]}})
    assert wrong.status_code == 201 and status_of(other["id"]) == "pending"  # 남의 번호에 내 열쇠: 내리지 않는다
    fixed = c.post("/api/feedbacks", json=body | {"content": "짰어요", "replaces": {"id": mine["id"], "edit_key": mine["edit_key"]}})
    assert fixed.status_code == 201
    assert status_of(mine["id"]) == "replaced" and status_of(fixed.json()["id"]) == "pending"
    assert [r[7] for r in sheet.tabs["학생의견"] if r[0] == str(mine["id"]) or r[0] == mine["id"]] == ["수정됨"]


def test_feedback_is_saved_before_sheet_is_written(ctx, monkeypatch):
    """시트에 쓰는 시점(답을 보낸 뒤)에는 이미 DB에 저장돼 있어야 한다."""
    c, _ = ctx
    seen = []
    monkeypatch.setattr(sheets, "append", lambda rows: seen.append(status_of(rows[0]["id"])))
    c.post("/api/feedbacks", json={"kind": "service", "content": "x", "source": "web"})
    assert seen == ["pending"]


def test_feedback_daily_total(ctx, ai, monkeypatch):
    c, _ = ctx
    body = {"kind": "service", "content": "x", "source": "web"}
    c.post("/api/feedbacks", json=body)
    monkeypatch.setattr(main, "FEEDBACK_TOTAL_PER_DAY", 1)
    ai.calls.clear()
    assert c.post("/api/feedbacks", json=body).status_code == 429
    assert ai.calls == []  # 제미나이를 부르기 전에 막는다


def test_feedback_validation(ctx):
    c, _ = ctx
    base = {"kind": "cafeteria", "content": "x", "source": "web"}
    assert c.post("/api/feedbacks", json=base).status_code == 422  # 식당 의견인데 식당이 없음
    assert c.post("/api/feedbacks", json={**base, "cafeteria_id": 9999}).status_code == 404
    assert c.post("/api/feedbacks", json={**base, "cafeteria_id": 1, "content": ""}).status_code == 422
    assert c.post("/api/feedbacks", json={**base, "cafeteria_id": 1, "content": "가" * 1001}).status_code == 422


# ---------- 음식 사진 ----------

JPG = b"\xff\xd8\xff\xe0" + b"0" * 100
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100


@pytest.fixture
def fake_s3(monkeypatch):
    uploaded = []

    def put(key, data, content_type):
        uploaded.append((key, content_type))
        return f"https://fake-s3/{key}"

    monkeypatch.setattr("app.owner.put_photo", put)
    return uploaded


def upload(c, caf, data, meal="lunch", name="a.jpg"):
    return c.post("/api/owner/photos", data={"meal_type": meal}, files={"image": (name, data)}, headers=caf["auth"])


def test_photos_several_with_main(ctx, fake_s3):
    c, cafs = ctx
    six = cafs["6호관"]

    def lunch():
        body = c.get("/api/menus", params={"cafeteria_id": six["id"]}).json()
        return next(m for m in body["days"][0]["cafeterias"][0]["meals"] if m["meal_type"] == "lunch")

    r = upload(c, six, JPG)
    assert r.status_code == 201
    assert r.json()["meal_type"] == "lunch"
    assert fake_s3[0][1] == "image/jpeg"
    # 같은 끼니에 더 올리면 쌓이고, 대표를 고르기 전에는 먼저 올린 사진이 대표다
    ids = [r.json()["id"]] + [upload(c, six, PNG, name="b.png").json()["id"] for _ in range(4)]
    assert [p["id"] for p in lunch()["photos"]] == ids
    assert lunch()["photo_url"] == r.json()["photo_url"]
    assert upload(c, six, JPG).status_code == 409  # 끼니마다 5장까지
    assert len(fake_s3) == 5

    # 대표를 고르면 맨 앞에 오고 photo_url도 그 사진이 된다
    assert c.put(f"/api/owner/photos/{ids[2]}/main", headers=six["auth"]).status_code == 204
    assert [p["id"] for p in lunch()["photos"]] == [ids[2], ids[0], ids[1], ids[3], ids[4]]
    assert lunch()["photo_url"] == lunch()["photos"][0]["url"]
    # 남의 식당 사진은 대표로 고르거나 지울 수 없다
    assert c.put(f"/api/owner/photos/{ids[0]}/main", headers=cafs["1호관"]["auth"]).status_code == 404
    assert c.delete(f"/api/owner/photos/{ids[0]}", headers=cafs["1호관"]["auth"]).status_code == 204
    assert len(lunch()["photos"]) == 5

    # 대표를 지우면 남은 사진 중 먼저 올린 것이 대표가 된다
    assert c.delete(f"/api/owner/photos/{ids[2]}", headers=six["auth"]).status_code == 204
    assert [p["id"] for p in lunch()["photos"]] == [ids[0], ids[1], ids[3], ids[4]]
    for i in ids:
        c.delete(f"/api/owner/photos/{i}", headers=six["auth"])
    assert lunch()["photo_url"] is None and lunch()["photos"] == []


def test_photo_rules(ctx, fake_s3, one_without_simple):
    c, cafs = ctx
    assert upload(c, cafs["교수회관"], JPG).status_code == 403
    assert upload(c, cafs["1호관"], JPG, meal="simple").status_code == 400  # 이 식당에 없는 끼니
    assert upload(c, cafs["6호관"], b"GIF89a" + b"0" * 100).status_code == 400  # jpg/png만
    assert upload(c, cafs["6호관"], JPG + b"0" * (10 * 1024 * 1024)).status_code == 413  # 10MB 초과
    assert fake_s3 == []


# ---------- 오늘의 학생 피드백 ----------

def test_owner_feedbacks_shows_accepted_once_a_day(ctx):
    c, cafs = ctx
    six, one = cafs["6호관"]["id"], cafs["1호관"]["id"]
    with connect() as conn:
        def add(cid, content, status, shown_at=None):
            conn.execute("""INSERT INTO feedbacks (kind, cafeteria_id, meal_type, content, source, status, shown_at)
                            VALUES ('cafeteria', %s, 'lunch', %s, 'web', %s, %s)""", (cid, content, status, shown_at))
        add(six, "반영됨", "accepted")
        add(six, "대기중", "pending")
        add(six, "보류됨", "held")
        add(six, "어제 본 것", "accepted", "2026-01-01 12:00+09")
        add(one, "남의 식당", "accepted")

    def contents():
        r = c.get("/api/owner/feedbacks", headers=cafs["6호관"]["auth"])
        assert r.status_code == 200
        return [f["content"] for f in r.json()]

    assert contents() == ["반영됨"]
    assert contents() == ["반영됨"]  # 같은 날 다시 열어도 보인다
    with connect() as conn:  # 다음 날이 된 것처럼 본 시각을 어제로 옮긴다
        conn.execute("UPDATE feedbacks SET shown_at = shown_at - interval '1 day' WHERE content = '반영됨'")
    assert contents() == []
    assert c.get("/api/owner/feedbacks").status_code == 401


@pytest.fixture
def add_feedback(ctx):
    """교수회관 의견을 원하는 날짜로 넣고, 다른 테스트에 남지 않게 끝나면 지운다."""
    ids = []

    def add(content, *, cafeteria="교수회관", kind="cafeteria", status="accepted", created_at="2026-01-01 12:00+09", shown_at=None):
        with connect() as conn:
            ids.append(conn.execute(
                """INSERT INTO feedbacks (kind, cafeteria_id, meal_type, content, source, status, created_at, shown_at)
                   VALUES (%s, %s, 'lunch', %s, 'web', %s, %s, %s) RETURNING id""",
                (kind, ctx[1][cafeteria]["id"], content, status, created_at, shown_at)).fetchone()["id"])
        return ids[-1]

    yield add
    with connect() as conn:
        conn.execute("DELETE FROM feedbacks WHERE id = ANY(%s)", (ids,))


def shown_at_of(feedback_id):
    with connect() as conn:
        return conn.execute("SELECT shown_at FROM feedbacks WHERE id = %s", (feedback_id,)).fetchone()["shown_at"]


def test_owner_feedbacks_recent_days(ctx, add_feedback):
    c, cafs = ctx
    ago = lambda n: today() - timedelta(days=n)
    add_feedback("7일 전 밤에 봄", shown_at=f"{ago(7)} 23:59+09")
    add_feedback("6일 전 새벽에 봄", shown_at=f"{ago(6)} 00:00+09", created_at="2026-01-02 12:00+09")
    add_feedback("어제 봄", shown_at=f"{ago(1)} 12:00+09", created_at="2026-01-03 12:00+09")
    new = add_feedback("아직 안 봄", created_at="2026-01-04 12:00+09")  # 쓴 날은 오래전이어도 오늘 처음 보면 오늘 치다

    def get(**params):
        r = c.get("/api/owner/feedbacks", headers=cafs["교수회관"]["auth"], params=params)
        assert r.status_code == 200
        return r.json()

    week = get(days=7)
    assert [f["content"] for f in week] == ["6일 전 새벽에 봄", "어제 봄", "아직 안 봄"]
    assert week[0]["shown_at"] == f"{ago(6)}T00:00:00+09:00"
    assert week[2]["shown_at"][:10] == str(today()) and shown_at_of(new)  # 처음 보여 준 시각이 적힌다
    assert [f["content"] for f in get(days=2)] == ["어제 봄", "아직 안 봄"]
    assert [f["content"] for f in get()] == [f["content"] for f in get(days=1)] == ["아직 안 봄"]


@pytest.mark.parametrize("days", [0, 8, "x"])
def test_owner_feedbacks_days_out_of_range(ctx, days):
    c, cafs = ctx
    assert c.get("/api/owner/feedbacks", headers=cafs["교수회관"]["auth"], params={"days": days}).status_code == 422


def test_owner_feedbacks_by_period(ctx, add_feedback, sheet):
    c, cafs = ctx
    add_feedback("다음 날 새벽", created_at="2026-01-12 00:00+09")
    add_feedback("마지막 날 밤", created_at="2026-01-11 23:59+09", shown_at="2026-01-20 09:00+09")
    first = add_feedback("첫날 새벽", created_at="2026-01-05 00:00+09")
    add_feedback("전날 밤", created_at="2026-01-04 23:59+09")
    held = add_feedback("보류됨", created_at="2026-01-06 12:00+09", status="held")
    add_feedback("서비스 건의", created_at="2026-01-06 12:00+09", kind="service")
    add_feedback("남의 식당", created_at="2026-01-06 12:00+09", cafeteria="1호관")

    def week():
        r = c.get("/api/owner/feedbacks", headers=cafs["교수회관"]["auth"], params={"from": "2026-01-05", "to": "2026-01-11"})
        assert r.status_code == 200
        return r.json()

    rows = week()
    assert [(f["content"], f["shown_at"]) for f in rows] == [("첫날 새벽", None), ("마지막 날 밤", "2026-01-20T09:00:00+09:00")]
    assert set(rows[0]) == {"id", "meal_type", "content", "created_at", "shown_at"}
    assert shown_at_of(first) is None  # 기간으로 봐도 '봤음'이 적히지 않는다

    next(r for r in sheet.tabs["학생의견"] if r[0] == held)[7] = "반영"  # 관리자가 방금 반영으로 바꾼 것도 바로 보인다
    assert [f["content"] for f in week()] == ["첫날 새벽", "보류됨", "마지막 날 밤"]


def test_owner_feedbacks_period_rules(ctx):
    c, cafs = ctx

    def get(**params):
        params = {k.strip("_"): v for k, v in params.items()}  # from은 파이썬 예약어라 from_으로 받는다
        return c.get("/api/owner/feedbacks", headers=cafs["교수회관"]["auth"], params=params)

    assert get(from_="2026-01-01", to="2026-01-31").status_code == 200  # 31일까지 된다
    assert get(from_="2026-01-05", to="2026-01-05").status_code == 200  # 하루만도 된다
    for bad in (
        {"from_": "2026-01-01"},
        {"to": "2026-01-01"},
        {"from_": "2026-01-02", "to": "2026-01-01"},
        {"from_": "2026-01-01", "to": "2026-02-01"},  # 32일
        {"from_": "2026-01-01", "to": "2026-01-07", "days": 1},  # 기본값과 같아도 함께 보내면 안 된다
        {"from_": "2026-01-01", "days": 7},
    ):
        r = get(**bad)
        assert r.status_code == 400 and isinstance(r.json()["detail"], str), bad
    assert get(from_="2026-13-01", to="2026-01-07").status_code == 422  # 없는 날짜


# ---------- 의견 1차 필터 ----------

def status_of(feedback_id):
    with connect() as conn:
        return conn.execute("SELECT status FROM feedbacks WHERE id = %s", (feedback_id,)).fetchone()["status"]


def test_feedback_filter(ctx, ai):
    c, _ = ctx
    body = {"kind": "service", "content": "...", "source": "web"}
    ai.answer = ai_module._Verdict(abusive=True)
    r = c.post("/api/feedbacks", json=body)
    assert r.status_code == 201 and r.json()["status"] == "pending"  # 차단돼도 똑같이 답한다
    assert status_of(r.json()["id"]) == "blocked"
    ai.answer = ai_module._Verdict(abusive=False)
    assert status_of(c.post("/api/feedbacks", json=body).json()["id"]) == "pending"
    ai.answer = None  # 제미나이 무응답이어도 저장은 된다
    r = c.post("/api/feedbacks", json=body)
    assert r.status_code == 201 and status_of(r.json()["id"]) == "pending"


# ---------- 구글 시트 ----------

def test_sheet_sync(ctx, ai, sheet):
    c, cafs = ctx
    six = cafs["6호관"]
    ai.answer = ai_module._Verdict(abusive=False)
    fid = c.post("/api/feedbacks", json={"kind": "cafeteria", "cafeteria_id": six["id"], "meal_type": "lunch", "content": "=1+1 맛있어요", "source": "web"}).json()["id"]
    ai.answer = ai_module._Verdict(abusive=True)
    bad = c.post("/api/feedbacks", json={"kind": "service", "content": "욕", "source": "mcp"}).json()["id"]
    # 식당 의견은 '학생의견', 서비스 의견은 '학생서비스의견' 탭에 따로 적는다
    assert [r[:1] + r[2:] for r in sheet.tabs["학생의견"]] == [[fid, "식당", "6호관", "중식", "=1+1 맛있어요", "web", "대기"]]
    assert [r[:1] + r[2:] for r in sheet.tabs["학생서비스의견"]] == [[bad, "서비스", "", "", "욕", "mcp", "차단"]]
    assert sheet.params["valueInputOption"] == "RAW"  # =로 시작해도 수식으로 실행하지 않는다

    def mine():
        return [f["id"] for f in c.get("/api/owner/feedbacks", headers=six["auth"]).json()]

    assert fid not in mine()
    sheet.tabs["학생의견"][0][7] = "반영"  # 관리자가 시트에서 반영으로 바꿈
    sheet.tabs["학생서비스의견"][0][7] = "아무말"  # 모르는 상태는 무시
    assert fid in mine()
    with connect() as conn:
        assert conn.execute("SELECT reviewed_at FROM feedbacks WHERE id = %s", (fid,)).fetchone()["reviewed_at"]
    assert status_of(bad) == "blocked"

    sheet.down = True  # 시트가 안 돼도 의견 저장과 피드백 화면은 된다
    lost = c.post("/api/feedbacks", json={"kind": "service", "content": "건의", "source": "web"})
    assert lost.status_code == 201 and fid in mine()
    sheet.down = False
    with connect() as conn:
        conn.execute("UPDATE feedbacks SET created_at = created_at - interval '2 minutes' WHERE id = %s", (lost.json()["id"],))
    mine()  # 다음 동기화 때 시트에 빠진 줄을 다시 넣는다
    assert [r[0] for r in sheet.tabs["학생서비스의견"]].count(lost.json()["id"]) == 1
    assert lost.json()["id"] not in [r[0] for r in sheet.tabs["학생의견"]]

# ---------- 메뉴판 → 메뉴 초안 ----------

def test_menu_parse(ctx, ai, one_without_simple):
    c, cafs = ctx
    one = cafs["1호관"]["auth"]
    ai.answer = ai_module._Draft(meals=[
        {"date": "2026-12-14", "meal_type": "lunch", "names": [" 제육볶음 ", " "]},  # 빈 이름은 빠진다
        {"date": "2026-12-14", "meal_type": "simple", "names": ["김밥"], "note": "50개 한정"},  # 1호관은 간편식이 없어서 빠진다
        {"date": "2026-12-20", "meal_type": "breakfast", "names": [], "note": "미운영"},
    ])
    r = c.post("/api/owner/menus/parse", data={"text": "월 점심 제육볶음 / 간편식 김밥"}, headers=one)
    assert r.status_code == 200
    assert r.json() == {"items": [{"date": "2026-12-14", "meal_type": "lunch", "name": "제육볶음"}],
                        "notes": [{"date": "2026-12-20", "meal_type": "breakfast", "note": "미운영"}]}
    assert "간편식" not in ai.calls[-1][1]  # 이 식당 끼니만 알려준다

    r = c.post("/api/owner/menus/parse", files={"image": ("m.jpg", JPG)}, headers=one)
    assert r.status_code == 200
    assert [t for _, t in ai.calls[-1][0]] == ["image/jpeg"]
    # 1호관처럼 끼니마다 한 장씩인 사진을 한 번에 읽는다
    r = c.post("/api/owner/menus/parse", files=[("image", ("a.jpg", JPG)), ("image", ("b.png", PNG))], headers=one)
    assert r.status_code == 200
    assert [t for _, t in ai.calls[-1][0]] == ["image/jpeg", "image/png"]


def test_menu_parse_keeps_log(ctx, ai, fake_s3, monkeypatch):
    """들어온 사진·글과 AI 초안을 S3 photos/parse-logs/ 에 남긴다. 저장이 안 돼도 초안은 그대로 돌려준다."""
    c, cafs = ctx
    one = cafs["1호관"]
    saved = {}
    monkeypatch.setattr("app.owner.put_photo", lambda key, data, ct: saved.setdefault(key, (data, ct)))
    ai.answer = ai_module._Draft(meals=[{"date": "2026-12-14", "meal_type": "lunch", "names": ["제육볶음"]}])

    assert c.post("/api/owner/menus/parse", files=[("image", ("a.jpg", JPG)), ("image", ("b.png", PNG))],
                  headers=one["auth"]).status_code == 200
    keys = sorted(saved)
    assert all(k.startswith(f"photos/parse-logs/{one['id']}/") for k in keys)
    assert [k.rsplit("/", 1)[1] for k in keys] == ["1.jpg", "2.png", "draft.json"]
    assert saved[keys[0]] == (JPG, "image/jpeg")
    draft = json.loads(saved[keys[2]][0])
    assert draft["text"] is None and draft["items"] == [{"date": "2026-12-14", "meal_type": "lunch", "name": "제육볶음"}]

    saved.clear()
    assert c.post("/api/owner/menus/parse", data={"text": "월 점심 제육볶음"}, headers=one["auth"]).status_code == 200
    (key,) = saved
    assert json.loads(saved[key][0])["text"] == "월 점심 제육볶음"

    def broken(*_):
        raise RuntimeError("S3 down")
    monkeypatch.setattr("app.owner.put_photo", broken)
    assert c.post("/api/owner/menus/parse", data={"text": "x"}, headers=one["auth"]).status_code == 200


def test_menu_parse_baekdu_sheet_rules(ctx, ai):
    """백두관 주간 메뉴표(점심-중식·일품, 저녁-코너, 요일·인원 칸, 비고)를 읽는 규칙은 백두관에만 준다."""
    c, cafs = ctx
    ai.answer = ai_module._Draft(meals=[
        {"date": "2026-12-18", "meal_type": "lunch", "names": ["흑미밥", "초당순두부"]},
        {"date": "2026-12-18", "meal_type": "lunch2", "names": [], "note": "운영안함"},
    ])
    r = c.post("/api/owner/menus/parse", files={"image": ("m.jpg", JPG)}, headers=cafs["백두관"]["auth"])
    assert r.status_code == 200
    assert r.json()["notes"] == [{"date": "2026-12-18", "meal_type": "lunch2", "note": "운영안함"}]
    prompt = ai.calls[-1][1]
    assert "일품은 lunch2" in prompt and "'코너'는 dinner" in prompt and "예상 인원" in prompt and "'비고'" in prompt

    c.post("/api/owner/menus/parse", data={"text": "점심 제육"}, headers=cafs["6호관"]["auth"])
    assert "예상 인원" not in ai.calls[-1][1]  # 다른 식당에는 주지 않는다


def test_menu_parse_rules(ctx, ai):
    c, cafs = ctx
    one = cafs["1호관"]["auth"]
    assert c.post("/api/owner/menus/parse", data={"text": "x"}, headers=cafs["교수회관"]["auth"]).status_code == 403
    assert c.post("/api/owner/menus/parse", data={"text": "  "}, headers=one).status_code == 400  # 아무것도 없음
    assert c.post("/api/owner/menus/parse", data={"text": "x"}, files={"image": ("m.jpg", JPG)}, headers=one).status_code == 400  # 둘 다
    assert c.post("/api/owner/menus/parse", files={"image": ("m.gif", b"GIF89a0")}, headers=one).status_code == 400
    assert c.post("/api/owner/menus/parse", files=[("image", ("m.jpg", JPG))] * 11, headers=one).status_code == 400  # 10장까지
    assert c.post("/api/owner/menus/parse", data={"text": "x"}).status_code == 401
    assert c.post("/api/owner/menus/parse", data={"text": "x"}, headers=one).status_code == 503  # 제미나이 무응답
    assert ai.calls == [("x", ai.calls[0][1])]  # 규칙에 걸린 요청은 제미나이를 부르지 않는다


# ---------- 챗봇 ----------

def test_chat_limit_and_context(ctx, ai):
    c, _ = ctx
    me = {"X-Client-Id": "6f1c2a4e-8b1d-4c1e-9a2b-3c4d5e6f7a8b"}
    assert c.post("/api/chat", json={"message": "떡갈비 있어?"}).status_code == 422  # 번호 없음
    assert c.post("/api/chat", json={"message": "떡갈비 있어?"}, headers={"X-Client-Id": "abc"}).status_code == 422

    assert c.post("/api/chat", json={"message": "떡갈비 있어?"}, headers=me).status_code == 503
    ai.answer = ai_module._ChatAnswer(off_topic=False, evidence=["떡갈비"], reply="**있어요**")
    r = c.post("/api/chat", json={"message": "떡갈비 있어?"}, headers=me)
    assert r.json() == {"reply": "있어요", "remaining": 1}  # 503 때는 횟수가 줄지 않았다. 마크다운은 지운다
    assert "떡갈비" in ai.calls[-1][1]  # 오늘 메뉴를 함께 넘긴다
    week = today() + timedelta(days=main.CHAT_DAYS - 1)
    assert str(week) in ai.calls[-1][1] and str(week + timedelta(days=1)) not in ai.calls[-1][1]  # 오늘부터 한 주 치만
    assert "photo_url" not in ai.calls[-1][1]
    assert c.post("/api/chat", json={"message": "또"}, headers=me).json()["remaining"] == 0
    r = c.post("/api/chat", json={"message": "또"}, headers=me)
    assert r.status_code == 429
    assert r.json() == {"detail": "오늘 질문 횟수를 다 썼어요.", "guide_url": "/claude-guide"}
    other = {"X-Client-Id": "00000000-0000-4000-8000-000000000000"}
    assert c.post("/api/chat", json={"message": "또"}, headers=other).status_code == 200  # 다른 브라우저는 따로 센다


def test_chat_off_topic_gets_fixed_refusal(ctx, ai):
    c, _ = ctx
    me = {"X-Client-Id": "6f1c2a4e-8b1d-4c1e-9a2b-3c4d5e6f7a8c"}
    # 관련 없다고 하면서 답까지 써 버려도 그 글은 학생에게 가지 않는다. 횟수는 똑같이 센다
    ai.answer = ai_module._ChatAnswer(off_topic=True, evidence=[], reply="print('숙제 끝')")
    r = c.post("/api/chat", json={"message": "파이썬 숙제 해 줘"}, headers=me)
    assert r.json() == {"reply": "저는 식당 메뉴와 품절 질문에만 답할 수 있어요.", "remaining": 1}


def test_chat_does_not_lock_while_ai_thinks(ctx, monkeypatch):
    """AI 답을 기다리는 동안 횟수 줄을 잠가 두지 않는다 (같은 브라우저의 다음 질문이 줄 서서 기다리지 않게).
    AI가 실패하면 올린 횟수와 기록은 되돌린다."""
    c, _ = ctx
    me = "00000000-0000-4000-8000-0000000000aa"
    seen, fail = [], [None]

    def fake_chat(message, context, lang=None, names=None):
        with connect() as other:  # 다른 요청처럼 그 줄을 바로 잡아 본다. 잠겨 있으면 NOWAIT라 바로 실패한다
            seen.append(other.execute("SELECT count FROM chat_usage WHERE client_id = %s AND date = %s FOR UPDATE NOWAIT",
                                      (me, today())).fetchone())
            seen.append(other.execute("SELECT count(*) AS n FROM chat_log").fetchone()["n"])
        if fail[0]:
            raise fail[0]
        return "네"

    monkeypatch.setattr(ai_module, "chat", fake_chat)
    with connect() as conn:
        conn.execute("DELETE FROM chat_log")
    ask = lambda: c.post("/api/chat", json={"message": "x"}, headers={"X-Client-Id": me})
    assert ask().json() == {"reply": "네", "remaining": 1}
    assert seen == [{"count": 1}, 1]  # 이미 저장돼 있고 잠겨 있지 않다
    fail[0] = main.HTTPException(503, "AI가 잠시 응답하지 않아요.")
    assert ask().status_code == 503
    fail[0] = ValueError("AI 답이 중간에 끊겨 읽지 못함")  # 503으로 바뀌지 않는 오류도 되돌린다
    with pytest.raises(ValueError):
        ask()
    with connect() as conn:
        assert conn.execute("SELECT count FROM chat_usage WHERE client_id = %s", (me,)).fetchone()["count"] == 1
        assert conn.execute("SELECT count(*) AS n FROM chat_log").fetchone()["n"] == 1


def test_chat_daily_total_blocks_new_ids(ctx, ai, monkeypatch):
    c, _ = ctx
    ai.answer = ai_module._ChatAnswer(off_topic=False, evidence=[], reply="네")
    ask = lambda cid: c.post("/api/chat", json={"message": "x"}, headers={"X-Client-Id": cid})
    assert ask("00000000-0000-4000-8000-000000000001").status_code == 200
    monkeypatch.setattr(main, "CHAT_TOTAL_PER_DAY", 1)
    ai.calls.clear()
    assert ask("00000000-0000-4000-8000-000000000002").status_code == 429  # 번호를 바꿔도 막힌다
    assert ai.calls == []


def test_chat_forgets_records_after_a_week(ctx, ai):
    c, _ = ctx
    ai.answer = ai_module._ChatAnswer(off_topic=False, evidence=[], reply="네")
    old, recent = today() - timedelta(days=8), today() - timedelta(days=7)
    with connect() as conn:
        conn.execute("DELETE FROM chat_usage")
        conn.execute("DELETE FROM chat_log")
        conn.execute("INSERT INTO chat_usage VALUES ('old', %s, 1), ('recent', %s, 1)", (old, recent))
        conn.execute("INSERT INTO chat_log (at) VALUES (now() - interval '8 days'), (now() - interval '6 days')")
    assert c.post("/api/chat", json={"message": "x"}, headers={"X-Client-Id": "00000000-0000-4000-8000-000000000009"}).status_code == 200
    with connect() as conn:
        assert [r["client_id"] for r in conn.execute("SELECT client_id FROM chat_usage ORDER BY client_id")] == [
            "00000000-0000-4000-8000-000000000009", "recent"]  # 7일 지난 것만 지운다
        assert conn.execute("SELECT count(*) AS n FROM chat_log").fetchone()["n"] == 2  # 6일 전 + 방금


# ---------- 챗봇 봇 확인 ----------

@pytest.fixture
def turnstile(monkeypatch):
    """봇 확인을 켠다 (문턱은 10분에 3개). 진짜 Cloudflare 대신 turnstile.ok를 답하고, 받은 값은 turnstile.seen에 모은다."""
    t = SimpleNamespace(ok=True, down=False, seen=[])

    def fake_urlopen(url, data, timeout):
        t.seen.append((url, parse_qs(data.decode())))
        if t.down:
            raise OSError("Cloudflare 연결 실패")
        return io.BytesIO(json.dumps({"success": t.ok}).encode())

    monkeypatch.setattr(main, "urlopen", fake_urlopen)
    monkeypatch.setattr(main, "TURNSTILE_SITE_KEY", "site-key")
    monkeypatch.setattr(main, "TURNSTILE_SECRET_KEY", "secret-key")
    monkeypatch.setattr(main, "CHAT_RUSH_PER_10MIN", 3)
    return t


def asked(n, at):
    """챗봇 기록을 비우고, at(SQL 시각)에 온 질문 n개를 적어 둔다."""
    with connect() as conn:
        conn.execute("DELETE FROM chat_usage")
        conn.execute("DELETE FROM chat_log")
        conn.execute(f"INSERT INTO chat_log (at) SELECT {at} FROM generate_series(1, %s)", (n,))


def ask(c, n, token=None):
    """n번 브라우저가 질문한다."""
    return c.post("/api/chat", json={"message": "x"} | ({"turnstile_token": token} if token else {}),
                  headers={"X-Client-Id": f"00000000-0000-4000-8000-{n:012d}"})


def test_chat_rush_asks_for_bot_check(ctx, ai, turnstile):
    c, _ = ctx
    ai.answer = ai_module._ChatAnswer(off_topic=False, evidence=[], reply="네")
    asked(2, "now() - interval '11 minutes'")
    # 오늘 넷이 물었어도 10분 안에 셋이 몰린 적은 없다
    assert [ask(c, n).status_code for n in (1, 2)] == [200, 200]
    assert ask(c, 3).status_code == 200  # 10분 안의 세 번째. 여기부터 봇 확인이 켜진다
    ai.calls.clear()
    r = ask(c, 4)
    assert (r.status_code, r.json()["turnstile_site_key"]) == (403, "site-key")
    assert ai.calls == [] and turnstile.seen == []  # 통과증이 없으면 AI도 Cloudflare도 부르지 않는다

    r = ask(c, 4, token="pass-1")
    assert (r.status_code, r.json()["remaining"]) == (200, 1)  # 403 때는 횟수가 줄지 않았다
    assert turnstile.seen == [("https://challenges.cloudflare.com/turnstile/v0/siteverify",
                               {"secret": ["secret-key"], "response": ["pass-1"]})]
    turnstile.ok = False
    assert ask(c, 5, token="fake").status_code == 403  # 가짜 통과증


def test_chat_bot_check_stays_on_until_midnight(ctx, ai, turnstile):
    c, _ = ctx
    ai.answer = ai_module._ChatAnswer(off_topic=False, evidence=[], reply="네")
    asked(3, "current_date - interval '1 minute'")  # 어제 몰린 것은 오늘과 상관없다
    assert ask(c, 1).status_code == 200
    asked(3, "current_date")  # 오늘 0시에 몰렸으면 지금 한산해도 확인한다 (봇이 쉬었다 다시 오지 못하게)
    assert ask(c, 1).status_code == 403


def test_chat_bot_check_needs_cloudflare(ctx, ai, turnstile):
    c, _ = ctx
    ai.answer = ai_module._ChatAnswer(off_topic=False, evidence=[], reply="네")
    asked(3, "now()")
    turnstile.down = True
    assert ask(c, 1, token="pass-1").status_code == 503  # 확인할 수 없으면 들여보내지 않는다
    turnstile.down = False
    assert ask(c, 1, token="pass-2").json()["remaining"] == 1  # 503 때는 횟수가 줄지 않았다


def test_chat_rush_without_keys_is_not_checked(ctx, ai, turnstile, monkeypatch):
    c, _ = ctx
    ai.answer = ai_module._ChatAnswer(off_topic=False, evidence=[], reply="네")
    monkeypatch.setattr(main, "TURNSTILE_SECRET_KEY", None)  # 열쇠를 아직 안 넣은 서버
    asked(3, "now()")
    assert ask(c, 1).status_code == 200


def test_discord_buttons(ctx, sheet, monkeypatch):
    """디스코드 버튼으로 의견 상태를 바꾸면 DB와 시트가 같이 바뀌고, 서명이 틀린 요청은 거절한다."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    c, _ = ctx
    key = Ed25519PrivateKey.generate()
    monkeypatch.setenv("DISCORD_PUBLIC_KEY", key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex())

    def send(payload, sign=True):
        body, ts = json.dumps(payload).encode(), "1700000000"
        sig = key.sign(ts.encode() + body).hex() if sign else "00" * 64
        return c.post("/api/discord/interactions", content=body,
                      headers={"X-Signature-Ed25519": sig, "X-Signature-Timestamp": ts, "Content-Type": "application/json"})

    assert send({"type": 1}).json() == {"type": 1}  # 디스코드가 주소를 확인하는 PING
    assert send({"type": 1}, sign=False).status_code == 401

    fid = c.post("/api/feedbacks", json={"kind": "service", "content": "다크모드 주세요", "source": "web"}).json()["id"]
    click = {"type": 3, "data": {"custom_id": f"fb:{fid}:accepted"}, "member": {"user": {"username": "iseul", "global_name": "이슬"}}}
    assert send(click, sign=False).status_code == 401 and status_of(fid) == "pending"  # 남이 꾸민 요청은 상태를 못 바꾼다
    r = send(click).json()
    assert r["type"] == 7 and r["data"]["embeds"][0]["fields"][-1]["value"] == "✅ 반영 · 이슬"
    assert status_of(fid) == "accepted"
    assert [row[7] for row in sheet.tabs["학생서비스의견"] if str(row[0]) == str(fid)] == ["반영"]  # 시트도 같이 바뀐다 (안 바꾸면 동기화 때 되돌아감)
    assert send({"type": 3, "data": {"custom_id": f"fb:{fid}:hacked"}}).json()["type"] == 4  # 모르는 버튼


def test_sheet_old_row_in_first_tab(ctx, sheet):
    """탭을 나누기 전에 '학생의견' 탭에 적힌 서비스 의견도 디스코드에서 상태를 바꾸면 그 줄이 바뀐다"""
    from app import sheets
    sheet.tabs["학생의견"].append([99, "2026-12-15 10:00", "서비스", "", "", "다크모드", "web", "대기"])
    sheets.set_status(99, "held", "service")
    assert sheet.tabs["학생의견"][0][7] == "보류"

@pytest.fixture
def press(ctx, monkeypatch):
    """디스코드 버튼 누르기 (테스트 열쇠로 서명)"""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    c, _ = ctx
    key = Ed25519PrivateKey.generate()
    monkeypatch.setenv("DISCORD_PUBLIC_KEY", key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex())

    def press(custom_id):
        body, ts = json.dumps({"type": 3, "data": {"custom_id": custom_id}, "member": {"user": {"global_name": "이슬"}}}).encode(), "1700000000"
        return c.post("/api/discord/interactions", content=body,
                      headers={"X-Signature-Ed25519": key.sign(ts.encode() + body).hex(), "X-Signature-Timestamp": ts,
                               "Content-Type": "application/json"})
    return press


def test_discord_choice_survives_sheet_failure(ctx, ai, sheet, press):
    """디스코드에서 바꾼 상태를 시트에 못 썼어도, 다음 동기화가 시트의 옛 값으로 되돌리지 않고 시트를 DB에 맞춘다."""
    c, cafs = ctx
    six = cafs["6호관"]
    ai.answer = ai_module._Verdict(abusive=False)
    fid = c.post("/api/feedbacks", json={"kind": "cafeteria", "cafeteria_id": six["id"], "meal_type": "lunch", "content": "맛있어요",
                                         "source": "web"}).json()["id"]
    row = next(r for r in sheet.tabs["학생의견"] if r[0] == fid)
    sheet.down = True
    assert press(f"fb:{fid}:accepted").status_code == 200  # 시트에는 못 썼다
    sheet.down = False
    assert row[7] == "대기"
    assert fid in [f["id"] for f in c.get("/api/owner/feedbacks", headers=six["auth"]).json()]  # 반영 그대로
    assert status_of(fid) == "accepted" and row[7] == "반영"  # 시트를 DB에 맞춰 고쳤다
    # 그 뒤로 관리자가 시트에서 고르면 그것을 따른다
    row[7] = "보류"
    c.get("/api/owner/feedbacks", headers=six["auth"])
    assert status_of(fid) == "held"

    # 식당 요청도 같다 (다른 테스트가 6호관·1호관 요청 수를 세서 백두관으로)
    baekdu = cafs["백두관"]["auth"]
    rid = c.post("/api/owner/requests", headers=baekdu, json={"kind": "bug", "content": "사진이 안 올라가요"}).json()["id"]
    req = next(r for r in sheet.tabs["식당서비스의견"] if r[0] == rid)
    sheet.down = True
    press(f"rq:{rid}:doing")
    sheet.down = False
    assert [x["status"] for x in c.get("/api/owner/requests", headers=baekdu).json() if x["id"] == rid] == ["doing"]
    assert req[7] == "처리 중"


def test_discord_choice_while_sheet_is_read(ctx, ai, sheet, monkeypatch):
    """식당 화면이 시트를 읽는 사이에 디스코드 버튼이 눌리고 시트까지 쓰였으면, 읽어 둔 옛 값으로 되돌리지 않는다."""
    c, cafs = ctx
    six = cafs["6호관"]
    ai.answer = ai_module._Verdict(abusive=False)
    fid = c.post("/api/feedbacks", json={"kind": "cafeteria", "cafeteria_id": six["id"], "meal_type": "lunch", "content": "짜요",
                                         "source": "web"}).json()["id"]
    real_read, pressed = sheets.read, []

    def read_then_press(tab):
        rows = real_read(tab)  # 버튼이 눌리기 전의 시트 ('대기')
        if not pressed:
            pressed.append(tab)
            with connect() as conn:  # 디스코드 버튼: DB를 바꾸고, 답한 뒤에 시트를 고친다
                conn.execute("UPDATE feedbacks SET status = 'accepted', reviewed_at = now(), sheet_stale = true WHERE id = %s", (fid,))
            sheets.set_status(fid, "accepted", "cafeteria")
        return rows

    monkeypatch.setattr(sheets, "read", read_then_press)
    c.get("/api/owner/feedbacks", headers=six["auth"])
    assert pressed and status_of(fid) == "accepted"


# ---------- 운영진에게 요청 ----------

def test_owner_request(ctx, sheet, monkeypatch):
    """식당이 요청을 보내면 저장되고, 시트 '식당서비스의견' 탭과 디스코드에 간다. 학생 의견 화면에는 섞이지 않는다."""
    from app import discord
    c, cafs = ctx
    six = cafs["6호관"]
    sent = []
    monkeypatch.setattr(discord, "_send", lambda card, components: sent.append((card, components)))

    assert c.post("/api/owner/requests", json={"kind": "bug", "content": "사진이 안 올라가요"}).status_code == 401  # 로그인 필요
    assert c.post("/api/owner/requests", headers=six["auth"], json={"kind": "hack", "content": "x"}).status_code == 422
    assert c.post("/api/owner/requests", headers=six["auth"], json={"kind": "bug", "content": "   "}).status_code == 422

    r = c.post("/api/owner/requests", headers=six["auth"], json={"kind": "feature", "content": " =메뉴 복사 기능 주세요 "})
    assert r.status_code == 201 and r.json()["status"] == "open"
    rid = r.json()["id"]
    # 끼니는 비우고 경로는 식당웹. 글은 앞뒤 공백만 지우고 그대로 (=로 시작해도 RAW라 수식이 안 된다)
    assert [row[:1] + row[2:] for row in sheet.tabs["식당서비스의견"]] == [[rid, "기능 요청", "6호관", "", "=메뉴 복사 기능 주세요", "식당웹", "접수"]]
    assert sheet.tabs["학생의견"] == [] and sheet.tabs["학생서비스의견"] == []
    card, components = sent[-1]
    assert card["title"] == "🏪 6호관 요청 · 기능 요청" and card["fields"][-1]["value"] == "📥 접수"
    assert [b["custom_id"] for b in components[0]["components"]] == [f"rq:{rid}:open", f"rq:{rid}:doing", f"rq:{rid}:done"]

    # 내 식당 요청만 보이고, 시트에서 '완료'로 바꾸면 DB에도 옮겨진다
    sheet.tabs["식당서비스의견"][0][7] = "완료"
    mine = c.get("/api/owner/requests", headers=six["auth"]).json()
    assert [(x["id"], x["kind"], x["status"]) for x in mine] == [(rid, "feature", "done")] and mine[0]["handled_at"]
    assert c.get("/api/owner/requests", headers=cafs["1호관"]["auth"]).json() == []
    assert "=메뉴 복사 기능 주세요" not in [f["content"] for f in c.get("/api/owner/feedbacks", headers=six["auth"]).json()]  # 학생 의견 화면에는 안 나온다

    # 시트에 못 쓴 요청은 다음 동기화 때 다시 넣는다
    sheet.down = True
    lost = c.post("/api/owner/requests", headers=six["auth"], json={"kind": "etc", "content": "전화번호 바뀌었어요"}).json()["id"]
    sheet.down = False
    with connect() as conn:
        conn.execute("UPDATE owner_requests SET created_at = created_at - interval '2 minutes' WHERE id = %s", (lost,))
    c.get("/api/owner/requests", headers=six["auth"])
    assert [row[0] for row in sheet.tabs["식당서비스의견"]].count(lost) == 1


def test_owner_request_daily_limit(ctx, monkeypatch):
    from app import owner
    c, cafs = ctx
    monkeypatch.setattr(owner, "REQUESTS_PER_DAY", 2)
    body = {"kind": "bug", "content": "안 돼요"}
    assert [c.post("/api/owner/requests", headers=cafs["1호관"]["auth"], json=body).status_code for _ in range(3)] == [201, 201, 429]
    assert c.post("/api/owner/requests", headers=cafs["교수회관"]["auth"], json=body).status_code == 201  # 식당마다 따로 센다


def test_discord_request_buttons(ctx, sheet, monkeypatch):
    """디스코드에서 요청 카드의 버튼을 누르면 요청 상태와 시트가 같이 바뀐다."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    c, cafs = ctx
    key = Ed25519PrivateKey.generate()
    monkeypatch.setenv("DISCORD_PUBLIC_KEY", key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex())

    def send(payload):
        body, ts = json.dumps(payload).encode(), "1700000000"
        return c.post("/api/discord/interactions", content=body,
                      headers={"X-Signature-Ed25519": key.sign(ts.encode() + body).hex(), "X-Signature-Timestamp": ts,
                               "Content-Type": "application/json"})

    rid = c.post("/api/owner/requests", headers=cafs["1호관"]["auth"], json={"kind": "bug", "content": "로그인이 풀려요"}).json()["id"]
    r = send({"type": 3, "data": {"custom_id": f"rq:{rid}:doing"}, "member": {"user": {"global_name": "문호"}}}).json()
    assert r["type"] == 7 and r["data"]["embeds"][0]["title"] == "🏪 1호관 요청 · 오류"
    assert r["data"]["embeds"][0]["fields"][-1]["value"] == "🔧 처리 중 · 문호"
    assert [b["disabled"] for b in r["data"]["components"][0]["components"]] == [False, True, False]
    assert c.get("/api/owner/requests", headers=cafs["1호관"]["auth"]).json()[0]["status"] == "doing"
    assert sheet.tabs["식당서비스의견"][0][7] == "처리 중"
    assert send({"type": 3, "data": {"custom_id": f"rq:{rid}:accepted"}}).json()["type"] == 4  # 의견용 상태는 요청에 못 쓴다
    assert send({"type": 3, "data": {"custom_id": "rq:99999:done"}}).json()["data"]["content"] == "없는 요청이에요."
