"""다국어: 학생 화면의 한국어 글(메뉴 이름·공지·안내)을 영어·중국어·일본어로 번역해 translations 표에 모아 둔다.

번역은 글이 생길 때(메뉴판 읽기, 메뉴 저장, 공지·품절 올리기) 답을 보낸 뒤 백그라운드로 하고,
한 번 번역한 글은 다시 묻지 않는다. 학생이 볼 때 아직 번역이 없으면 한국어를 그대로 보내고 그때 번역을 건다.
"""
import logging
import re
from time import monotonic
from typing import Iterable, Literal

from fastapi import HTTPException

from app import ai
from app.claude import Unusable
from app.db import connect

log = logging.getLogger(__name__)

LANGS = ("en", "zh", "ja")
Lang = Literal["en", "zh", "ja"]
Kind = Literal["menu", "text"]
# 한 번에 묻는 글 수. 메뉴는 설명까지 세 언어라 답이 길어서 작게 나눈다
BATCH = {"menu": 12, "text": 30}

# 지금 번역 중인 글. 같은 글을 여러 요청이 동시에 번역하지 않게 한다 (서버 한 대라 프로세스 안에서만 막는다)
_pending: set[str] = set()

# AI가 답했는데도 빠지거나 덜 채워진 글 → 다시 맡길 시각. 화면을 열 때마다 다시 물으면 볼 때마다 요금이 든다
_retry_at: dict[str, float] = {}
RETRY_S = 600


# 교수회관 고정 메뉴는 식당 메뉴판에 공식 영어·중국어·일본어 이름이 있어 AI 번역 대신 그대로 쓴다.
# 설명은 이름에 적힌 것과 메뉴판 표시(고추 = 매움, 돼지고기 없음)만 썼다. 사진으로 짐작한 고명은 넣지 않는다.
# ko: (en, zh, ja, desc_en, desc_zh, desc_ja, roman). roman은 메뉴판에 적힌 로마자 이름
OFFICIAL: dict[str, tuple[str, str, str, str, str, str, str]] = {
    "돌담아래순두부": (
        "Soft Tofu Stew", "石墙下软豆腐汤", "石垣の下のスンドゥブ",
        "Spicy soft tofu stew.", "辣味嫩豆腐汤。", "ピリ辛のスンドゥブチゲ。",
        "Doldam Arae Sundubu",
    ),
    "제주도새기국밥": (
        "Jeju Pork Soup with Rice", "济州猪肉汤饭", "チェジュ豚肉クッパ",
        "Pork soup with rice.", "猪肉汤饭。", "豚肉スープのクッパ。",
        "Jeju Dosaegi Gukbap",
    ),
    "장인떡만둣국(고기)": (
        "Artisan Rice Cake and Meat Dumpling Soup", "匠人年糕饺子汤（肉）", "職人のトックマンドゥクク（肉）",
        "Soup with rice cakes and meat dumplings.", "年糕肉馅饺子汤。", "餅と肉マンドゥのスープ。",
        "Jangin Tteok-mandutguk (Gogi)",
    ),
    "장인떡만둣국(김치)": (
        "Artisan Rice Cake and Kimchi Dumpling Soup", "匠人年糕饺子汤（泡菜）", "職人のトックマンドゥクク（キムチ）",
        "Spicy soup with rice cakes and kimchi dumplings.", "辣味年糕泡菜饺子汤。", "餅とキムチマンドゥのピリ辛スープ。",
        "Jangin Tteok-mandutguk (Kimchi)",
    ),
    "제주돔베고기국수": (
        "Jeju Pork Noodle Soup", "济州白切肉面", "チェジュドムベ肉(ゆで豚)そうめん",
        "Noodles with sliced boiled pork.", "白切猪肉面。", "ゆで豚のスライスをのせた麺。",
        "Jeju Dombegogi Guksu",
    ),
    "들기름비빔국수": (
        "Noodles with Perilla Oil", "苏子油拌面", "えごま油ビビン麺",
        "Noodles mixed with perilla oil. No pork.", "苏子油拌面，不含猪肉。", "えごま油で和えた麺。豚肉不使用。",
        "Deulgireum Bibimguksu",
    ),
}

# 메뉴 설명·로마자 규칙의 버전. 규칙(ai.TRANSLATE_PROMPT의 설명·로마자)을 바꾸면 올린다.
# 예전 규칙으로 쓴 설명·로마자는 보여 주지 않고, 학생이 볼 때 그것만 다시 쓴다 (번역 이름은 그대로)
# 2: 설명은 이름에 적힌 것만, 3: 로마자는 소리 나는 대로 (백미밥 → Baengmibap)
DESC_V = 3


