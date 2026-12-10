from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import gemini


@pytest.fixture(autouse=True)
def ai(monkeypatch):
    """테스트에서는 진짜 제미나이 대신 ai.answer를 돌려준다. None이면 제미나이가 응답하지 않는 상황(503)."""
    ai = SimpleNamespace(answer=None, calls=[])

    def fake_ask(contents, system, schema=None):
        ai.calls.append((contents, system))
        if ai.answer is None:
            raise HTTPException(503, "AI가 잠시 응답하지 않아요.")
        return ai.answer

    monkeypatch.setattr(gemini, "_ask", fake_ask)
    return ai
