import os

os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL", "postgresql:///azik_test")

import pytest
from fastapi.testclient import TestClient

from app import ai as ai_module, claude, i18n
from app.db import connect, init_schema, today
from app.main import app
from app.seed import seed

real_translate = ai_module.translate  # conftest가 가짜로 바꾸기 전의 진짜 함수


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
    assert [(i["name"], i["name_tr"], i["name_roman"], i["description"]) for i in meal["items"]] == [
        ("제육볶음", "en:제육볶음", "roman:제육볶음", "en desc:제육볶음"), ("백미밥", "en:백미밥", "roman:백미밥", "en desc:백미밥")]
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
    assert six["name_tr"] == "Dorm 6" and six["location_tr"] == f"en:{six['location']}"
    assert six["info_tr"] == [f"en:{x}" for x in six["info"]]
    assert all(h["price_label_tr"] == (h["price_label"] and f"en:{h['price_label']}") for h in six["meal_hours"])
    assert "name_tr" not in c.get("/api/cafeterias").json()[1]


def test_unknown_lang_rejected(ctx):
    c, _ = ctx
    assert c.get("/api/menus", params={"lang": "fr"}).status_code == 422


def test_faculty_menu_uses_official_names(ctx, translator):
    c, _ = ctx
    faculty = next(x for x in c.get("/api/menus", params={"lang": "en"}).json()["days"][0]["cafeterias"] if x["name"] == "교수회관")
    items = {i["name"]: i for m in faculty["meals"] for i in m["items"]}
    if not items:  # 주말이면 고정 메뉴가 안 나온다
        return
    assert items["돌담아래순두부"]["name_tr"] == "Soft Tofu Stew"
    assert items["돌담아래순두부"]["name_roman"] == "Doldam Arae Sundubu"
    assert items["들기름비빔국수"]["description"].endswith("No pork.")
    asked = [t for texts, _ in translator.calls for t in texts]
    assert "돌담아래순두부" not in asked  # 메뉴판 이름이 있어서 AI에 묻지 않는다


def test_official_names_win_over_earlier_ai_translation(ctx):
    with connect() as db:
        db.execute("UPDATE translations SET en = 'AI guess' WHERE ko = '제주도새기국밥'")
    i18n.save_official()
    with connect() as db:
        row = db.execute("SELECT en, ja FROM translations WHERE ko = '제주도새기국밥'").fetchone()
    assert row == {"en": "Jeju Pork Soup with Rice", "ja": "チェジュ豚肉クッパ"}


def test_chat_answers_in_chosen_language(ctx, ai):
    c, _ = ctx
    me = {"X-Client-Id": "11111111-2222-4333-8444-555555555555"}
    ai.answer = ai_module._ChatAnswer(off_topic=False, evidence=[], reply="Spicy Pork (제육볶음) at Dorm 6.")
    r = c.post("/api/chat", json={"message": "What's for lunch?", "lang": "en"}, headers=me)
    assert r.json()["reply"] == "Spicy Pork (제육볶음) at Dorm 6."
    prompt = ai.calls[-1][1]
    assert "영어(English)로 답한다" in prompt and "name_tr" in prompt and "en:제육볶음" in prompt  # 번역 이름을 함께 넘긴다
    c.post("/api/chat", json={"message": "점심 뭐야?"}, headers=me)
    assert "한국어로 답한다" in ai.calls[-1][1] and "en:제육볶음" not in ai.calls[-1][1]
    # 화면이 한국어여도 영어로 물으면 영어로 답하게 한다 (메뉴 이름 뒤에 한국어)
    other = {"X-Client-Id": "21111111-2222-4333-8444-555555555555"}  # 한 사람은 하루 2번까지라 다른 브라우저로
    assert c.post("/api/chat", json={"message": "I wanna fresh vegetable"}, headers=other).status_code == 200
    prompt = ai.calls[-1][1]
    assert "질문을 쓴 언어로" in prompt and "Dorm 1 (1호관)" in prompt and "en:제육볶음" in prompt  # 영어 이름을 앞에

    assert c.post("/api/chat", json={"message": "hi", "lang": "fr"}, headers=me).status_code == 422


