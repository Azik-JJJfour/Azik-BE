-- docs/db-schema.md 기준. 서버가 켜질 때마다 실행되며, 이미 있는 표는 건드리지 않는다.

CREATE TABLE IF NOT EXISTS cafeterias (
    id               serial PRIMARY KEY,
    name             text NOT NULL,
    slug             text NOT NULL UNIQUE,
    pin_hash         text NOT NULL,
    menu_fixed       boolean NOT NULL DEFAULT false,
    meal_types       text[] NOT NULL,
    close_time       time NOT NULL,
    open_weekdays    smallint[] NOT NULL,
    pin_fail_count   int NOT NULL DEFAULT 0,
    pin_locked_until timestamptz
);

CREATE TABLE IF NOT EXISTS menu_items (
    id           serial PRIMARY KEY,
    cafeteria_id int NOT NULL REFERENCES cafeterias,
    date         date,  -- NULL = 매일 같은 고정 메뉴
    meal_type    text NOT NULL CHECK (meal_type IN ('simple', 'breakfast', 'lunch', 'dinner')),
    name         text NOT NULL,
    sort_order   int NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS menu_items_cafeteria_date ON menu_items (cafeteria_id, date);

CREATE TABLE IF NOT EXISTS sold_outs (
    menu_item_id int NOT NULL REFERENCES menu_items ON DELETE CASCADE,
    date         date NOT NULL,
    substitute   text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (menu_item_id, date)
);

CREATE TABLE IF NOT EXISTS food_photos (
    id           serial PRIMARY KEY,
    cafeteria_id int NOT NULL REFERENCES cafeterias,
    date         date,  -- NULL = 고정 사진
    meal_type    text NOT NULL CHECK (meal_type IN ('simple', 'breakfast', 'lunch', 'dinner')),
    image_url    text NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE NULLS NOT DISTINCT (cafeteria_id, date, meal_type)
);

CREATE TABLE IF NOT EXISTS feedbacks (
    id           serial PRIMARY KEY,
    kind         text NOT NULL CHECK (kind IN ('cafeteria', 'service')),
    cafeteria_id int REFERENCES cafeterias,
    meal_type    text CHECK (meal_type IN ('simple', 'breakfast', 'lunch', 'dinner')),
    content      text NOT NULL CHECK (char_length(content) BETWEEN 1 AND 1000),
    source       text NOT NULL CHECK (source IN ('web', 'mcp')),
    status       text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'blocked', 'held', 'accepted')),
    created_at   timestamptz NOT NULL DEFAULT now(),
    reviewed_at  timestamptz,
    shown_at     timestamptz,
    CHECK (kind <> 'cafeteria' OR cafeteria_id IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS chat_usage (
    client_id text NOT NULL,
    date      date NOT NULL,
    count     int NOT NULL DEFAULT 0,
    PRIMARY KEY (client_id, date)
);
