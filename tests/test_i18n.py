import os

os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL", "postgresql:///azik_test")

import pytest
from fastapi.testclient import TestClient

from app import ai as ai_module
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
    with TestClient(app) as c:
        for caf in cafs.values():
            r = c.post("/api/owner/login", json={"slug": caf["slug"], "pin": caf["pin"]})
            caf["auth"] = {"Authorization": f"Bearer {r.json()['token']}"}
        yield c, cafs


def six_lunch(c, lang=None):
    six = next(x for x in c.get("/api/menus", params={"lang": lang} if lang else {}).json()["days"][0]["cafeterias"]
               if x["name"] == "6호관")
    return next(m for m in six["meals"] if m["meal_type"] == "lunch")


def save(c, caf, names, note=None):
    body = {"items": [{"date": str(today()), "meal_type": "lunch", "name": n} for n in names],
            "notes": [{"date": str(today()), "meal_type": "lunch", "note": note}] if note else []}
    assert c.put("/api/owner/menus", json=body, headers=caf["auth"]).status_code == 200


def test_saved_menus_are_translated_with_description(ctx, translator):
    c, cafs = ctx
    save(c, cafs["6호관"], ["제육볶음", "백미밥"], note="50개 한정")
    meal = six_lunch(c, "en")
    assert [(i["name"], i["name_tr"], i["description"]) for i in meal["items"]] == [
        ("제육볶음", "en:제육볶음", "en desc:제육볶음"), ("백미밥", "en:백미밥", "en desc:백미밥")]
    assert meal["note"] == "50개 한정" and meal["note_tr"] == "en:50개 한정"
    assert six_lunch(c, "ja")["items"][0]["name_tr"] == "ja:제육볶음"
    # 안내 글은 설명 없이 이름만 번역한다
    assert (["50개 한정"], "text") in translator.calls


def test_without_lang_response_is_unchanged(ctx):
    c, _ = ctx
    item = six_lunch(c)["items"][0]
    assert "name_tr" not in item and "description" not in item


def test_same_name_is_translated_only_once(ctx, translator):
    c, cafs = ctx
    save(c, cafs["1호관"], ["백미밥", "김치찌개"])
    asked = [t for texts, kind in translator.calls if kind == "menu" for t in texts]
    assert "김치찌개" in asked and "백미밥" not in asked  # 6호관에서 이미 번역했다


def test_parsed_menu_is_translated_before_saving(ctx, translator, ai):
    c, cafs = ctx
    ai.answer = ai_module._Draft(meals=[{"date": today(), "meal_type": "lunch", "names": ["돈까스"], "note": "미운영"}])
    assert c.post("/api/owner/menus/parse", data={"text": "점심 돈까스"}, headers=cafs["6호관"]["auth"]).status_code == 200
    with connect() as db:
        rows = {x["ko"]: x["kind"] for x in db.execute("SELECT ko, kind FROM translations WHERE ko IN ('돈까스', '미운영')")}
    assert rows == {"돈까스": "menu", "미운영": "text"}


def test_notice_and_substitute_are_translated(ctx):
    c, cafs = ctx
    six = cafs["6호관"]
    assert c.post("/api/owner/notices", json={"meal_type": "lunch", "content": "30분 일찍 마감합니다"},
                  headers=six["auth"]).status_code == 201
    item = six_lunch(c)["items"][0]
    assert c.put(f"/api/owner/sold-outs/{item['id']}", json={"substitute": "카레라이스"}, headers=six["auth"]).status_code == 200
    meal = six_lunch(c, "zh")
    assert meal["notices"][-1]["content_tr"] == "zh:30분 일찍 마감합니다"
    assert meal["items"][0]["sold_out"]["substitute_tr"] == "zh:카레라이스"


def test_missing_translation_is_korean_now_and_translated_later(ctx, translator):
    c, cafs = ctx
    with connect() as db:  # AI가 실패해서 번역이 빠진 상황
        db.execute("DELETE FROM translations WHERE ko = '제육볶음'")
    translator.down = True
    save(c, cafs["6호관"], ["제육볶음"])
    item = six_lunch(c, "en")["items"][0]
    assert item["name"] == "제육볶음" and item["name_tr"] is None and item["description"] is None  # 500이 아니라 한국어로
    translator.down = False
    six_lunch(c, "en")  # 학생이 볼 때 다시 번역을 건다
    assert six_lunch(c, "en")["items"][0]["name_tr"] == "en:제육볶음"


def test_cafeteria_info_translated(ctx):
    c, _ = ctx
    c.get("/api/cafeterias", params={"lang": "en"})  # 처음 볼 때 번역을 건다
    six = c.get("/api/cafeterias", params={"lang": "en"}).json()[1]
    assert six["name_tr"] == "en:6호관" and six["location_tr"] == f"en:{six['location']}"
    assert six["info_tr"] == [f"en:{x}" for x in six["info"]]
    assert all(h["price_label_tr"] == (h["price_label"] and f"en:{h['price_label']}") for h in six["meal_hours"])
    assert "name_tr" not in c.get("/api/cafeterias").json()[1]


def test_unknown_lang_rejected(ctx):
    c, _ = ctx
    assert c.get("/api/menus", params={"lang": "fr"}).status_code == 422
