"""클로드 호출. 열쇠는 CLAUDE_API_KEY 환경변수에서 읽는다. 무엇을 물을지는 app/ai.py에 있다."""
import base64
import logging
import os
from functools import cache

import anthropic
import pydantic
from fastapi import HTTPException

from app import photos

# 비용을 줄이려고 일마다 모델을 나눈다.
# 메뉴판 읽기(long)는 가끔 하지만 틀리면 학생 화면이 틀리므로 큰 모델로 충분히 생각하게 하고,
# 챗봇·의견 필터는 학생이 쓸 때마다 불리므로 가벼운 모델로 짧게 답하게 한다
LONG_MODEL = os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")
LIGHT_MODEL = os.environ.get("CLAUDE_LIGHT_MODEL", "claude-haiku-5-5")
EFFORT, LONG_EFFORT = "low", "high"
TIMEOUT_S = 20
LONG_TIMEOUT_S = 120  # 한 주치 식단표는 옮겨 적을 글이 많아 오래 걸린다
# 큰 모델이 거절(refusal)하면 서버가 같은 요청을 알맞은 다른 클로드 모델로 다시 묻는다 (하이쿠는 이 기능이 없다)
FALLBACK = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
log = logging.getLogger(__name__)
BUSY = "AI가 잠시 응답하지 않아요. 조금 뒤에 다시 해 주세요."


class Unusable(HTTPException):
    """클로드가 답은 했지만 쓸 수 없는 답(거절, max_tokens로 잘림, 빈 답)이라 503. 닿지 않은 것과 달리 요금이 든다"""

    def __init__(self):
        super().__init__(503, BUSY)


@cache
def _client():
    return anthropic.Anthropic(api_key=os.environ.get("CLAUDE_API_KEY"), timeout=TIMEOUT_S, max_retries=1)


def _content(contents: str | list[tuple[bytes, str]]):
    if isinstance(contents, str):
        return contents
    blocks = []
    for data, content_type in contents:
        # 클로드는 사진 한 장에 5MB까지 받고, 긴 변이 1568px보다 크면 어차피 줄여서 본다
        data, _, content_type = photos.shrink(data, content_type.split("/")[-1], content_type)
        blocks.append({"type": "image", "source": {"type": "base64", "media_type": content_type,
                                                   "data": base64.standard_b64encode(data).decode()}})
    return blocks + [{"type": "text", "text": "이 메뉴판을 옮겨 줘."}]


def ask(contents: str | list[tuple[bytes, str]], system: str, schema=None, *, long: bool = False):
    """클로드에 묻고 답을 돌려준다. contents는 글 또는 사진 [(내용, 종류)]. schema(pydantic)를 주면 그 모양으로 읽은 값을, 아니면 글을 돌려준다.
    long은 메뉴판 읽기처럼 오래 걸리는 일. 닿지 않으면 503, 답을 쓸 수 없으면(거절·잘림) Unusable(503)."""
    model = LONG_MODEL if long else LIGHT_MODEL
    options = {"output_format": schema} if schema else {}
    if model.startswith(("claude-opus", "claude-fable", "claude-sonnet")):
        options |= FALLBACK
    try:
        r = _client().with_options(timeout=LONG_TIMEOUT_S if long else TIMEOUT_S).beta.messages.parse(
            model=model,
            max_tokens=16000 if long else 4000,
            system=system,
            messages=[{"role": "user", "content": _content(contents)}],
            output_config={"effort": LONG_EFFORT if long else EFFORT},
            **options,
        )
    except anthropic.APIError as e:
        log.warning("클로드 %s 실패: %s", model, e)
        raise HTTPException(503, BUSY)
    except pydantic.ValidationError:
        # parse는 답을 받자마자 schema로 읽어서, 거절 문장이나 max_tokens로 잘린 JSON이면 아래 stop_reason을 보기 전에 여기로 온다
        log.warning("클로드 %s의 답을 schema로 읽지 못함 (거절했거나 답이 잘림)", model)
        raise Unusable()
    if r.stop_reason in ("refusal", "max_tokens"):
        log.warning("클로드 %s가 끝까지 답하지 않음: %s", model, r.stop_reason)
    elif schema and r.parsed_output is not None:
        return r.parsed_output
    elif not schema:
        text = "".join(b.text for b in r.content if b.type == "text").strip()
        if text:
            return text
    raise Unusable()
