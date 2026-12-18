"""식당 4곳과 고정 메뉴를 넣고, 새로 만든 식당의 링크(slug)와 PIN을 화면에 출력한다.

    python -m app.seed

PIN은 암호화해서 저장하므로 출력된 값을 잃어버리면 다시 볼 수 없다. 꼭 따로 적어둘 것.
이미 있는 식당(이름이 같은 식당)은 다시 만들지 않고 PIN도 그대로 두며, 위치·운영 시간·메뉴 코너만 아래 값으로 맞춘다.
없는 식당(나중에 더한 백두관 등)만 새로 만들어 그 식당의 링크와 PIN만 출력한다.
그래서 이 값들을 고치거나 식당을 더한 뒤 운영 서버에서 다시 실행해도 된다.
"""
import secrets
from datetime import date

import bcrypt

from app.db import connect, init_schema

CAFETERIAS = [
    # name, menu_fixed, meal_types, close_time, open_weekdays
    ("교수회관", True, ["lunch"], "15:00", [1, 2, 3, 4, 5]),
    ("6호관", False, ["simple", "breakfast", "lunch", "dinner"], "19:00", [1, 2, 3, 4, 5, 6, 7]),
    ("1호관", False, ["simple", "breakfast", "lunch", "dinner"], "19:00", [1, 2, 3, 4, 5, 6, 7]),
    # 점심이 정식(lunch)·일품(lunch2) 둘이고 조식이 없다. 금요일은 일품·석식을 하지 않는다 (MEAL_HOURS)
    ("백두관", False, ["lunch", "lunch2", "dinner"], "18:30", [1, 2, 3, 4, 5]),
]

FIXED_MENUS = {
    "교수회관": {
        "lunch": ["돌담아래순두부", "제주도새기국밥", "장인떡만둣국(고기)", "장인떡만둣국(김치)",
                  "제주돔베고기국수", "들기름비빔국수"],
    },
}  # 1호관 상시 메뉴(이벤트 식사)는 넣지 않는다. 1호관은 식당이 올리는 정식만 보여주기로 했다

# 출처: 제주대 홈페이지 학생식당 안내 (2026-12-10 확인). 위치는 팀에서 정한 표기
# 위치는 건물만 짧게 (식당 화면 맨 위). 층은 처음 가는 사람에게만 필요해서 찾아오는 길에 적는다
LOCATIONS = {"교수회관": "교수회관", "6호관": "학생생활관 6호관", "1호관": "학생생활관 1호관", "백두관": "학생회관"}
# 찾아오는 길 (식당 안내문 그대로, 2026-12-16 팀 확인). 학생 식당 화면과 챗봇이 쓴다. 없으면 생략
DIRECTIONS = {
    "6호관": "F동 지하 1층 (6호관 CU 편의점 오른쪽 건물 안쪽 계단 또는 관리사무소 서쪽 바깥 계단)",
    "1호관": "지하 1층, GS25 편의점 안쪽",
    "백두관": "1층",
}
# 이용 안내 (식당 안내문을 줄여 옮김, 2026-12-16 팀 확인). 학생 식당 화면의 '이용 안내'와 챗봇이 쓴다.
# 찾아오는 길·이용 안내는 짧은 명사형으로 끝낸다 ("GS25 편의점 안쪽", "공휴일 휴무")
INFO = {
    "교수회관": [
        "외부인 이용 가능",
        "키오스크 카드 결제만 가능, 현금은 식당 문의",
        "구좌당근비빔밥, 감귤비빔국수, 돌담흑짜장덮밥 잠시 중단",
    ],
    "6호관": [
        "천원의 아침밥은 재학생만 이용 가능",
        "이달의 메뉴 6,500원",
        "학내 구성원과 외부인 모두 이용 가능",
        "키오스크에서 식권 구매 후 이용 (카드 결제)",
        "문의: 아이비푸드 064-722-9632",
    ],
    "1호관": [
        "공휴일 휴무, 아침은 토요일도 휴무",
        "셰프가 직접 요리하는 푸드코트",
        "학내 구성원과 외부인 모두 이용 가능",
        "키오스크 주문, 현금과 카드 모두 가능",
        "문의: 쉐프스키스 070-8900-0900, 010-6363-2028",
    ],
    "백두관": [
        "외부인 이용 가능",
        "키오스크 카드 결제만 가능, 현금은 생협 사무실에서 결제 후 이용",
        "재료 수급 등의 사정으로 메뉴 변경 가능",
        "방학 중 일품과 석식 코너 미운영",
    ],
}

