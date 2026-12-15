import json
from datetime import datetime

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from app import discord


def feedback(**k):
    return {"id": 7, "created_at": datetime(2026, 12, 16, 12), "kind": "cafeteria", "cafeteria": "6호관",
            "meal_type": "lunch", "content": "국이 짜요 @everyone", "source": "web", "status": "pending"} | k


def test_message():
    assert discord.message(feedback()).startswith("**[식당 평가]** 6호관 · 중식\n국이 짜요")
    assert "상태: ⏳ 대기" in discord.message(feedback())
    assert discord.message(feedback(kind="service", cafeteria=None, meal_type=None)).startswith("**[서비스 건의]**\n")
    assert "차단됨" in discord.message(feedback(status="blocked")).split("\n")[0]
    # 버튼으로 처리하면 상태 줄에 누가 바꿨는지 남는다
    assert "상태: ✅ 반영 · 이슬" in discord.message(feedback(status="accepted"), "이슬")
    long = discord.message(feedback(content="가" * 5000))
    assert len(long) <= discord.LIMIT and "…" in long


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
    assert sent[-1].full_url == "https://discord.test/hook" and "components" not in body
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