@pytest.mark.parametrize("n, message, lang, reply", [
    (1, "Write my essay", None, "I can only answer questions about cafeteria menus and sold-out items."),
    (2, "帮我写作业", None, "我只能回答有关食堂菜单和售罄情况的问题。"),
    (3, "宿題をやって", None, "食堂のメニューと売り切れに関する質問にのみお答えできます。"),
    (4, "숙제 해 줘", "en", "저는 식당 메뉴와 품절 질문에만 답할 수 있어요."),  # 화면 언어보다 질문한 언어가 먼저다
    (5, "1+1=?", "en", "I can only answer questions about cafeteria menus and sold-out items."),  # 언어를 모르면 화면 언어
])
def test_chat_refuses_off_topic_in_question_language(ctx, ai, n, message, lang, reply):
    c, _ = ctx
    ai.answer = ai_module._ChatAnswer(off_topic=True, evidence=[], reply="")
    r = c.post("/api/chat", json={"message": message, "lang": lang}, headers={"X-Client-Id": f"31111111-2222-4333-8444-55555555555{n}"})
    assert r.json()["reply"] == reply


def test_guess_lang():
    assert [i18n.guess_lang(x) for x in ["점심 뭐야", "lunch?", "午饭吃什么", "お昼は何？", "1 2 3"]] == ["ko", "en", "zh", "ja", None]


def test_menu_translated_before_roman_column_gets_roman(ctx, translator):
    """로마자 칸이 생기기 전에 번역한 메뉴는 이름은 그대로 두고 로마자만 채운다"""
    c, _ = ctx
    with connect() as db:
        db.execute("UPDATE translations SET roman = NULL, en = 'Fixed by hand' WHERE ko = '백미밥'")
    six_lunch(c, "en")  # 볼 때 로마자가 비었으면 다시 맡긴다
    with connect() as db:
        row = db.execute("SELECT en, roman FROM translations WHERE ko = '백미밥'").fetchone()
    assert row == {"en": "Fixed by hand", "roman": "roman:백미밥"}


def test_description_from_old_rule_is_hidden_and_rewritten(ctx, translator):
    """설명 규칙이 바뀌면 예전 설명은 숨기고, 학생이 볼 때 설명만 다시 쓴다 (이름은 그대로)"""
    c, cafs = ctx
    save(c, cafs["6호관"], ["제육볶음", "백미밥"])
    with connect() as db:
        db.execute("UPDATE translations SET desc_v = 1, desc_en = 'Salad with a tangy house dressing.', en = 'Fixed by hand', "
                   "roman = 'Baekmi Bap' "
                   "WHERE ko = '백미밥'")
    rice = next(i for i in six_lunch(c, "en")["items"] if i["name"] == "백미밥")
    assert rice["name_tr"] == "Fixed by hand" and rice["description"] is None and rice["name_roman"] is None  # 예전 것은 안 보인다
    with connect() as db:
        row = db.execute("SELECT en, desc_en, roman, desc_v FROM translations WHERE ko = '백미밥'").fetchone()
    assert row == {"en": "Fixed by hand", "desc_en": "en desc:백미밥", "roman": "roman:백미밥", "desc_v": i18n.DESC_V}


def test_translate_prompt_keeps_description_to_the_name():
    rule = ai_module.TRANSLATE_PROMPT["menu"]
    assert "이름에 적힌 것만" in rule and "house dressing" in rule and "Baengmibap" in rule


def test_cafeteria_names_are_fixed(ctx):
    """식당 이름은 AI가 아니라 정해 둔 이름을 쓴다 (1호관 → Dorm 1)"""
    c, _ = ctx
    with connect() as db:
        db.execute("UPDATE translations SET en = 'Building 1' WHERE ko = '1호관'")
    i18n.save_official()  # 서버를 켤 때마다 다시 넣는다
    names = {x["name"]: x["name_tr"] for x in c.get("/api/cafeterias", params={"lang": "en"}).json()}
    assert names["1호관"] == "Dorm 1" and names["6호관"] == "Dorm 6" and names["교수회관"] == "Faculty Hall"


def test_menus_say_which_are_basic_without_lang(ctx, translator):
    """밥·김치 같은 기본 반찬인지는 언어를 고르지 않아도 메뉴마다 실린다 (학생 화면이 메인 메뉴를 앞에 둔다)"""
    c, cafs = ctx
    save(c, cafs["6호관"], ["제육볶음", "백미밥", "깍두기"])
    assert [(i["name"], i["basic"]) for i in six_lunch(c)["items"]] == [("제육볶음", False), ("백미밥", True), ("깍두기", True)]


