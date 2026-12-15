import json
from datetime import datetime

from app import discord


def feedback(**k):
    return {"id": 1, "created_at": datetime(2026, 12, 16, 12), "kind": "cafeteria", "cafeteria": "6호관",
            "meal_type": "lunch", "content": "국이 짜요 @everyone", "source": "web", "status": "pending"} | k


def test_message():
    assert discord.message(feedback()).startswith("**[식당 평가]** 6호관 · 중식\n국이 짜요")
    assert discord.message(feedback(kind="service", cafeteria=None, meal_type=None)).startswith("**[서비스 건의]**\n")
    assert "차단됨" in discord.message(feedback(status="blocked")).split("\n")[0]
    assert "차단됨" not in discord.message(feedback())
    long = discord.message(feedback(content="가" * 5000))
    assert len(long) <= discord.LIMIT and long.endswith("…")


def test_notify(monkeypatch):
    sent = []
    monkeypatch.setattr(discord.urllib.request, "urlopen", lambda req, timeout: sent.append(req) or open(__file__))
    monkeypatch.delenv("DISCORD_FEEDBACK_URL", raising=False)
    discord.notify(feedback())
    assert not sent  # 주소가 없으면 보내지 않는다

    monkeypatch.setenv("DISCORD_FEEDBACK_URL", "https://discord.test/hook")
    monkeypatch.setenv("GOOGLE_SHEET_ID", "sheet123")
    discord.notify(feedback())
    body = json.loads(sent[0].data)
    assert body["allowed_mentions"] == {"parse": []}  # @everyone 이 있어도 아무도 부르지 않는다
    assert "docs.google.com/spreadsheets/d/sheet123" in body["content"]

    def fail(req, timeout):
        raise OSError("down")
    monkeypatch.setattr(discord.urllib.request, "urlopen", fail)
    discord.notify(feedback())  # 실패해도 예외를 내지 않는다
