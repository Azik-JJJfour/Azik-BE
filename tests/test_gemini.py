"""모델 갈아타기. conftest가 _ask를 가짜로 바꾸기 전에(파일을 읽는 때) 진짜 _ask를 잡아 둔다."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import gemini

real_ask = gemini._ask


def use_models(monkeypatch, answers):
    """answers: {모델 이름: 답 글 또는 일으킬 오류}. 적힌 순서가 묻는 순서다. 실제로 물어본 모델 이름 목록을 돌려준다."""
    asked = []

    def generate_content(model, contents, config):
        asked.append(model)
        if isinstance(answers[model], Exception):
            raise answers[model]
        return SimpleNamespace(text=answers[model])

    monkeypatch.setattr(gemini, "MODELS", list(answers))
    monkeypatch.setattr(gemini, "_client", lambda: SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))
    return asked


def test_ask_moves_to_next_model_when_one_fails(monkeypatch):
    asked = use_models(monkeypatch, {"busy": RuntimeError("503 high demand"), "spare": "네"})
    assert real_ask("질문", "규칙") == "네"
    assert asked == ["busy", "spare"]


def test_ask_is_503_when_every_model_fails(monkeypatch):
    asked = use_models(monkeypatch, {"busy": RuntimeError("503 high demand"), "spare": RuntimeError("429 quota")})
    with pytest.raises(HTTPException) as e:
        real_ask("질문", "규칙")
    assert e.value.status_code == 503
    assert asked == ["busy", "spare"]