def test_menu_translated_before_basic_column_gets_only_basic(ctx, translator):
    """기본 반찬 칸이 생기기 전에 번역한 메뉴는 그 칸만 채우고, 고쳐 둔 이름·설명·로마자는 그대로 둔다"""
    c, cafs = ctx
    save(c, cafs["6호관"], ["제육볶음", "백미밥"])
    with connect() as db:
        db.execute("UPDATE translations SET basic = NULL, en = 'Fixed by hand', desc_en = 'Hand desc', roman = 'Hand roman' WHERE ko = '백미밥'")
    assert next(i for i in six_lunch(c)["items"] if i["name"] == "백미밥")["basic"] is None  # 이번엔 모르고, 답을 보낸 뒤 채운다
    with connect() as db:
        row = db.execute("SELECT en, desc_en, roman, basic FROM translations WHERE ko = '백미밥'").fetchone()
    assert row == {"en": "Fixed by hand", "desc_en": "Hand desc", "roman": "Hand roman", "basic": True}


def test_official_faculty_menus_are_main(ctx):
    """교수회관 고정 메뉴는 모두 한 그릇 요리라 기본 반찬이 아니다"""
    with connect() as db:
        rows = db.execute("SELECT basic FROM translations WHERE ko = ANY(%s)", (list(i18n.OFFICIAL),)).fetchall()
    assert rows and all(r["basic"] is False for r in rows)


def test_translate_prompt_explains_basic():
    rule = ai_module.TRANSLATE_PROMPT["menu"]
    assert "basic" in rule and "깍두기 → true" in rule and "김치볶음밥 → false" in rule


def test_multiline_notice_is_translated_as_one(ctx, monkeypatch):
    """공지 입력칸은 줄바꿈이 된다. AI에는 글마다 한 줄로 물으므로, 줄바꿈이 있는 글도 한 줄로 보내고 원문에 번역을 붙인다"""
    c, cafs = ctx
    monkeypatch.setattr(ai_module, "translate", real_translate)
    monkeypatch.setattr(ai_module, "_ask", lambda contents, *_: ai_module._Translations(
        items=[ai_module.Translation(ko=line, en=f"en:{line}", zh="zh", ja="ja") for line in contents.split("\n")]))
    notice = "오늘 점심은\n13시에 마감해요"
    c.post("/api/owner/notices", json={"meal_type": "lunch", "content": notice}, headers=cafs["6호관"]["auth"])
    shown = next(n for n in six_lunch(c, "en")["notices"] if n["content"] == notice)
    assert shown["content_tr"] == "en:오늘 점심은 13시에 마감해요"


@pytest.mark.parametrize("kind, answer", [
    ("text", []),  # 답에서 그 글이 빠졌다 (AI가 오타를 고쳐 돌려주면 원문과 달라 버려진다)
    ("menu", [ai_module.Translation(ko="새메뉴", en="New", zh="新", ja="新")]),  # 로마자·기본 반찬 여부가 비었다
])
def test_text_ai_left_out_is_not_asked_on_every_view(ctx, monkeypatch, kind, answer):
    """AI가 답했는데도 덜 채워진 글은 화면을 열 때마다 다시 묻지 않고 RETRY_S 뒤에 다시 맡긴다 (볼 때마다 요금이 든다)"""
    calls, clock = [], [1000.0]
    monkeypatch.setattr(ai_module, "translate", lambda texts, _: calls.append(texts) or answer)
    monkeypatch.setattr(i18n, "_retry_at", {})
    monkeypatch.setattr(i18n, "monotonic", lambda: clock[0])
    for _ in range(5):
        i18n.ensure(["새메뉴"], kind)
    assert len(calls) == 1
    clock[0] += i18n.RETRY_S
    i18n.ensure(["새메뉴"], kind)
    assert len(calls) == 2


def test_unusable_answer_is_not_asked_on_every_view(monkeypatch):
    """AI가 답은 했는데 거절했거나 답이 잘려 쓸 수 없으면 요금은 들었다. 화면을 열 때마다 다시 묻지 않고 RETRY_S 뒤에 다시 맡긴다"""
    calls, clock = [], [1000.0]

    def unusable(texts, _):
        calls.append(texts)
        raise claude.Unusable()
    monkeypatch.setattr(ai_module, "translate", unusable)
    monkeypatch.setattr(i18n, "_retry_at", {})
    monkeypatch.setattr(i18n, "monotonic", lambda: clock[0])
    for _ in range(5):
        i18n.ensure(["새메뉴"], "menu")
    assert len(calls) == 1
    clock[0] += i18n.RETRY_S
    i18n.ensure(["새메뉴"], "menu")
    assert len(calls) == 2
