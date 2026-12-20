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
    meal_type    text NOT NULL CHECK (meal_type IN ('simple', 'breakfast', 'lunch', 'lunch2', 'dinner')),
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
    meal_type    text NOT NULL CHECK (meal_type IN ('simple', 'breakfast', 'lunch', 'lunch2', 'dinner')),
    image_url    text NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS feedbacks (
    id           serial PRIMARY KEY,
    kind         text NOT NULL CHECK (kind IN ('cafeteria', 'service')),
    cafeteria_id int REFERENCES cafeterias,
    meal_type    text CHECK (meal_type IN ('simple', 'breakfast', 'lunch', 'lunch2', 'dinner')),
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

-- 챗봇이 답한 질문마다 한 줄. 질문이 비정상적으로 빨리 몰리는지 보고 봇 확인을 켠다
CREATE TABLE IF NOT EXISTS chat_log (
    at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS chat_log_at ON chat_log (at);

-- 끼니별 운영 시간·가격 (#11). 요일마다 시간이 다르면 줄을 나눈다 (6호관 점심: 평일 ~13:30, 주말 ~13:00)
CREATE TABLE IF NOT EXISTS meal_hours (
    cafeteria_id int NOT NULL REFERENCES cafeterias,
    meal_type    text NOT NULL CHECK (meal_type IN ('simple', 'breakfast', 'lunch', 'lunch2', 'dinner')),
    weekdays     smallint[] NOT NULL,  -- 1=월 … 7=일
    open_time    time NOT NULL,
    close_time   time NOT NULL,
    price_label  text,  -- "6,000원", "8,000원 (잇츠미 조합원 7,000원)"
    note         text   -- 시간 옆에 붙는 안내 ("식권 14:00 마감")
);

-- 품절과 상관없는 긴급공지. 끼니마다 여러 개 올릴 수 있고, 날짜별로 적어서 다음 날이면 저절로 안 보인다
CREATE TABLE IF NOT EXISTS notices (
    id           serial PRIMARY KEY,
    cafeteria_id int NOT NULL REFERENCES cafeterias,
    date         date NOT NULL,
    meal_type    text NOT NULL CHECK (meal_type IN ('simple', 'breakfast', 'lunch', 'lunch2', 'dinner')),
    content      text NOT NULL CHECK (char_length(content) BETWEEN 1 AND 100),
    created_at   timestamptz NOT NULL DEFAULT now()
);

-- 그날 그 끼니의 안내 문구. "50개 한정", "미운영"처럼 식단표에 적혀 있지만 메뉴는 아닌 글
CREATE TABLE IF NOT EXISTS meal_notes (
    cafeteria_id int NOT NULL REFERENCES cafeterias,
    date         date NOT NULL,
    meal_type    text NOT NULL CHECK (meal_type IN ('simple', 'breakfast', 'lunch', 'lunch2', 'dinner')),
    note         text NOT NULL,
    PRIMARY KEY (cafeteria_id, date, meal_type)
);

-- 이미 만들어진 표에 나중에 더한 칸 (CREATE TABLE IF NOT EXISTS는 있는 표를 건드리지 않아서 따로 더한다)
ALTER TABLE cafeterias ADD COLUMN IF NOT EXISTS location text;
ALTER TABLE cafeterias ADD COLUMN IF NOT EXISTS info text[] NOT NULL DEFAULT '{}';  -- 이용 안내 줄들 ("외부인 이용 가능")
ALTER TABLE cafeterias ADD COLUMN IF NOT EXISTS directions text;  -- 찾아오는 길 "GS25 편의점 안쪽"
ALTER TABLE menu_items ADD COLUMN IF NOT EXISTS corner text;  -- 교수회관 "돌담 밥상" / "돌담 국수"
-- 끼니마다 사진을 여러 장 올리고 그중 한 장을 대표로 고른다 (예전에는 끼니마다 1장이라 다시 올리면 바뀌었다)
ALTER TABLE food_photos DROP CONSTRAINT IF EXISTS food_photos_cafeteria_id_date_meal_type_key;
ALTER TABLE food_photos ADD COLUMN IF NOT EXISTS is_main boolean NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS food_photos_cafeteria_date ON food_photos (cafeteria_id, date);

-- 1호관은 정식만 보여주기로 해서, 예전에 넣은 1호관 상시 메뉴(date = NULL)를 지운다. 그 메뉴의 품절 기록도 같이 지워진다 (ON DELETE CASCADE).
-- 서버가 켜질 때마다 실행되지만 한 번 지운 뒤에는 지울 것이 없다
DELETE FROM menu_items WHERE date IS NULL AND cafeteria_id IN (SELECT id FROM cafeterias WHERE name = '1호관');

-- 백두관(#백두관): 점심이 정식(lunch)·일품(lunch2) 둘이라 끼니 lunch2를 더한다. 이미 만들어진 표는 CHECK가 옛 값이라 바꿔 단다.
-- 서버가 켜질 때마다 지웠다 다시 달지만, 표가 작아 금방 끝난다
ALTER TABLE menu_items DROP CONSTRAINT IF EXISTS menu_items_meal_type_check;
ALTER TABLE menu_items ADD CONSTRAINT menu_items_meal_type_check CHECK (meal_type IN ('simple', 'breakfast', 'lunch', 'lunch2', 'dinner'));
ALTER TABLE food_photos DROP CONSTRAINT IF EXISTS food_photos_meal_type_check;
ALTER TABLE food_photos ADD CONSTRAINT food_photos_meal_type_check CHECK (meal_type IN ('simple', 'breakfast', 'lunch', 'lunch2', 'dinner'));
ALTER TABLE feedbacks DROP CONSTRAINT IF EXISTS feedbacks_meal_type_check;
ALTER TABLE feedbacks ADD CONSTRAINT feedbacks_meal_type_check CHECK (meal_type IN ('simple', 'breakfast', 'lunch', 'lunch2', 'dinner'));
ALTER TABLE meal_hours DROP CONSTRAINT IF EXISTS meal_hours_meal_type_check;
ALTER TABLE meal_hours ADD CONSTRAINT meal_hours_meal_type_check CHECK (meal_type IN ('simple', 'breakfast', 'lunch', 'lunch2', 'dinner'));
ALTER TABLE notices DROP CONSTRAINT IF EXISTS notices_meal_type_check;
ALTER TABLE notices ADD CONSTRAINT notices_meal_type_check CHECK (meal_type IN ('simple', 'breakfast', 'lunch', 'lunch2', 'dinner'));
ALTER TABLE meal_notes DROP CONSTRAINT IF EXISTS meal_notes_meal_type_check;
ALTER TABLE meal_notes ADD CONSTRAINT meal_notes_meal_type_check CHECK (meal_type IN ('simple', 'breakfast', 'lunch', 'lunch2', 'dinner'));
ALTER TABLE meal_hours ADD COLUMN IF NOT EXISTS note text;

-- 다국어(#다국어): 학생 화면에 보이는 한국어 글(메뉴 이름·공지·안내)의 영어·중국어·일본어 번역.
-- 원문 한 줄에 번역 한 줄이라, 백미밥처럼 자주 나오는 메뉴는 한 번만 번역해 모든 식당·날짜에 다시 쓴다.
-- kind가 menu면 어떤 음식인지 한 문장 설명(desc_*)도 둔다. 틀린 번역은 이 표를 직접 고치면 그 뒤로 고친 글이 나간다
CREATE TABLE IF NOT EXISTS translations (
    ko         text PRIMARY KEY,
    kind       text NOT NULL CHECK (kind IN ('menu', 'text')),
    en         text NOT NULL,
    zh         text NOT NULL,
    ja         text NOT NULL,
    desc_en    text,
    desc_zh    text,
    desc_ja    text,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- 메뉴 이름을 한국어 소리대로 로마자로 적은 것 (김말이 → Gimmari). 식당에서 한국어로 말할 때 쓴다
ALTER TABLE translations ADD COLUMN IF NOT EXISTS roman text;

-- 메뉴 설명을 쓴 규칙의 버전 (app/i18n.py DESC_V). 규칙이 바뀌면 예전 설명을 다시 쓴다
ALTER TABLE translations ADD COLUMN IF NOT EXISTS desc_v smallint NOT NULL DEFAULT 1;
-- 메뉴가 밥·김치·곁들이 국 같은 기본 반찬인지 (AI가 번역할 때 같이 정한다). 아직 모르면 NULL
ALTER TABLE translations ADD COLUMN IF NOT EXISTS basic boolean;

-- 식당(사장님)이 운영진(JBOB 팀)에게 보내는 요청: 오류 신고 · 기능 요청 · 기타.
-- 학생 의견(feedbacks)과 따로 둔다 (식당 피드백 화면·욕설 검사·반영/차단 규칙에 섞이지 않게). 시트는 '식당서비스의견' 탭
CREATE TABLE IF NOT EXISTS owner_requests (
    id           serial PRIMARY KEY,
    cafeteria_id int NOT NULL REFERENCES cafeterias,
    kind         text NOT NULL CHECK (kind IN ('bug', 'feature', 'etc')),
    content      text NOT NULL CHECK (char_length(content) BETWEEN 1 AND 1000),
    status       text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'doing', 'done')),
    created_at   timestamptz NOT NULL DEFAULT now(),
    handled_at   timestamptz
);

-- 디스코드 버튼으로 바꾼 상태를 시트에 아직 못 썼으면 true. 시트 동기화는 이 줄을 시트의 옛 값으로 되돌리지 않고, 거꾸로 시트를 DB에 맞춘다
-- sheet_written_at: 버튼으로 바꾼 상태를 시트에 쓴 시각. 그보다 먼저 읽어 둔 시트 값으로는 DB를 바꾸지 않는다
ALTER TABLE feedbacks ADD COLUMN IF NOT EXISTS sheet_stale boolean NOT NULL DEFAULT false;
ALTER TABLE feedbacks ADD COLUMN IF NOT EXISTS sheet_written_at timestamptz;
ALTER TABLE owner_requests ADD COLUMN IF NOT EXISTS sheet_stale boolean NOT NULL DEFAULT false;
ALTER TABLE owner_requests ADD COLUMN IF NOT EXISTS sheet_written_at timestamptz;

-- 푸시 알림(#102). 기기(브라우저)마다 Firebase가 준 토큰. 한 브라우저는 학생·식당 화면이 같은 토큰이라 역할로 나눈다
-- 학생은 알림 받을 식당들, 식당 화면은 로그인한 그 식당 하나
CREATE TABLE IF NOT EXISTS push_tokens (
    token         text NOT NULL CHECK (char_length(token) BETWEEN 1 AND 4096),
    role          text NOT NULL CHECK (role IN ('student', 'owner')),
    cafeteria_ids int[] NOT NULL,
    updated_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (token, role)
);
-- 보낸 알림의 이름 ("photo:3:2026-12-18:lunch"). 같은 알림을 두 번 보내지 않게 보내기 전에 먼저 적는다
CREATE TABLE IF NOT EXISTS push_sent (
    key text PRIMARY KEY,
    at  timestamptz NOT NULL DEFAULT now()
);
-- 의견마다 바로 보내던 사장님 알림은 끼니 리포트 알림으로 바꿨다 (meal_reports). 그때 쓰던 칸을 지운다
ALTER TABLE feedbacks DROP COLUMN IF EXISTS pushed_at;

-- 끼니 리포트: (식당, 날짜, 끼니)마다 한 줄. 끼니가 끝나고 30분 뒤 서버가 만들고, 운영진 검토가 끝나면 확정해서 사장님께 알린다 (app/push.py)
-- collecting: 끝난 끼니의 검토를 기다리는 중 · ready: 반영된 의견이 담김 · empty: 확정했지만 담긴 의견이 없음 (나중에 반영되면 ready)
CREATE TABLE IF NOT EXISTS meal_reports (
    id           serial PRIMARY KEY,
    cafeteria_id int NOT NULL REFERENCES cafeterias,
    date         date NOT NULL,
    meal_type    text NOT NULL CHECK (meal_type IN ('simple', 'breakfast', 'lunch', 'lunch2', 'dinner')),
    status       text NOT NULL DEFAULT 'collecting' CHECK (status IN ('collecting', 'ready', 'empty')),
    closes_at    timestamptz NOT NULL,  -- 끼니가 끝난 시각
    generated_at timestamptz,           -- 확정한 시각
    notified_at  timestamptz,           -- 사장님께 알린 시각 (알리지 않고 넘긴 옛 리포트도 적는다). 비어 있으면 다음 확인 때 알린다
    UNIQUE (cafeteria_id, date, meal_type)
);
-- 의견이 담긴 리포트. 확정한 뒤 반영된 의견은 added_late
ALTER TABLE feedbacks ADD COLUMN IF NOT EXISTS report_id int REFERENCES meal_reports ON DELETE SET NULL;
ALTER TABLE feedbacks ADD COLUMN IF NOT EXISTS added_late boolean NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS feedbacks_report ON feedbacks (report_id);
CREATE INDEX IF NOT EXISTS feedbacks_cafeteria_created ON feedbacks (cafeteria_id, created_at);

-- 리포트 표를 처음 만들 때 한 번만: 예전에 반영된 의견으로 지난 리포트를 채운다 (보관함이 비지 않게).
-- 어제까지의 끼니와, 오늘 이미 리포트 알림을 보낸 끼니(push_sent의 report:…)만. 알림은 이미 갔거나 지난 것이라 알린 것으로 적는다
WITH made AS (
    INSERT INTO meal_reports (cafeteria_id, date, meal_type, status, closes_at, generated_at, notified_at)
    SELECT cafeteria_id, day, meal_type, 'ready', max(created_at), now(), now()
    FROM (SELECT cafeteria_id, created_at::date AS day, meal_type, created_at FROM feedbacks
          WHERE kind = 'cafeteria' AND status = 'accepted' AND meal_type IS NOT NULL AND NOT EXISTS (SELECT 1 FROM meal_reports)) f
    WHERE day < current_date OR EXISTS (SELECT 1 FROM push_sent WHERE key = format('report:%s:%s:%s', cafeteria_id, day, meal_type))
    GROUP BY cafeteria_id, day, meal_type
    ON CONFLICT DO NOTHING
    RETURNING id, cafeteria_id, date, meal_type
)
UPDATE feedbacks f SET report_id = m.id FROM made m
WHERE f.cafeteria_id = m.cafeteria_id AND f.meal_type = m.meal_type AND f.created_at::date = m.date
  AND f.kind = 'cafeteria' AND f.status = 'accepted' AND f.report_id IS NULL;

-- 학생이 고친 평가 (#111): 보낼 때 돌려준 수정 열쇠가 맞아야 앞 의견을 replaced로 내린다
ALTER TABLE feedbacks ADD COLUMN IF NOT EXISTS edit_key text;
ALTER TABLE feedbacks DROP CONSTRAINT IF EXISTS feedbacks_status_check;
ALTER TABLE feedbacks ADD CONSTRAINT feedbacks_status_check CHECK (status IN ('pending', 'blocked', 'held', 'accepted', 'replaced'));
