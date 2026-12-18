"""클로드 호출과 AI 고르기. 진짜 클로드 대신 가짜 클라이언트를 쓴다."""
from types import SimpleNamespace

import anthropic
import pydantic
import pytest
from fastapi import HTTPException

from app import ai, claude


def use_claude(monkeypatch, reply):
    """reply: 돌려줄 응답 또는 일으킬 오류. 클로드에 보낸 요청(키워드 인자)을 모아 돌려준다."""
    sent = []

    def parse(**kwargs):
        sent.append(kwargs)
        if isinstance(reply, Exception):
            raise reply
        return reply

    messages = SimpleNamespace(parse=parse)
    client = SimpleNamespace(with_options=lambda **_: SimpleNamespace(beta=SimpleNamespace(messages=messages)))
    monkeypatch.setattr(claude, "_client", lambda: client)
    return sent


def answer(text=None, parsed=None, stop_reason="end_turn"):
    return SimpleNamespace(stop_reason=stop_reason, parsed_output=parsed,
                           content=[SimpleNamespace(type="text", text=text or "")])


def test_claude_returns_text_from_light_model(monkeypatch):
    sent = use_claude(monkeypatch, answer(" 네 "))
    assert claude.ask("질문", "규칙") == "네"
    assert sent[0]["system"] == "규칙" and sent[0]["model"] == claude.LIGHT_MODEL
    assert sent[0]["output_config"] == {"effort": claude.EFFORT}
    assert "output_format" not in sent[0] and "fallbacks" not in sent[0]  # 하이쿠는 서버 대체 모델이 없다


def test_claude_returns_parsed_schema(monkeypatch):
    verdict = ai._Verdict(abusive=True)
    sent = use_claude(monkeypatch, answer(parsed=verdict))
    assert claude.ask("의견", "규칙", ai._Verdict) is verdict
    assert sent[0]["output_format"] is ai._Verdict


def test_claude_sends_images_as_blocks(monkeypatch):
    sent = use_claude(monkeypatch, answer("메뉴"))
    claude.ask([(b"not-an-image", "image/png")], "규칙", long=True)
    blocks = sent[0]["messages"][0]["content"]
    assert blocks[0]["type"] == "image" and blocks[0]["source"]["media_type"] == "image/png"
    assert blocks[-1]["type"] == "text"
    assert sent[0]["model"] == claude.LONG_MODEL and sent[0]["output_config"] == {"effort": claude.LONG_EFFORT}
    assert sent[0]["fallbacks"] == "default"


def unreadable(text):
    """SDK의 messages.parse는 답을 받자마자 schema로 읽는다. 거절 문장이나 max_tokens로 잘린 JSON이면 그 자리에서 이 오류를 낸다"""
    try:
        ai._Verdict.model_validate_json(text)
    except pydantic.ValidationError as e:
        return e


@pytest.mark.parametrize("reply, answered", [
    (answer(stop_reason="refusal"), True),
    (answer(""), True),
    (unreadable('{"abus'), True),  # max_tokens로 잘린 JSON
    (unreadable("죄송하지만 이 요청은 도와드릴 수 없어요."), True),  # 거절
    (anthropic.APIConnectionError(request=None), False),
])
def test_claude_is_503_when_no_usable_answer(monkeypatch, reply, answered):
    use_claude(monkeypatch, reply)
    with pytest.raises(HTTPException) as e:
        claude.ask("질문", "규칙")
    assert e.value.status_code == 503
    # 답은 받았는데 못 쓴 것(요금이 든다)과 닿지 않은 것을 나눈다. 번역은 앞의 것을 볼 때마다 다시 묻지 않는다
    assert isinstance(e.value, claude.Unusable) == answered


def test_ai_asks_the_chosen_provider(monkeypatch):
    asked = []
    monkeypatch.setattr(ai, "PROVIDERS", {"claude": lambda *a, **k: asked.append("claude") or "c",
                                           "gemini": lambda *a, **k: asked.append("gemini") or "g"})
    for name in ("claude", "gemini"):
        monkeypatch.setattr(ai, "PROVIDER", name)
        assert real_ask("질문", "규칙") == name[0]
    assert asked == ["claude", "gemini"]


real_ask = ai._ask  # conftest가 _ask를 가짜로 바꾸기 전에(파일을 읽는 때) 진짜를 잡아 둔다