WEEKDAYS, EVERYDAY = [1, 2, 3, 4, 5], [1, 2, 3, 4, 5, 6, 7]
MEAL_HOURS = {
    # meal_type, weekdays, open, close, price_label, note (시간 옆 안내, 없으면 생략)
    "교수회관": [("lunch", WEEKDAYS, "10:30", "15:00", "8,000원 (잇츠미 조합원 7,000원)")],
    "6호관": [
        ("simple", [1, 2, 3, 4, 5, 6], "07:30", "09:30", "1,000원 (재학생)"),
        ("breakfast", [1, 2, 3, 4, 5, 6], "07:30", "09:30", "6,000원"),
        ("lunch", WEEKDAYS, "11:40", "13:30", "6,000원"),
        ("lunch", [6, 7], "11:40", "13:00", "6,000원"),
        ("dinner", EVERYDAY, "17:00", "19:00", "6,000원"),
    ],
    "1호관": [
        # 천원의아침밥 간편식(Take out). 메뉴판에 시간·가격이 따로 없어 조식과 같게 둔다
        ("simple", [1, 2, 3, 4, 5, 7], "07:30", "09:30", "1,000원"),
        ("breakfast", [1, 2, 3, 4, 5, 7], "07:30", "09:30", "1,000원"),
        ("lunch", EVERYDAY, "11:00", "14:00", "6,000원"),
        ("dinner", EVERYDAY, "17:00", "19:00", "6,000원"),
    ],
    # 출처: 백두관 식당 안내 (2026-12-16 팀 확인). 조합원은 잇츠미 조합원
    "백두관": [
        ("lunch", WEEKDAYS, "11:00", "14:30", "6,500원 (구성원과 잇츠미 조합원 6,000원, 조합원 3% 추가 적립)", "식권 14:00 마감"),
        # 일품은 한정 수량이라 다 팔리면 일찍 끝난다. 끝나는 시각이 따로 없어 정식 운영 끝(14:30)으로 둔다
        ("lunch2", [1, 2, 3, 4], "11:30", "14:30", "7,000원 (구성원과 잇츠미 조합원 6,500원, 조합원 3% 추가 적립)", "한정 수량, 다 팔리면 마감"),
        ("dinner", [1, 2, 3, 4], "17:00", "18:30", "6,500원 (구성원과 잇츠미 조합원 6,000원, 조합원 3% 추가 적립)"),
    ],
}

# 쉬는 날. 요일로는 알 수 없는 휴무라 날짜로 적는다. DB에 넣지 않고 메뉴·운영 시간을 내보낼 때 바로 본다 (off_note)
# 공휴일은 대체공휴일까지. ponytail: 손으로 적은 목록이라 2028년 것은 그 전에 더한다
HOLIDAYS = {date.fromisoformat(d) for d in (
    "2026-12-25", "2027-01-01", "2027-02-06", "2027-02-07", "2027-02-08", "2027-02-09", "2027-03-01", "2027-05-01", "2027-05-03",
    "2027-05-05", "2027-05-13", "2027-06-06", "2027-07-17", "2027-07-19", "2027-08-15", "2027-08-16", "2027-09-14", "2027-09-15",
    "2027-09-16", "2027-10-03", "2027-10-04", "2027-10-09", "2027-10-11", "2027-12-25", "2027-12-27",
)}
CLOSED_ON_HOLIDAYS = {"교수회관", "1호관"}  # 2026-12-18 팀 확인
# 겨울방학 첫날과 마지막 날 (2026-12-18 팀 확인), 방학에 하지 않는 끼니
VACATION = (date(2026, 12, 22), date(2027, 2, 28))
OFF_IN_VACATION = {"백두관": {"lunch2", "dinner"}}


def off_note(name: str, day: date, meal_type: str) -> str | None:
    """그날 그 끼니를 쉬면 화면에 보일 안내, 아니면 None. 요일 휴무(MEAL_HOURS)는 보지 않는다."""
    if name in CLOSED_ON_HOLIDAYS and day in HOLIDAYS:
        return "공휴일 휴무"
    if VACATION[0] <= day <= VACATION[1] and meal_type in OFF_IN_VACATION.get(name, ()):
        return "방학 중 미운영"
    return None


