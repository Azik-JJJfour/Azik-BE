"""제미나이 호출. 열쇠는 GEMINI_API_KEY 환경변수에서 SDK가 알아서 읽는다. 무엇을 물을지는 app/ai.py에 있다."""
import logging
import os
from functools import cache

from fastapi import HTTPException
from google import genai
from google.genai import types

# 쉼표로 여러 개를 적으면 앞에서부터 묻는다. 앞 모델이 붐비거나 한도가 차면 다음 모델로 넘어간다 (한도는 모델마다 따로다)
MODELS = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash,gemini-3.6-flash,gemini-3.8-flash,gemini-3.5-flash-lite").replace(" ", "").split(",")
TIMEOUT_MS = 20_000
log = logging.getLogger(__name__)

# 한 주치 식단표는 옮겨 적을 글이 많아 챗봇보다 오래 기다린다.
# 생각을 줄여도(low) 정확도는 같고 시간은 절반(33초 → 16초)이었다. GEMINI_MODEL을 바꿀 때는 적은 모델 모두가 이 설정을 받는지 확인한다
LONG_OPTIONS = {
    "http_options": types.HttpOptions(timeout=90_000),
    "thinking_config": types.ThinkingConfig(thinking_level="low"),
}


@cache
def _client():
    return genai.Client(http_options=types.HttpOptions(timeout=TIMEOUT_MS))


def ask(contents: str | list[tuple[bytes, str]], system: str, schema=None, *, long: bool = False):
    """제미나이에 묻고 답을 돌려준다. contents는 글 또는 사진 [(내용, 종류)]. schema를 주면 그 모양으로 읽은 값을, 아니면 글을 돌려준다.
    long은 메뉴판 읽기처럼 오래 걸리는 일. MODELS 순서대로 묻다가 처음 받은 답을 돌려주고, 모두 실패하면 503."""
    if not isinstance(contents, str):
        contents = [types.Part.from_bytes(data=d, mime_type=t) for d, t in contents]
    config = types.GenerateContentConfig(system_instruction=system, **(LONG_OPTIONS if long else {}))
    if schema:
        config.response_mime_type, config.response_schema = "application/json", schema
    # ponytail: 앞 모델이 답 없이 시간을 다 쓰면 그만큼 더 기다린다 (최악: 제한 시간 × 모델 수). 길게 느껴지면 TIMEOUT_MS를 줄인다
    for model in MODELS:
        try:
            r = _client().models.generate_content(model=model, contents=contents, config=config)
            out = r.parsed if schema else r.text.strip()
        except Exception as e:
            log.warning("제미나이 %s 실패, 다음 모델로 넘어감: %s", model, e)
            continue
        if out is not None and out != "":
            return out
        log.warning("제미나이 %s가 빈 답을 줌, 다음 모델로 넘어감", model)
    raise HTTPException(503, "AI가 잠시 응답하지 않아요. 조금 뒤에 다시 해 주세요.")
