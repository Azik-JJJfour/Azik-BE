"""새 의견이 들어오면 디스코드 채널에 알린다. 운영진이 시트를 열어 보지 않아도 바로 알 수 있게.

DISCORD_FEEDBACK_URL(디스코드 채널의 웹후크 주소)이 없으면 보내지 않는다. 보내다 실패해도 의견 저장·시트 기록은 그대로 된다.
"""

import json
import logging
import os
import urllib.request

from app.ai import MEAL_NAMES

log = logging.getLogger(__name__)

LIMIT = 2000  # 디스코드 메시지 한 개의 최대 글자 수


def message(f) -> str:
    """'[식당 평가] 6호관 · 점심' 머리줄 + 내용 (+ 시트 링크)"""
    where = " · ".join(x for x in (f["cafeteria"], MEAL_NAMES.get(f["meal_type"])) if x)
    blocked = " 🚫 욕설로 차단됨" if f["status"] == "blocked" else ""
    head = f"**[{'식당 평가' if f['kind'] == 'cafeteria' else '서비스 건의'}]** {where}".rstrip() + blocked
    sheet = os.environ.get("GOOGLE_SHEET_ID")
    foot = f"\n시트에서 보기: <https://docs.google.com/spreadsheets/d/{sheet}>" if sheet else ""
    body = f["content"]
    room = LIMIT - len(head) - len(foot) - 2
    if len(body) > room:
        body = body[: room - 1] + "…"
    return f"{head}\n{body}{foot}"


def notify(f):
    url = os.environ.get("DISCORD_FEEDBACK_URL")
    if not url or not f:
        return
    payload = {
        "content": message(f),
        # 학생 글에 @everyone, @사람 이름이 있어도 아무도 부르지 않는다
        "allowed_mentions": {"parse": []},
    }
    try:
        req = urllib.request.Request(
            url, json.dumps(payload).encode(), {"Content-Type": "application/json", "User-Agent": "azik-be"}
        )
        urllib.request.urlopen(req, timeout=5).close()
    except Exception:
        log.exception("디스코드 알림 실패")
