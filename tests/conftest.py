from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import ai as ai_module, sheets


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
