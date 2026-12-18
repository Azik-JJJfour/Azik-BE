import os

# app.db 는 처음 불릴 때 DATABASE_URL 을 읽는다. 어떤 테스트 파일이 먼저 app 을 불러도 테스트 DB를 쓰도록 가장 먼저 맞춘다
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL", "postgresql:///azik_test")
# 서버가 1분마다 도는 리포트·알림 확인을 끈다. 테스트가 push.tick을 정해진 시각으로 직접 부른다
os.environ["BACKGROUND_TICK"] = "0"

from types import SimpleNamespace  # noqa: E402
from urllib.parse import unquote  # noqa: E402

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
    """테스트에서는 진짜 AI 대신 정해진 모양으로 번역한다 ("떡갈비" → "en:떡갈비"). '…밥'·김치·깍두기는 기본 반찬. down이면 AI가 응답하지 않는 상황."""
    tr = SimpleNamespace(calls=[], down=False)

    def fake_translate(texts, kind):
        tr.calls.append((list(texts), kind))
        if tr.down:
            raise HTTPException(503, "AI가 잠시 응답하지 않아요.")
        desc = (lambda lang, t: f"{lang} desc:{t}") if kind == "menu" else (lambda lang, t: None)
        return [ai_module.Translation(ko=t, en=f"en:{t}", zh=f"zh:{t}", ja=f"ja:{t}",
                                      desc_en=desc("en", t), desc_zh=desc("zh", t), desc_ja=desc("ja", t),
                                      roman=f"roman:{t}" if kind == "menu" else None,
                                      basic=(t.endswith("밥") or "김치" == t or t == "깍두기") if kind == "menu" else None) for t in texts]

    monkeypatch.setattr(ai_module, "translate", fake_translate)
    return tr


@pytest.fixture(autouse=True)
def sheet(monkeypatch):
    """테스트에서는 진짜 구글 시트 대신 sheet.tabs[탭 이름](2행부터의 줄 목록)을 쓴다. sheet.down이면 연결 실패."""
    sheet = SimpleNamespace(tabs={tab: [] for tab in [*sheets.TABS.values(), sheets.REQUEST_TAB]}, down=False, params=None)

    def reply(data=None):
        if sheet.down:
            raise ConnectionError("시트 연결 실패")
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: data)

    def where(url):
        """"fake/'학생의견'!A2:H" (주소용으로 바꾼 글자) → ("학생의견", "A2:H"). 없는 탭이면 구글처럼 실패"""
        tab, cells = unquote(url.split("/", 1)[1].removesuffix(":append")).split("!", 1)
        if tab.strip("'") not in sheet.tabs:
            raise ValueError(f"없는 탭: {tab}")
        return sheet.tabs[tab.strip("'")], cells

    def get(url, timeout):
        rows, _ = where(url)
        return reply({"values": [list(map(str, r)) for r in rows]})

    def post(url, params, json, timeout):
        r = reply()
        rows, _ = where(url)
        sheet.params = params
        rows += json["values"]
        return r

    def put(url, params, json, timeout):
        # 'H3' → 3행(줄 목록의 두 번째)의 H칸
        r = reply()
        rows, cells = where(url)
        rows[int(cells[1:]) - 2][7:] = json["values"][0]
        return r

    monkeypatch.setattr(sheets, "_session", lambda: (SimpleNamespace(get=get, post=post, put=put), "fake"))
    return sheet