CORNERS = {  # 교수회관 고정 메뉴 이름 → 코너
    **dict.fromkeys(["돌담아래순두부", "제주도새기국밥", "장인떡만둣국(고기)", "장인떡만둣국(김치)"], "돌담 밥상"),
    **dict.fromkeys(["제주돔베고기국수", "들기름비빔국수"], "돌담 국수"),
}


def fill_details(conn):
    """끼니·위치·찾아오는 길·이용 안내·운영 시간·메뉴 코너를 위 값으로 맞춘다. 몇 번을 실행해도 결과가 같다."""
    ids = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM cafeterias")}
    for name, _, meal_types, _, _ in CAFETERIAS:
        conn.execute("UPDATE cafeterias SET meal_types = %s WHERE id = %s", (meal_types, ids[name]))
    for name, location in LOCATIONS.items():
        conn.execute("UPDATE cafeterias SET location = %s, directions = %s, info = %s WHERE id = %s",
                     (location, DIRECTIONS.get(name), INFO.get(name, []), ids[name]))
    for name, hours in MEAL_HOURS.items():
        conn.execute("DELETE FROM meal_hours WHERE cafeteria_id = %s", (ids[name],))
        for meal_type, weekdays, open_time, close_time, price, *note in hours:
            conn.execute(
                """INSERT INTO meal_hours (cafeteria_id, meal_type, weekdays, open_time, close_time, price_label, note)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                (ids[name], meal_type, weekdays, open_time, close_time, price, note[0] if note else None),
            )
    for item, corner in CORNERS.items():
        conn.execute("UPDATE menu_items SET corner = %s WHERE cafeteria_id = %s AND date IS NULL AND name = %s",
                     (corner, ids["교수회관"], item))


def sync_details():
    """서버가 켜질 때(배포 때마다) 부른다: 식당이 모두 있으면 끼니·위치·찾아오는 길·이용 안내·운영 시간·메뉴 코너를 이 파일 값으로 맞춘다.
    그래서 이 파일만 고쳐 병합하면 화면에 반영된다 (사장님 화면에서는 이 값들을 고치지 않는다).
    식당을 처음 만드는 일(링크·PIN 발급)은 하지 않는다. 그건 서버에서 `python -m app.seed` 로만"""
    with connect() as conn:
        names = {r["name"] for r in conn.execute("SELECT name FROM cafeterias")}
        if all(name in names for name, *_ in CAFETERIAS):
            fill_details(conn)


def seed(conn):
    """없는 식당을 넣고 새로 만든 식당의 [(이름, slug, pin)]을 돌려준다. 모두 있으면 빈 목록. 위치·운영 시간·코너는 언제나 맞춘다."""
    created = []
    existing = {r["name"] for r in conn.execute("SELECT name FROM cafeterias")}
    for name, menu_fixed, meal_types, close_time, weekdays in CAFETERIAS:
        if name not in existing:
            slug = secrets.token_urlsafe(16)
            pin = f"{secrets.randbelow(10**6):06d}"
            pin_hash = bcrypt.hashpw(pin.encode(), bcrypt.gensalt()).decode()
            cid = conn.execute(
                """INSERT INTO cafeterias (name, slug, pin_hash, menu_fixed, meal_types, close_time, open_weekdays)
                   VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                (name, slug, pin_hash, menu_fixed, meal_types, close_time, weekdays),
            ).fetchone()["id"]
            for meal, items in FIXED_MENUS.get(name, {}).items():
                for order, item in enumerate(items, 1):
                    conn.execute(
                        "INSERT INTO menu_items (cafeteria_id, date, meal_type, name, sort_order) VALUES (%s, NULL, %s, %s, %s)",
                        (cid, meal, item, order),
                    )
            created.append((name, slug, pin))
    fill_details(conn)
    return created


if __name__ == "__main__":
    init_schema()
    with connect() as conn:
        created = seed(conn)
    if not created:
        print("새로 만들 식당이 없어서 끼니·위치·운영 시간·메뉴 코너만 맞췄어요.")
    for name, slug, pin in created:
        print(f"{name}\t링크: /owner/login/{slug}\tPIN: {pin}")