def guess_lang(text: str) -> Literal["ko", "en", "zh", "ja"] | None:
    """질문 글자로 언어를 짐작한다. 한글이 있으면 한국어, 가나는 일본어, 한자만 있으면 중국어, 로마자면 영어"""
    if re.search(r"[가-힣]", text):
        return "ko"
    if re.search(r"[\u3040-\u30ff]", text):
        return "ja"
    if re.search(r"[\u4e00-\u9fff]", text):
        return "zh"
    if re.search(r"[A-Za-z]", text):
        return "en"
    return None


# 식당 이름은 화면·챗봇 어디서나 같게 보이도록 AI 대신 정해 둔다 (AI가 1호관을 Building 1로 옮겼다)
# ko: (en, zh, ja)
CAFETERIA_NAMES: dict[str, tuple[str, str, str]] = {
    "교수회관": ("Faculty Hall", "教授会馆", "教授会館"),
    "6호관": ("Dorm 6", "6号宿舍楼", "6号館"),
    "1호관": ("Dorm 1", "1号宿舍楼", "1号館"),
    "백두관": ("Baekdu Hall", "白头馆", "白頭館"),
}


def save_official() -> None:
    """메뉴판의 공식 번역과 식당 이름을 넣는다. 서버를 켤 때마다 부르고, 먼저 들어간 AI 번역이 있어도 덮는다"""
    with connect() as db:
        for ko, (en, zh, ja) in CAFETERIA_NAMES.items():
            db.execute(
                """INSERT INTO translations (ko, kind, en, zh, ja) VALUES (%s, 'text', %s, %s, %s)
                   ON CONFLICT (ko) DO UPDATE SET kind = 'text', en = EXCLUDED.en, zh = EXCLUDED.zh, ja = EXCLUDED.ja""",
                (ko, en, zh, ja),
            )
        for ko, (en, zh, ja, d_en, d_zh, d_ja, roman) in OFFICIAL.items():
            db.execute(
                # 교수회관 메뉴는 모두 한 그릇 요리라 기본 반찬이 아니다 (basic = false)
                """INSERT INTO translations (ko, kind, en, zh, ja, desc_en, desc_zh, desc_ja, roman, desc_v, basic)
                   VALUES (%s, 'menu', %s, %s, %s, %s, %s, %s, %s, %s, false)
                   ON CONFLICT (ko) DO UPDATE SET kind = 'menu', en = EXCLUDED.en, zh = EXCLUDED.zh, ja = EXCLUDED.ja,
                     desc_en = EXCLUDED.desc_en, desc_zh = EXCLUDED.desc_zh, desc_ja = EXCLUDED.desc_ja,
                     roman = EXCLUDED.roman, desc_v = EXCLUDED.desc_v, basic = false""",
                (ko, en, zh, ja, d_en, d_zh, d_ja, roman, DESC_V),
            )


def _clean(texts: Iterable[str | None]) -> set[str]:
    return {t.strip() for t in texts if t and t.strip()}


