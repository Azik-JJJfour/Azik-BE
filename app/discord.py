"""새 의견을 디스코드 채널에 알리고, 메시지의 버튼(반영·보류·차단)으로 바로 처리하게 한다. 운영진이 시트를 열지 않아도 된다.

- 봇으로 보낸다: DISCORD_BOT_TOKEN, DISCORD_CHANNEL_ID 가 있으면 버튼을 단 메시지를 봇이 올린다.
- 버튼을 누르면 디스코드가 /api/discord/interactions 로 알려 준다. DISCORD_PUBLIC_KEY 로 디스코드가 보낸 요청인지 서명을 확인한다.
- 봇 설정이 없고 DISCORD_FEEDBACK_URL(웹후크)만 있으면 버튼 없이 알림만 보낸다. 둘 다 없으면 보내지 않는다.
보내다 실패해도 의견 저장·시트 기록은 그대로 된다.
"""

import json
import logging
import os
import re
import urllib.request

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from app import sheets
from app.ai import meal_name
from app.db import DB

log = logging.getLogger(__name__)
router = APIRouter()

API = "https://discord.com/api/v10"
# 디스코드 API는 봇 요청에 이 모양의 User-Agent 를 요구한다
AGENT = "DiscordBot (https://github.com/Azik-JJJfour/Azik-BE, 1.0)"

# 버튼: (상태, 글자, 디스코드 버튼 색 3=초록 2=회색 4=빨강)
BUTTONS = [("accepted", "반영", 3), ("held", "보류", 2), ("blocked", "차단", 4)]
MARKS = {"pending": "⏳ 대기", "accepted": "✅ 반영", "held": "⏸️ 보류", "blocked": "🚫 차단"}


def message(f, by: str | None = None) -> str:
    """'[식당 평가] 6호관 · 중식' 머리줄 + 내용 + 상태 줄 (+ 시트 링크)"""
    where = " · ".join(x for x in (f["cafeteria"], meal_name(f["meal_type"], f.get("meal_types"))) if x)
    blocked = " 🚫 욕설로 차단됨" if f["status"] == "blocked" and not by else ""
    head = f"**[{'식당 평가' if f['kind'] == 'cafeteria' else '서비스 건의'}]** {where}".rstrip() + blocked
    sheet = os.environ.get("GOOGLE_SHEET_ID")
    foot = f"\n상태: {MARKS[f['status']]}" + (f" · {by}" if by else "")
    if sheet:
        foot += f"\n시트에서 보기: <https://docs.google.com/spreadsheets/d/{sheet}>"
    body = f["content"]
    room = LIMIT - len(head) - len(foot) - 2
    if len(body) > room:
        body = body[: room - 1] + "…"
    return f"{head}\n{body}{foot}"


def buttons(f):
    """지금 상태 버튼은 눌린 것처럼 막아 둔다. 다른 버튼으로 언제든 다시 바꿀 수 있다"""
    return [{"type": 1, "components": [
        {"type": 2, "style": style, "label": label, "custom_id": f"fb:{f['id']}:{status}", "disabled": f["status"] == status}
        for status, label, style in BUTTONS
    ]}]


def _post(url, payload, headers=None):
    req = urllib.request.Request(url, json.dumps(payload).encode(), {"Content-Type": "application/json", "User-Agent": AGENT, **(headers or {})})
    urllib.request.urlopen(req, timeout=5).close()


def notify(f):
    if not f:
        return
    # 학생 글에 @everyone, @사람 이름이 있어도 아무도 부르지 않는다
    payload = {"embeds": [embed(f)], "allowed_mentions": {"parse": []}}
    token, channel, hook = (os.environ.get(k) for k in ("DISCORD_BOT_TOKEN", "DISCORD_CHANNEL_ID", "DISCORD_FEEDBACK_URL"))
    try:
        if token and channel:
            _post(f"{API}/channels/{channel}/messages", payload | {"components": buttons(f)}, {"Authorization": f"Bot {token}"})
        elif hook:
            _post(hook, payload)
    except Exception:
        log.exception("디스코드 알림 실패")


def verify(body: bytes, signature: str, timestamp: str) -> bool:
    """디스코드가 보낸 요청인지 확인한다 (Ed25519 서명)"""
    key = os.environ.get("DISCORD_PUBLIC_KEY")
    if not (key and signature and timestamp):
        return False
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(key)).verify(bytes.fromhex(signature), timestamp.encode() + body)
        return True
    except (InvalidSignature, ValueError):
        return False


@router.post("/api/discord/interactions")
async def interactions(request: Request, tasks: BackgroundTasks, db=DB):
    body = await request.body()
    if not verify(body, request.headers.get("X-Signature-Ed25519", ""), request.headers.get("X-Signature-Timestamp", "")):
        raise HTTPException(401, "invalid request signature")
    data = json.loads(body)
    if data["type"] == 1:  # 디스코드가 주소를 확인할 때 보내는 PING
        return {"type": 1}
    custom = data.get("data", {}).get("custom_id", "")
    _, fid, status = (custom.split(":") + ["", "", ""])[:3]
    if data["type"] != 3 or not custom.startswith("fb:") or not fid.isdigit() or status not in MARKS:
        return {"type": 4, "data": {"content": "알 수 없는 버튼이에요.", "flags": 64}}
    db.execute("UPDATE feedbacks SET status = %s, reviewed_at = now() WHERE id = %s", (status, int(fid)))
    f = db.execute(f"{sheets.ROW_SQL} WHERE f.id = %s", (int(fid),)).fetchone()
    if not f:
        return {"type": 4, "data": {"content": "없는 의견이에요.", "flags": 64}}
    # 시트는 식당 화면을 열 때 DB로 옮겨지는 원본이라 같이 바꾼다 (안 바꾸면 다음 동기화 때 되돌아간다). 디스코드는 3초 안에 답을 받아야 해서 답한 뒤에 쓴다
    tasks.add_task(sheets.set_status, f["id"], status)
    user = (data.get("member") or {}).get("user") or data.get("user") or {}
    by = user.get("global_name") or user.get("username") or "누군가"
    # 7: 버튼이 달린 그 메시지를 고친다
    # content 는 비운다 (카드 이전의 글자 알림도 카드로 바뀐다)
    return {"type": 7, "data": {"content": "", "embeds": [embed(f, by)], "components": buttons(f), "allowed_mentions": {"parse": []}}}
