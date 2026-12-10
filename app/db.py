import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
from psycopg.rows import dict_row

KST = ZoneInfo("Asia/Seoul")
DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql:///azik")


def today():
    return datetime.now(KST).date()


def connect():
    # 시각을 한국 시간(+09:00)으로 돌려받도록 세션 시간대를 맞춘다
    return psycopg.connect(DATABASE_URL, row_factory=dict_row, options="-c timezone=Asia/Seoul")


def get_db():
    # ponytail: 요청마다 새로 연결. 사용자가 늘어 느려지면 psycopg_pool로 바꾼다
    with connect() as conn:
        yield conn


def init_schema():
    with connect() as conn:
        conn.execute((Path(__file__).parent / "schema.sql").read_text())


# 식당 한 줄에 끼니별 운영 시간을 목록으로 붙이는 칸. "FROM cafeterias"인 SELECT에 넣어 쓴다
MEAL_HOURS_SQL = """(
    SELECT coalesce(json_agg(json_build_object(
        'meal_type', meal_type, 'weekdays', weekdays,
        'open', to_char(open_time, 'HH24:MI'), 'close', to_char(close_time, 'HH24:MI'), 'price_label', price_label)
        ORDER BY array_position(ARRAY['simple', 'breakfast', 'lunch', 'dinner'], meal_type), weekdays), '[]')
    FROM meal_hours h WHERE h.cafeteria_id = cafeterias.id
) AS meal_hours"""