def ensure(texts: Iterable[str | None], kind: Kind) -> None:
    """아직 번역이 없는 글만 AI로 번역해 저장한다. 백그라운드에서 부르고, AI가 실패해도 다음에 다시 시도하면 되므로 넘어간다."""
    wanted = {t for t in _clean(texts) - _pending if _retry_at.get(t, 0) <= monotonic()}
    if not wanted:
        return
    with connect() as db:
        # 메뉴는 로마자, 지금 규칙의 설명, 기본 반찬 여부까지 있어야 다 된 것이다 (모자란 것만 다시 채운다)
        if kind == "menu":
            rows = db.execute("SELECT ko FROM translations WHERE ko = ANY(%s) AND roman IS NOT NULL AND desc_v >= %s AND basic IS NOT NULL",
                              (list(wanted), DESC_V))
        else:
            rows = db.execute("SELECT ko FROM translations WHERE ko = ANY(%s)", (list(wanted),))
        have = {r["ko"] for r in rows}
    todo = sorted(wanted - have)
    _pending.update(todo)
    try:
        size = BATCH[kind]
        for start in range(0, len(todo), size):
            chunk = todo[start:start + size]
            try:
                rows = ai.translate(chunk, kind)
            except Unusable:
                # 답은 받았지만 거절했거나 잘렸다 (요금은 들었다). 화면을 열 때마다 다시 묻지 않게 RETRY_S 뒤에 다시 맡긴다
                log.warning("번역 답을 쓸 수 없음, %d초 뒤 다시 시도: %d개", RETRY_S, len(chunk))
                _retry_at.update(dict.fromkeys(chunk, monotonic() + RETRY_S))
                continue
            except HTTPException:
                log.warning("번역 실패, 다음에 다시 시도: %d개", len(chunk))
                continue
            done = {t.ko for t in rows if kind == "text" or (t.roman is not None and t.basic is not None)}
            _retry_at.update(dict.fromkeys(set(chunk) - done, monotonic() + RETRY_S))
            with connect() as db:
                for t in rows:
                    db.execute(
                        # 이미 있는 줄은 고친 번역일 수 있어서 이름은 그대로 두고, 비어 있는 로마자와 예전 규칙의 설명·로마자,
                        # 비어 있는 기본 반찬 여부만 채운다 (기본 반찬만 비었으면 설명·로마자는 그대로)
                        """INSERT INTO translations (ko, kind, en, zh, ja, desc_en, desc_zh, desc_ja, roman, desc_v, basic)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                           ON CONFLICT (ko) DO UPDATE SET
                             roman = CASE WHEN translations.desc_v < EXCLUDED.desc_v THEN EXCLUDED.roman
                                          ELSE COALESCE(translations.roman, EXCLUDED.roman) END,
                             desc_en = CASE WHEN translations.roman IS NULL OR translations.desc_v < EXCLUDED.desc_v
                                            THEN EXCLUDED.desc_en ELSE translations.desc_en END,
                             desc_zh = CASE WHEN translations.roman IS NULL OR translations.desc_v < EXCLUDED.desc_v
                                            THEN EXCLUDED.desc_zh ELSE translations.desc_zh END,
                             desc_ja = CASE WHEN translations.roman IS NULL OR translations.desc_v < EXCLUDED.desc_v
                                            THEN EXCLUDED.desc_ja ELSE translations.desc_ja END,
                             desc_v = GREATEST(translations.desc_v, EXCLUDED.desc_v),
                             basic = COALESCE(translations.basic, EXCLUDED.basic)
                           WHERE EXCLUDED.kind = 'menu'
                             AND (translations.roman IS NULL OR translations.desc_v < EXCLUDED.desc_v OR translations.basic IS NULL)""",
                        (t.ko, kind, t.en, t.zh, t.ja,
                         *((t.desc_en, t.desc_zh, t.desc_ja, t.roman, DESC_V, t.basic) if kind == "menu" else (None, None, None, None, 1, None))),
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
        rows = db.execute(f"SELECT ko, {lang} AS name, desc_{lang} AS description, roman, desc_v, basic FROM translations WHERE ko = ANY(%s)",
                          (list(every),)).fetchall()
        self.found = {r["ko"]: r for r in rows}

    def name(self, ko: str | None) -> str | None:
        r = self.found.get(ko.strip()) if ko else None
        return r["name"] if r else None

    def description(self, ko: str | None) -> str | None:
        r = self.found.get(ko.strip()) if ko else None
        return r["description"] if r and r["desc_v"] >= DESC_V else None  # 예전 규칙의 설명은 다시 쓸 때까지 숨긴다

    def roman(self, ko: str | None) -> str | None:
        r = self.found.get(ko.strip()) if ko else None
        return r["roman"] if r and r["desc_v"] >= DESC_V else None  # 예전 규칙의 로마자도 다시 쓸 때까지 숨긴다

    def _stale(self, ko: str) -> bool:
        r = self.found[ko]
        return r["roman"] is None or r["desc_v"] < DESC_V or r["basic"] is None

    def missing(self) -> dict[Kind, list[str]]:
        """번역이 없는 글. 메뉴는 로마자·기본 반찬 여부가 비었거나 설명이 예전 규칙이어도 다시 맡긴다 (ensure가 그것만 채운다)"""
        out = {}
        for kind, ts in self.texts.items():
            gone = {t for t in ts if t not in self.found or (kind == "menu" and self._stale(t))}
            if gone:
                out[kind] = sorted(gone)
        return out


def basics(db, names: Iterable[str | None]) -> tuple[dict[str, bool], list[str]]:
    """메뉴 이름별 기본 반찬 여부(언어와 상관없이 학생 화면이 쓴다)와, 아직 정하지 않아 AI에 맡길 이름"""
    wanted = _clean(names)
    rows = db.execute("SELECT ko, basic FROM translations WHERE ko = ANY(%s) AND basic IS NOT NULL", (list(wanted),)).fetchall()
    found = {r["ko"]: r["basic"] for r in rows}
    return found, sorted(wanted - found.keys())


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
