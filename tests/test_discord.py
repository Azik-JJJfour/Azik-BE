import json
from datetime import datetime

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from app import discord


def feedback(**k):
    return {"id": 7, "created_at": datetime(2026, 12, 16, 12), "kind": "cafeteria", "cafeteria": "6호관",
            "meal_type": "lunch", "content": "국이 짜요 @everyone", "source": "web", "status": "pending"} | k


RATING = "[간편식 메뉴 평가]\n닭가슴살소세지: 좋아요\n도나쓰: 아쉬워요, 짜요, 기타: 식었어요\n먹고 싶은 메뉴: 치킨덮밥\n한 줄 의견: 맛있어요 @everyone"


def test_embed_rating(monkeypatch):
    monkeypatch.setenv("GOOGLE_SHEET_ID", "sheet123")
    card = discord.embed(feedback(content=RATING, meal_type="simple", cafeteria="1호관"))
    assert card["title"] == "1호관 · 간편식 평가"
    assert card["url"] == "https://docs.google.com/spreadsheets/d/sheet123"  # 긴 링크 대신 제목을 누르면 시트
    assert card["description"] == "👍 닭가슴살소세지\n👎 도나쓰 — 짜요, 기타: 식었어요"
    assert [(x["name"], x["value"]) for x in card["fields"]] == [
        ("먹고 싶은 메뉴", "치킨덮밥"), ("한 줄 의견", "맛있어요 @everyone"), ("상태", "⏳ 대기")]
    assert card["color"] == discord.COLORS["pending"] and card["footer"]["text"] == "#7 · web"


def test_embed_service_and_status():
    card = discord.embed(feedback(kind="service", cafeteria=None, meal_type=None, content="다크모드: 주세요"))
    assert card["title"] == "서비스 건의" and card["description"] == "다크모드: 주세요"  # 건의는 글 그대로
    assert discord.embed(feedback(status="blocked"))["fields"][-1]["value"] == "🚫 차단 (욕설로 자동 차단)"
    done = discord.embed(feedback(status="accepted"), "이슬")  # 버튼으로 처리하면 누가 바꿨는지 남는다
    assert done["fields"][-1]["value"] == "✅ 반영 · 이슬" and done["color"] == discord.COLORS["accepted"]
    assert len(discord.embed(feedback(content="가" * 5000))["description"]) <= 4000


def test_buttons():
    row = discord.buttons(feedback(status="held"))[0]["components"]
    assert [b["custom_id"] for b in row] == ["fb:7:accepted", "fb:7:held", "fb:7:blocked"]
    assert [b["disabled"] for b in row] == [False, True, False]  # 지금 상태 버튼만 막는다


def test_notify(monkeypatch):
    sent = []
    monkeypatch.setattr(discord.urllib.request, "urlopen", lambda req, timeout: sent.append(req) or open(__file__))
    for k in ("DISCORD_FEEDBACK_URL", "DISCORD_BOT_TOKEN", "DISCORD_CHANNEL_ID"):
        monkeypatch.delenv(k, raising=False)
    discord.notify(feedback())
    assert not sent  # 설정이 없으면 보내지 않는다

    # 웹후크만 있으면 버튼 없이 보낸다
    monkeypatch.setenv("DISCORD_FEEDBACK_URL", "https://discord.test/hook")
    discord.notify(feedback())
    body = json.loads(sent[-1].data)
    assert sent[-1].full_url == "https://discord.test/hook" and "components" not in body and body["embeds"]
    assert body["allowed_mentions"] == {"parse": []}  # @everyone 이 있어도 아무도 부르지 않는다

    # 봇 설정이 있으면 봇이 버튼을 달아 보낸다
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")
    monkeypatch.setenv("DISCORD_CHANNEL_ID", "123")
    discord.notify(feedback())
    assert sent[-1].full_url == "https://discord.com/api/v10/channels/123/messages"
    assert sent[-1].get_header("Authorization") == "Bot tok"
    assert json.loads(sent[-1].data)["components"]

    def fail(req, timeout):
        raise OSError("down")
    monkeypatch.setattr(discord.urllib.request, "urlopen", fail)
    discord.notify(feedback())  # 실패해도 예외를 내지 않는다


def test_verify(monkeypatch):
    key = Ed25519PrivateKey.generate()
    monkeypatch.setenv("DISCORD_PUBLIC_KEY", key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex())
    body, ts = b'{"type":1}', "1700000000"
    sig = key.sign(ts.encode() + body).hex()
    assert discord.verify(body, sig, ts)
    assert not discord.verify(b'{"type":2}', sig, ts)  # 내용이 바뀌면 거절
    assert not discord.verify(body, "zz", ts)  # 서명 모양이 틀려도 거절 (예외 없이)
    monkeypatch.delenv("DISCORD_PUBLIC_KEY")
    assert not discord.verify(body, sig, ts)  # 공개 키가 없으면 버튼을 받지 않는다
