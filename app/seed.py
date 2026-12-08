"""처음 한 번만 실행: 식당 3곳과 고정 메뉴를 넣고, 식당별 링크(slug)와 PIN을 화면에 출력한다.

    python -m app.seed

PIN은 암호화해서 저장하므로 출력된 값을 잃어버리면 다시 볼 수 없다. 꼭 따로 적어둘 것.
이미 식당이 들어 있으면 아무것도 하지 않는다.
"""
import secrets

import bcrypt

from app.db import connect, init_schema

CAFETERIAS = [
    # name, menu_fixed, meal_types, close_time, open_weekdays
    ("교수회관", True, ["lunch"], "15:00", [1, 2, 3, 4, 5]),
    ("6호관", False, ["simple", "breakfast", "lunch", "dinner"], "19:00", [1, 2, 3, 4, 5, 6, 7]),
    ("1호관", False, ["breakfast", "lunch", "dinner"], "19:00", [1, 2, 3, 4, 5, 6, 7]),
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


def seed(conn):
    """식당을 넣고 [(이름, slug, pin)]을 돌려준다. 이미 있으면 빈 목록."""
    if conn.execute("SELECT 1 FROM cafeterias LIMIT 1").fetchone():
        return []
    created = []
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
    return created


if __name__ == "__main__":
    init_schema()
    with connect() as conn:
        created = seed(conn)
    if not created:
        print("이미 식당이 들어 있어서 건너뛰었어요.")
    for name, slug, pin in created:
        print(f"{name}\t링크: /owner/{slug}\tPIN: {pin}")
