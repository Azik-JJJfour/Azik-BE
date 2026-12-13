"""식당 3곳과 고정 메뉴를 넣고, 식당별 링크(slug)와 PIN을 화면에 출력한다.

    python -m app.seed

PIN은 암호화해서 저장하므로 출력된 값을 잃어버리면 다시 볼 수 없다. 꼭 따로 적어둘 것.
이미 식당이 들어 있으면 식당은 다시 만들지 않고, 위치·운영 시간·메뉴 코너만 아래 값으로 맞춘다.
그래서 이 값들을 고친 뒤 운영 서버에서 다시 실행해도 된다.
"""
import secrets

import bcrypt

from app.db import connect, init_schema

CAFETERIAS = [
    # name, menu_fixed, meal_types, close_time, open_weekdays
    ("교수회관", True, ["lunch"], "15:00", [1, 2, 3, 4, 5]),
    ("6호관", False, ["simple", "breakfast", "lunch", "dinner"], "19:00", [1, 2, 3, 4, 5, 6, 7]),
    ("1호관", False, ["simple", "breakfast", "lunch", "dinner"], "19:00", [1, 2, 3, 4, 5, 6, 7]),
]

FIXED_MENUS = {
    "교수회관": {
        "lunch": ["돌담아래순두부", "제주도새기국밥", "장인떡만둣국(고기)", "장인떡만둣국(김치)",
                  "제주돔베고기국수", "들기름비빔국수"],
    },
    "1호관": {
        meal: ["소불고기덮밥", "바사삭등심가츠", "연어동", "새우튀김우동", "얼큰김치우동",
               "꼬지어묵우동", "새우튀김", "치킨가라아게"]
        for meal in ("lunch", "dinner")
    },
}

# 출처: 제주대 홈페이지 학생식당 안내 (2026-12-10 확인). 위치는 팀에서 정한 표기
LOCATIONS = {"교수회관": "교수회관", "6호관": "기숙사 6호관 지하 1층", "1호관": "기숙사 1호관 1층"}

WEEKDAYS, EVERYDAY = [1, 2, 3, 4, 5], [1, 2, 3, 4, 5, 6, 7]
MEAL_HOURS = {
    # meal_type, weekdays, open, close, price_label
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
}

CORNERS = {  # 교수회관 고정 메뉴 이름 → 코너
    **dict.fromkeys(["돌담아래순두부", "제주도새기국밥", "장인떡만둣국(고기)", "장인떡만둣국(김치)"], "돌담 밥상"),
    **dict.fromkeys(["제주돔베고기국수", "들기름비빔국수"], "돌담 국수"),
}


def fill_details(conn):
    """끼니·위치·운영 시간·메뉴 코너를 위 값으로 맞춘다. 몇 번을 실행해도 결과가 같다."""
    ids = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM cafeterias")}
    for name, _, meal_types, _, _ in CAFETERIAS:
        conn.execute("UPDATE cafeterias SET meal_types = %s WHERE id = %s", (meal_types, ids[name]))
    for name, location in LOCATIONS.items():
        conn.execute("UPDATE cafeterias SET location = %s WHERE id = %s", (location, ids[name]))
    for name, hours in MEAL_HOURS.items():
        conn.execute("DELETE FROM meal_hours WHERE cafeteria_id = %s", (ids[name],))
        for h in hours:
            conn.execute(
                "INSERT INTO meal_hours (cafeteria_id, meal_type, weekdays, open_time, close_time, price_label) VALUES (%s, %s, %s, %s, %s, %s)",
                (ids[name], *h),
            )
    for item, corner in CORNERS.items():
        conn.execute("UPDATE menu_items SET corner = %s WHERE cafeteria_id = %s AND date IS NULL AND name = %s",
                     (corner, ids["교수회관"], item))


def seed(conn):
    """식당을 넣고 [(이름, slug, pin)]을 돌려준다. 이미 있으면 빈 목록. 위치·운영 시간·코너는 언제나 맞춘다."""
    created = []
    if not conn.execute("SELECT 1 FROM cafeterias LIMIT 1").fetchone():
        for name, menu_fixed, meal_types, close_time, weekdays in CAFETERIAS:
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
        print("이미 식당이 들어 있어서 끼니·위치·운영 시간·메뉴 코너만 맞췄어요.")
    for name, slug, pin in created:
        print(f"{name}\t링크: /owner/login/{slug}\tPIN: {pin}")
