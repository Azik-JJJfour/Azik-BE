import os

# app.db 는 처음 불릴 때 DATABASE_URL 을 읽는다. 어떤 테스트 파일이 먼저 app 을 불러도 테스트 DB를 쓰도록 가장 먼저 맞춘다
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL", "postgresql:///azik_test")

from types import SimpleNamespace  # noqa: E402

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from app import ai as ai_module, sheets  # noqa: E402


@pytest.fixture(autouse=True)
def ai(monkeypatch):
    """테스트에서는 진짜 AI 대신 ai.answer를 돌려준다. None이면 AI가 응답하지 않는 상황(503)."""
    ai = SimpleNamespace(answer=None, calls=[])

    def fake_ask(contents, system, schema=None, **options):
        ai.calls.append((contents, system))
        if ai.answer is None:
            raise HTTPException(503, "AI가 잠시 응답하지 않아요.")
        return ai.answer

    monkeypatch.setattr(ai_module, "_ask", fake_ask)
    return ai


@pytest.fixture(autouse=True)
def translator(monkeypatch):
    """테스트에서는 진짜 AI 대신 정해진 모양으로 번역한다 ("떡갈비" → "en:떡갈비"). down이면 AI가 응답하지 않는 상황."""
    tr = SimpleNamespace(calls=[], down=False)

    def fake_translate(texts, kind):
        tr.calls.append((list(texts), kind))
        if tr.down:
            raise HTTPException(503, "AI가 잠시 응답하지 않아요.")
        desc = (lambda lang, t: f"{lang} desc:{t}") if kind == "menu" else (lambda lang, t: None)
        return [ai_module.Translation(ko=t, en=f"en:{t}", zh=f"zh:{t}", ja=f"ja:{t}",
                                      desc_en=desc("en", t), desc_zh=desc("zh", t), desc_ja=desc("ja", t),
                                      roman=f"roman:{t}" if kind == "menu" else None) for t in texts]

    monkeypatch.setattr(ai_module, "translate", fake_translate)
    return tr


@pytest.fixture(autouse=True)
def sheet(monkeypatch):
    """테스트에서는 진짜 구글 시트 대신 sheet.rows(2행부터의 줄 목록)를 쓴다. sheet.down이면 연결 실패."""
    sheet = SimpleNamespace(rows=[], down=False, params=None)

    def reply(data=None):
        if sheet.down:
            raise ConnectionError("시트 연결 실패")
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: data)

    def get(url, timeout):
        return reply({"values": [list(map(str, r)) for r in sheet.rows]})

    def post(url, params, json, timeout):
        r = reply()
        sheet.params = params
        sheet.rows += json["values"]
        return r

    def put(url, params, json, timeout):
        # "fake/H3" → 3행(시트 줄 목록의 두 번째)의 H칸
        r = reply()
        row = sheet.rows[int(url.rsplit("/H", 1)[1]) - 2]
        row[7:] = json["values"][0]
        return r

    monkeypatch.setattr(sheets, "_session", lambda: (SimpleNamespace(get=get, post=post, put=put), "fake"))
    return sheet
