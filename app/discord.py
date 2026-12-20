"""새 의견을 디스코드 채널에 알리고, 메시지의 버튼(반영·보류·차단)으로 바로 처리하게 한다. 운영진이 시트를 열지 않아도 된다.
식당(사장님) 요청도 같은 채널에 '🏪 6호관 요청' 카드로 올리고, 버튼(접수·처리 중·완료)으로 처리한다.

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
MARKS = {"pending": "⏳ 대기", "accepted": "✅ 반영", "held": "⏸️ 보류", "blocked": "🚫 차단", "replaced": "✏️ 학생이 고침"}


COLORS = {"pending": 0xF5A623, "accepted": 0x2EA043, "held": 0x8B949E, "blocked": 0xDA3633, "replaced": 0x8B949E}  # 카드 왼쪽 띠 색

# 식당 요청 카드의 버튼과 상태 표시
REQUEST_BUTTONS = [("open", "접수", 2), ("doing", "처리 중", 1), ("done", "완료", 3)]
REQUEST_MARKS = {"open": "📥 접수", "doing": "🔧 처리 중", "done": "✅ 완료"}
REQUEST_COLORS = {"open": 0xF5A623, "doing": 0x3B82F6, "done": 0x2EA043}
# 식당 평가 글의 한 줄: '메뉴 이름: 좋아요' / '메뉴 이름: 아쉬워요, 짜요, 기타: 너무 식음'
VOTE = re.compile(r"^(.+?): (좋아요|아쉬워요)(?:, (.+))?$")
EXTRA = ("먹고 싶은 메뉴", "한 줄 의견")


def _cut(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def embed(f, by: str | None = None) -> dict:
    """의견 한 건을 디스코드 카드(embed)로: 제목(시트 링크) · 메뉴별 👍/👎 · 먹고 싶은 메뉴 · 한 줄 의견 · 상태"""
    where = " · ".join(x for x in (f["cafeteria"], meal_name(f["meal_type"], f.get("meal_types"))) if x)
    title = f"{where} 평가" if f["kind"] == "cafeteria" and where else "서비스 건의"
    lines, fields = [], []
    for line in f["content"].splitlines():
        key = next((k for k in EXTRA if line.startswith(f"{k}: ")), None)
        vote = VOTE.match(line) if f["kind"] == "cafeteria" else None
        if key:
            fields.append({"name": key, "value": _cut(line[len(key) + 2:], 1000), "inline": False})
        elif f["kind"] == "cafeteria" and line.startswith("[") and line.endswith("메뉴 평가]"):
            continue  # 제목에 이미 있다
        elif vote:
            name, verdict, why = vote.groups()
            lines.append(f"👍 {name}" if verdict == "좋아요" else f"👎 {name}" + (f" — {why}" if why else ""))
        else:
            lines.append(line)
    status = MARKS[f["status"]] + (f" · {by}" if by else " (욕설로 자동 차단)" if f["status"] == "blocked" else "")
    card = {
        "title": title,
        "description": _cut("\n".join(lines), 4000) or "(내용 없음)",
        "color": COLORS[f["status"]],
        "fields": [*fields, {"name": "상태", "value": status, "inline": False}],
        "footer": {"text": f"#{f['id']} · {f['source']}"},
        "timestamp": f["created_at"].isoformat(),
    }
    if sheet := os.environ.get("GOOGLE_SHEET_ID"):
        card["url"] = f"https://docs.google.com/spreadsheets/d/{sheet}"  # 제목을 누르면 시트가 열린다
    return card


def buttons(f, prefix="fb", choices=BUTTONS):
    """지금 상태 버튼은 눌린 것처럼 막아 둔다. 다른 버튼으로 언제든 다시 바꿀 수 있다"""
    return [{"type": 1, "components": [
        {"type": 2, "style": style, "label": label, "custom_id": f"{prefix}:{f['id']}:{status}", "disabled": f["status"] == status}
        for status, label, style in choices
    ]}]


def request_embed(r, by: str | None = None) -> dict:
    """식당 요청 한 건을 디스코드 카드로: '🏪 6호관 요청 · 오류' · 내용 · 상태"""
    card = {
        "title": f"🏪 {r['cafeteria']} 요청 · {sheets.REQUEST_KINDS[r['kind']]}",
        "description": _cut(r["content"], 4000),
        "color": REQUEST_COLORS[r["status"]],
        "fields": [{"name": "상태", "value": REQUEST_MARKS[r["status"]] + (f" · {by}" if by else ""), "inline": False}],
        "footer": {"text": f"요청 #{r['id']} · 식당웹"},
        "timestamp": r["created_at"].isoformat(),
    }
    if sheet := os.environ.get("GOOGLE_SHEET_ID"):
        card["url"] = f"https://docs.google.com/spreadsheets/d/{sheet}"
    return card


def request_buttons(r):
    return buttons(r, "rq", REQUEST_BUTTONS)


def _post(url, payload, headers=None):
    req = urllib.request.Request(url, json.dumps(payload).encode(), {"Content-Type": "application/json", "User-Agent": AGENT, **(headers or {})})
    urllib.request.urlopen(req, timeout=5).close()


def notify(f):
    if f:
        _send(embed(f), buttons(f))


def notify_request(r):
    """식당 요청을 학생 의견과 같은 채널에 알린다"""
    if r:
        _send(request_embed(r), request_buttons(r))


def _send(card, components):
    # 글에 @everyone, @사람 이름이 있어도 아무도 부르지 않는다
    payload = {"embeds": [card], "allowed_mentions": {"parse": []}}
    token, channel, hook = (os.environ.get(k) for k in ("DISCORD_BOT_TOKEN", "DISCORD_CHANNEL_ID", "DISCORD_FEEDBACK_URL"))
    try:
        if token and channel:
            _post(f"{API}/channels/{channel}/messages", payload | {"components": components}, {"Authorization": f"Bot {token}"})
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
    prefix, fid, status = (custom.split(":") + ["", "", ""])[:3]
    marks = {"fb": MARKS, "rq": REQUEST_MARKS}.get(prefix)  # fb: 학생 의견, rq: 식당 요청
    if data["type"] != 3 or not marks or not fid.isdigit() or status not in marks:
        return {"type": 4, "data": {"content": "알 수 없는 버튼이에요.", "flags": 64}}
    user = (data.get("member") or {}).get("user") or data.get("user") or {}
    by = user.get("global_name") or user.get("username") or "누군가"
    if prefix == "rq":
        db.execute("UPDATE owner_requests SET status = %s, handled_at = now(), sheet_stale = true WHERE id = %s", (status, int(fid)))
        r = db.execute(f"{sheets.REQUEST_ROW_SQL} WHERE r.id = %s", (int(fid),)).fetchone()
        if not r:
            return {"type": 4, "data": {"content": "없는 요청이에요.", "flags": 64}}
        tasks.add_task(sheets.set_request_status, r["id"], status)
        return {"type": 7, "data": {"content": "", "embeds": [request_embed(r, by)], "components": request_buttons(r), "allowed_mentions": {"parse": []}}}
    # sheet_stale: 시트에 쓰기 전까지 시트 동기화가 이 상태를 시트의 옛 값으로 되돌리지 않게 한다
    db.execute("UPDATE feedbacks SET status = %s, reviewed_at = now(), sheet_stale = true WHERE id = %s", (status, int(fid)))
    f = db.execute(f"{sheets.ROW_SQL} WHERE f.id = %s", (int(fid),)).fetchone()
    if not f:
        return {"type": 4, "data": {"content": "없는 의견이에요.", "flags": 64}}
    # 시트도 같이 바꾼다. 디스코드는 3초 안에 답을 받아야 해서 답한 뒤에 쓰고, 실패하면 다음 동기화 때 다시 쓴다
    tasks.add_task(sheets.set_status, f["id"], status, f["kind"])
    # 7: 버튼이 달린 그 메시지를 고친다
    # content 는 비운다 (카드 이전의 글자 알림도 카드로 바뀐다)
    return {"type": 7, "data": {"content": "", "embeds": [embed(f, by)], "components": buttons(f), "allowed_mentions": {"parse": []}}}
