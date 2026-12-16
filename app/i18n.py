"""다국어: 학생 화면의 한국어 글(메뉴 이름·공지·안내)을 영어·중국어·일본어로 번역해 translations 표에 모아 둔다.

번역은 글이 생길 때(메뉴판 읽기, 메뉴 저장, 공지·품절 올리기) 답을 보낸 뒤 백그라운드로 하고,
한 번 번역한 글은 다시 묻지 않는다. 학생이 볼 때 아직 번역이 없으면 한국어를 그대로 보내고 그때 번역을 건다.
"""
import logging
from typing import Iterable, Literal

from fastapi import HTTPException

from app import ai
from app.db import connect

log = logging.getLogger(__name__)

LANGS = ("en", "zh", "ja")
Lang = Literal["en", "zh", "ja"]
Kind = Literal["menu", "text"]
# 한 번에 묻는 글 수. 메뉴는 설명까지 세 언어라 답이 길어서 작게 나눈다
BATCH = {"menu": 12, "text": 30}

# 지금 번역 중인 글. 같은 글을 여러 요청이 동시에 번역하지 않게 한다 (서버 한 대라 프로세스 안에서만 막는다)
_pending: set[str] = set()


def _clean(texts: Iterable[str | None]) -> set[str]:
    return {t.strip() for t in texts if t and t.strip()}


def ensure(texts: Iterable[str | None], kind: Kind) -> None:
    """아직 번역이 없는 글만 AI로 번역해 저장한다. 백그라운드에서 부르고, AI가 실패해도 다음에 다시 시도하면 되므로 넘어간다."""
    wanted = _clean(texts) - _pending
    if not wanted:
        return
    with connect() as db:
        have = {r["ko"] for r in db.execute("SELECT ko FROM translations WHERE ko = ANY(%s)", (list(wanted),))}
    todo = sorted(wanted - have)
    _pending.update(todo)
    try:
        size = BATCH[kind]
        for start in range(0, len(todo), size):
            chunk = todo[start:start + size]
            try:
                rows = ai.translate(chunk, kind)
            except HTTPException:
                log.warning("번역 실패, 다음에 다시 시도: %d개", len(chunk))
                continue
            with connect() as db:
                for t in rows:
                    db.execute(
                        """INSERT INTO translations (ko, kind, en, zh, ja, desc_en, desc_zh, desc_ja)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (ko) DO NOTHING""",
                        (t.ko, kind, t.en, t.zh, t.ja,
                         *((t.desc_en, t.desc_zh, t.desc_ja) if kind == "menu" else (None, None, None))),
                    )
    finally:
        _pending.difference_update(todo)


class Lookup:
    """한 응답에 쓸 번역을 한 번에 읽어 두고 꺼내 쓴다. 번역이 없는 글은 모아 두었다가 missing()으로 넘긴다."""

    def __init__(self, db, lang: Lang, texts: dict[Kind, Iterable[str | None]]):
        assert lang in LANGS  # 아래 SQL에 칸 이름으로 들어간다
        self.lang = lang
        self.texts = {kind: _clean(ts) for kind, ts in texts.items()}
        every = set().union(*self.texts.values())
        rows = db.execute(f"SELECT ko, {lang} AS name, desc_{lang} AS description FROM translations WHERE ko = ANY(%s)",
                          (list(every),)).fetchall()
        self.found = {r["ko"]: r for r in rows}

    def name(self, ko: str | None) -> str | None:
        r = self.found.get(ko.strip()) if ko else None
        return r["name"] if r else None

    def description(self, ko: str | None) -> str | None:
        r = self.found.get(ko.strip()) if ko else None
        return r["description"] if r else None

    def missing(self) -> dict[Kind, list[str]]:
        return {kind: sorted(ts - self.found.keys()) for kind, ts in self.texts.items() if ts - self.found.keys()}


def cafeteria_texts(db) -> list[str]:
    """식당 정보에 들어 있는 번역할 글: 이름, 위치, 찾아오는 길, 이용 안내, 끼니별 가격·안내."""
    out = []
    for c in db.execute("SELECT id, name, location, directions, info FROM cafeterias"):
        out += [c["name"], c["location"], c["directions"], *(c["info"] or [])]
    for h in db.execute("SELECT price_label, note FROM meal_hours"):
        out += [h["price_label"], h["note"]]
    return out


def translate_all() -> None:
    """지금 DB에 있는 글을 모두 번역해 둔다. 처음 켤 때 한 번 손으로 돌린다: python -m app.i18n"""
    with connect() as db:
        menus = [r["name"] for r in db.execute("SELECT DISTINCT name FROM menu_items")]
        menus += [r["substitute"] for r in db.execute("SELECT DISTINCT substitute FROM sold_outs")]
        texts = [r["corner"] for r in db.execute("SELECT DISTINCT corner FROM menu_items")]
        texts += [r["note"] for r in db.execute("SELECT DISTINCT note FROM meal_notes")]
        texts += [r["content"] for r in db.execute("SELECT DISTINCT content FROM notices WHERE date >= current_date - 7")]
        texts += cafeteria_texts(db)
    menus, texts = _clean(menus), _clean(texts) - _clean(menus)
    print(f"메뉴 {len(menus)}개, 안내 글 {len(texts)}개를 번역합니다 (이미 번역된 것은 건너뜀)")
    ensure(menus, "menu")
    ensure(texts, "text")
    with connect() as db:
        print("번역 표:", db.execute("SELECT count(*) AS n FROM translations").fetchone()["n"], "줄")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    translate_all()
