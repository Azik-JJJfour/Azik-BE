# J4 DB 구조

- DB: **PostgreSQL** (AWS RDS)
- 서버: Python **FastAPI**
- 시간대: 모든 "날짜"는 한국 시간(Asia/Seoul) 기준
- 사진 파일은 DB가 아니라 **S3**에 저장하고, DB에는 주소(URL)만 적는다

## 한눈에 보기

```mermaid
erDiagram
    cafeterias ||--o{ menu_items : "메뉴"
    cafeterias ||--o{ meal_notes : "끼니별 안내"
    cafeterias ||--o{ food_photos : "음식 사진"
    cafeterias ||--o{ feedbacks : "식당 의견"
    cafeterias ||--o{ meal_hours : "끼니별 운영 시간"
    menu_items ||--o{ sold_outs : "품절 기록"
    cafeterias ||--o{ notices : "긴급공지"
    cafeterias ||--o{ meal_reports : "끼니 리포트"
    meal_reports ||--o{ feedbacks : "리포트에 담긴 의견"

    cafeterias {
        int id PK
        text name
        text slug UK
        text pin_hash
        bool menu_fixed
        text_array meal_types
        time close_time
        smallint_array open_weekdays
        text location
    }
    menu_items {
        int id PK
        int cafeteria_id FK
        date date "NULL = 매일 같은 고정 메뉴"
        text meal_type
        text name
        int sort_order
    }
    sold_outs {
        int menu_item_id PK
        date date PK
        text substitute
        timestamptz created_at
    }
    food_photos {
        int id PK
        int cafeteria_id FK
        date date "NULL = 고정 사진"
        text meal_type
        text image_url
        bool is_main
    }
    feedbacks {
        int id PK
        text kind
        int cafeteria_id FK
        text meal_type
        text content
        text source
        text status
        timestamptz created_at
        timestamptz shown_at
        int report_id FK
        bool added_late
    }
    meal_reports {
        int id PK
        int cafeteria_id FK
        date date
        text meal_type
        text status
        timestamptz closes_at
        timestamptz generated_at
        timestamptz notified_at
    }
    chat_usage {
        text client_id PK
        date date PK
        int count
    }
    chat_log {
        timestamptz at
    }
    notices {
        int id PK
        int cafeteria_id FK
        date date
        text meal_type
        text content
        timestamptz created_at
    }
```

### 끼니 구분 (`meal_type`) — 모든 표에서 같은 값을 쓴다

| 값 | 뜻 |
|---|---|
| `simple` | 간편식 |
| `breakfast` | 조식 |
| `lunch` | 중식 (백두관은 정식이라 화면에서 '중식-정식') |
| `lunch2` | 중식-일품 (점심이 정식·일품 둘인 백두관만) |
| `dinner` | 석식 |

---

## 1. `cafeterias` — 식당

식당 4곳. 처음에 `python -m app.seed`로 넣고(링크·PIN 발급), 사장님 화면에서는 바꾸지 않는다. 끼니·위치·찾아오는 길·이용 안내는 서버가 켜질 때마다 `app/seed.py`의 값으로 맞춘다 (그 파일을 고쳐 배포하면 반영된다).

| 칸 | 형식 | 제약 | 설명 |
|---|---|---|---|
| id | serial | PK | |
| name | text | NOT NULL | 교수회관 / 6호관 / 1호관 / 백두관 |
| slug | text | UNIQUE, NOT NULL | 식당 고유 링크에 들어가는 긴 무작위 문자열. 예: `/owner/login/k3f9x2...` |
| pin_hash | text | NOT NULL | PIN 6자리(숫자)를 그대로 저장하지 않고 암호화(bcrypt)해서 저장 |
| menu_fixed | boolean | NOT NULL, 기본 false | true = 교수회관. 메뉴·사진 등록 화면 없음 |
| meal_types | text[] | NOT NULL | 이 식당이 하는 끼니. 교수회관은 `{lunch}` |
| close_time | time | NOT NULL | 운영 종료 시각. 이 시각이 지나면 식당 화면이 "오늘의 학생 피드백"으로 바뀐다 |
| open_weekdays | smallint[] | NOT NULL | 고정 메뉴(`date = NULL`)를 보여줄 요일. 1=월 … 7=일. 날짜별로 등록한 메뉴에는 쓰지 않는다 (등록 안 한 날 = 메뉴 없음) |
| pin_fail_count | int | NOT NULL, 기본 0 | PIN 연속 실패 횟수 |
| pin_locked_until | timestamptz | NULL 허용 | 5번 틀리면 5분 잠금. 잠금이 끝나는 시각 |
| location | text | NULL 허용 | 화면에 보여줄 위치. 건물만 짧게. 예: "학생생활관 6호관" (층은 `directions`에 적는다) |
| directions | text | NULL 허용 | 찾아오는 길. 예: "지하 1층, GS25 편의점 안쪽" |
| info | text[] | NOT NULL, 기본 `{}` | 이용 안내 줄들 (결제 방법, 외부인 이용, 문의처 등). 값은 `app/seed.py`의 `INFO` |

> PIN은 6자리라도 경우의 수가 100만 개뿐이다. 잠금이 없으면 프로그램으로 금방 다 맞혀볼 수 있어서 잠금 칸을 둔다.

## 2. `menu_items` — 메뉴

메뉴 한 줄 = 한 행. "12/8 6호관 중식 떡갈비"가 한 행이다.

| 칸 | 형식 | 제약 | 설명 |
|---|---|---|---|
| id | serial | PK | |
| cafeteria_id | int | FK → cafeterias, NOT NULL | |
| date | date | NULL 허용 | 메뉴 날짜. **NULL이면 매일 나오는 고정 메뉴**(교수회관) |
| meal_type | text | NOT NULL, 위 끼니 값 중 하나 | |
| name | text | NOT NULL | 메뉴 이름 |
| sort_order | int | NOT NULL, 기본 0 | 화면에 보이는 순서 |
| corner | text | NULL 허용 | 코너 이름. 교수회관 "돌담 밥상" / "돌담 국수"만 쓴다 |

- 색인(index): `(cafeteria_id, date)` — "이 식당 이 날짜 메뉴"를 빨리 찾기 위해
- 1호관·6호관·백두관이 메뉴를 다시 등록하면 그 날짜의 메뉴를 요청대로 바꾼다. 날짜·끼니·이름이 같은 메뉴는 **원래 행(id)을 그대로 두어** 품절 기록이 남고, 요청에서 빠졌거나 이름이 바뀐 메뉴만 지운다 (그 메뉴의 품절 기록도 같이 지워짐 → `ON DELETE CASCADE`)

## 3. `sold_outs` — 품절 + 긴급공지

품절 버튼을 누르면 한 행이 생기고, "판매중"으로 되돌리면 그 행을 지운다.
품절에 딸린 긴급공지(대체 메뉴)는 품절과 항상 같이 생기므로 여기에 함께 적는다. 품절과 상관없는 공지는 [`notices`](#8-notices--긴급공지-품절과-상관없는-소식)에 적는다.

| 칸 | 형식 | 제약 | 설명 |
|---|---|---|---|
| menu_item_id | int | PK, FK → menu_items (ON DELETE CASCADE) | |
| date | date | PK | 품절된 날짜 |
| substitute | text | NULL 허용 | 대체 메뉴. 예: "콩나물국" (없으면 NULL) |
| created_at | timestamptz | NOT NULL, 기본 now() | 품절 시각. 학생 화면에 "13:13 떡갈비 품절 → 돈가스 제공"으로 쓰인다 |

**자동 초기화가 따로 필요 없는 이유:** 품절을 "날짜별"로 적기 때문에, 날짜가 바뀌면 오늘 날짜의 품절 기록은 아직 하나도 없다.
지우는 작업 없이 자연스럽게 깨끗한 상태가 된다. 지난 기록은 테스트 보고서용 자료로 그대로 남는다.

## 3-1. `meal_notes` — 끼니별 안내 문구

"50개 한정", "미운영"처럼 식단표에 적혀 있지만 메뉴는 아닌 글. 메뉴로 저장하면 품절·평가 대상이 되므로 따로 둔다.

| 칸 | 형식 | 제약 | 설명 |
|---|---|---|---|
| cafeteria_id | int | PK, FK → cafeterias | |
| date | date | PK | |
| meal_type | text | PK | |
| note | text | NOT NULL | 화면에 그대로 보여줄 문구 |

## 4. `food_photos` — 음식 사진

| 칸 | 형식 | 제약 | 설명 |
|---|---|---|---|
| id | serial | PK | |
| cafeteria_id | int | FK → cafeterias, NOT NULL | |
| date | date | NULL 허용 | 사진 날짜(항상 등록한 날). **NULL이면 고정 사진**(교수회관) |
| meal_type | text | NOT NULL | 등록 화면에서 고른 버튼 |
| image_url | text | NOT NULL | S3 주소 |
| created_at | timestamptz | NOT NULL, 기본 now() | |
| is_main | boolean | NOT NULL, 기본 false | 식당이 고른 대표 사진. 학생 화면에서 맨 앞에 보인다 |

- 한 끼니에 사진 **5장까지** (서버가 막는다). 대표를 고르지 않았으면 먼저 올린 사진이 대표다

## 5. `feedbacks` — 학생 의견 · 서비스 건의

웹(말풍선·건의 화면)과 Claude(MCP `send_feedback`)에서 들어온 의견이 모두 여기에 쌓인다.
**이 표가 원본**이고, 구글 시트는 관리자가 보고 상태를 고르는 화면이다 (동기화 방법은 `api-spec.md` 참고).

| 칸 | 형식 | 제약 | 설명 |
|---|---|---|---|
| id | serial | PK | 구글 시트에서도 이 번호로 행을 찾는다 |
| kind | text | NOT NULL, `cafeteria` / `service` | 식당 의견 / 서비스 건의 |
| cafeteria_id | int | FK → cafeterias, NULL 허용 | 식당 의견일 때만 |
| meal_type | text | NULL 허용 | 말풍선을 누른 사진의 끼니 (있을 때만) |
| content | text | NOT NULL, 1~1000자 | 의견 내용 |
| source | text | NOT NULL, `web` / `mcp` | 들어온 경로 |
| status | text | NOT NULL, 기본 `pending` | `pending` 대기 · `blocked` 차단(욕설) · `held` 보류 · `accepted` 반영 |
| created_at | timestamptz | NOT NULL, 기본 now() | |
| reviewed_at | timestamptz | NULL 허용 | 운영진의 결정(보류·반영·차단)이 DB에 들어온 시각. 시트에서 읽어 왔거나 디스코드 버튼을 누른 때 |
| shown_at | timestamptz | NULL 허용 | 반영된 의견이 식당 화면에 처음 보인 시각. 이 날짜가 지나면 식당 화면에서 빠진다 |
| sheet_stale | boolean | NOT NULL, 기본 false | 디스코드 버튼으로 바꾼 상태를 시트에 아직 못 썼으면 true. 동기화가 시트의 옛 값으로 되돌리지 않고 시트를 DB에 맞춘다 (`owner_requests`에도 있음) |
| sheet_written_at | timestamptz | NULL 허용 | 버튼으로 바꾼 상태를 시트에 쓴 시각. 그보다 먼저 읽어 둔 시트 값으로는 DB를 바꾸지 않는다 (`owner_requests`에도 있음) |
| report_id | int | FK → meal_reports, NULL 허용 | 이 의견이 담긴 끼니 리포트 (아래 11번). 반영된 식당 의견만 담긴다 |
| added_late | boolean | NOT NULL, 기본 false | 리포트를 확정한 뒤에 반영되어 늦게 담긴 의견 |

- CHECK: `kind = 'cafeteria'`이면 `cafeteria_id`가 반드시 있어야 한다
- 욕설·인신공격은 저장할 때 바로 `blocked`로 적는다 (지우지 않고 기록은 남김)

## 6. `chat_usage` — 챗봇 사용 횟수

로그인이 없으므로 브라우저마다 처음 접속할 때 무작위 번호(`client_id`)를 만들어 브라우저에 저장해두고, 그 번호로 하루 사용 횟수를 센다.
대화 내용은 저장하지 않는다.

| 칸 | 형식 | 제약 | 설명 |
|---|---|---|---|
| client_id | text | PK | 브라우저 무작위 번호 (UUID) |
| date | date | PK | |
| count | int | NOT NULL, 기본 0 | 오늘 보낸 질문 수. 2를 넘으면 막는다 |

> IP 주소로 세지 않는 이유: 학교 와이파이를 쓰는 학생들은 IP가 같아서, 두 명만 써도 모두 막힌다.
> 브라우저 번호는 기록을 지우면 다시 쓸 수 있지만, 제한의 목적(비용 관리)에는 충분하다.

## 6-1. `chat_log` — 챗봇이 답한 시각

챗봇이 답한 질문마다 한 줄을 적는다. 번호를 계속 바꾸는 봇이 하루 한도를 순식간에 쓰는지 보려고 둔다.
오늘 10분 안에 50줄이 몰린 적이 있으면 자정까지 봇 확인을 켠다 (api-spec의 "봇 확인").
누가 물었는지, 무엇을 물었는지는 적지 않는다.

| 칸 | 형식 | 제약 | 설명 |
|---|---|---|---|
| at | timestamptz | NOT NULL, 기본 now() | 답한 시각. AI가 응답하지 않아 `503`이 나면 적지 않는다 |

---

## 7. `meal_hours` — 끼니별 운영 시간 · 가격

식당 · 끼니 · 요일 묶음마다 한 줄. 요일마다 시간이 다르면 줄을 나눈다 (6호관 점심: 평일 ~13:30, 주말 ~13:00).

| 칸 | 형식 | 제약 | 설명 |
|---|---|---|---|
| cafeteria_id | int | FK → cafeterias, NOT NULL | |
| meal_type | text | NOT NULL, 위 끼니 값 중 하나 | |
| weekdays | smallint[] | NOT NULL | 이 시간이 적용되는 요일. 1=월 … 7=일 |
| open_time | time | NOT NULL | |
| close_time | time | NOT NULL | |
| price_label | text | NULL 허용 | 화면에 그대로 보여줄 가격 문구. 예: "8,000원 (잇츠미 조합원 7,000원)" |
| note | text | NULL 허용 | 시간 옆에 붙이는 안내. 예: "식권 14:00 마감" |

- 서비스에서는 바꾸지 않는다. 값은 `app/seed.py`의 `MEAL_HOURS`에 있고, 고친 뒤 `python -m app.seed`를 다시 실행하면 DB가 그 값으로 바뀐다

## 8. `notices` — 긴급공지 (품절과 상관없는 소식)

"오늘 점심은 13시에 마감해요"처럼 식당이 끼니별로 직접 쓰는 공지. 올리면 한 행이 생기고, 내리면 그 행을 지운다.

| 칸 | 형식 | 제약 | 설명 |
|---|---|---|---|
| id | serial | PK | |
| cafeteria_id | int | FK → cafeterias, NOT NULL | |
| date | date | NOT NULL | 올린 날짜. 이 날짜에만 보인다 |
| meal_type | text | NOT NULL, 위 4개 값 중 하나 | 어느 끼니의 공지인지 |
| content | text | NOT NULL, 1~100자 | 공지 내용 |
| created_at | timestamptz | NOT NULL, 기본 now() | 올린 시각. 학생 화면에 "12:40 오늘 점심은 13시에 마감해요"로 쓰인다 |

- 한 끼니에 여러 개 올릴 수 있다. 올린 순서대로 보여준다
- 품절과 마찬가지로 "날짜별"로 적으므로 자동 초기화가 필요 없다. 내리지 않은 지난 공지는 기록으로 남는다

## 9. `translations` — 다국어 번역

학생 화면에 보이는 한국어 글(메뉴 이름, 코너, 대체 메뉴, 공지, 끼니 안내, 식당 정보)의 영어·중국어·일본어 번역. 원문 한 줄에 번역 한 줄이라 자주 나오는 메뉴(백미밥 등)는 한 번만 번역해 모든 식당·날짜에 다시 쓴다.

| 칸 | 형식 | 제약 | 설명 |
|---|---|---|---|
| ko | text | PK | 한국어 원문 (앞뒤 공백 뺀 것) |
| kind | text | NOT NULL, `menu` / `text` | 메뉴면 설명까지, 안내 글이면 번역만 |
| en, zh, ja | text | NOT NULL | 영어, 중국어 간체, 일본어 |
| desc_en, desc_zh, desc_ja | text | | 메뉴만: 어떤 음식인지 한 문장 |
| roman | text | | 메뉴만: 한국어 소리대로 로마자 (김말이 → Gimmari). 식당에서 한국어로 말할 때 쓴다. 비어 있으면 다음에 볼 때 로마자만 채운다 |
| desc_v | smallint | NOT NULL, 기본 1 | 메뉴 설명·로마자를 쓴 규칙의 버전 (`app/i18n.py` `DESC_V`). 지금보다 낮으면 설명·로마자를 숨기고 다음에 볼 때 그것만 다시 쓴다 |
| created_at | timestamptz | NOT NULL, 기본 now() | |

- AI가 글이 생길 때 뒤에서 채운다 (`app/i18n.py`). 처음 한 번은 이미 있는 글을 모두 번역해 둔다: `python -m app.i18n`
- 교수회관 고정 메뉴 6개는 식당 메뉴판의 공식 영·중·일 이름을 쓴다 (`app/i18n.py`의 `OFFICIAL`). 서버를 켤 때마다 넣고, AI 번역이 먼저 있어도 덮는다
- 식당 이름 4개도 정해 둔 이름을 쓴다 (`CAFETERIA_NAMES`: 1호관 → Dorm 1, 6호관 → Dorm 6, 교수회관 → Faculty Hall, 백두관 → Baekdu Hall). 같은 방식으로 넣는다
- 번역이 틀리면 이 표의 그 줄을 직접 고친다. 다시 번역하지 않으므로 고친 글이 계속 쓰인다. 지우면 다음에 볼 때 다시 번역된다

## 10. `push_tokens` · `push_sent` — 푸시 알림 (#102)

| 칸 | 형식 | 제약 | 설명 |
|---|---|---|---|
| token | text | PK(token, role) | Firebase가 기기(브라우저)에 준 토큰 |
| role | text | `student` / `owner` | 한 브라우저는 학생·식당 화면이 같은 토큰이라 역할로 나눈다 |
| cafeteria_ids | int[] | NOT NULL | 학생은 알림 받을 식당들, 식당은 로그인한 식당 하나 |
| updated_at | timestamptz | | |

- 앱을 지웠거나 알림을 끈 기기는 FCM이 `UNREGISTERED`로 답하면 지운다
- `push_sent(key, at)`: 보낸 알림 이름(`photo:3:2026-12-18:lunch`, `remind:…`). 보내기 전에 먼저 적어서 같은 알림을 두 번 보내지 않는다. 이틀 지나면 지운다. 끼니 리포트 알림은 `meal_reports.notified_at`으로 본다
- 학생 의견은 하나씩 알리지 않고 끼니 리포트로 묶어 알린다. 그래서 예전 `feedbacks.pushed_at` 칸은 지웠다

## 11. `meal_reports` — 끼니 리포트

(식당, 날짜, 끼니)마다 한 줄. 그 끼니에 반영된 학생 의견을 묶어 사장님께 한 번 알린다. 서버가 1분마다 만들고 확정한다 (`app/push.py`, 순서는 `api-spec.md`의 `PUT /api/owner/push` 참고).

| 칸 | 형식 | 제약 | 설명 |
|---|---|---|---|
| id | serial | PK | |
| cafeteria_id | int | FK → cafeterias | |
| date | date | NOT NULL | 끼니 날짜. 의견은 학생이 쓴 한국 날짜(`created_at`)로 묶는다 |
| meal_type | text | NOT NULL | |
| status | text | NOT NULL, 기본 `collecting` | `collecting` 끝난 끼니의 운영진 검토를 기다림 · `ready` 반영된 의견이 담김 · `empty` 확정했지만 담긴 의견이 없음 (나중에 반영되면 `ready`) |
| closes_at | timestamptz | NOT NULL | 끼니가 끝난 시각 (`meal_hours.close_time`) |
| generated_at | timestamptz | NULL 허용 | 확정한 시각 |
| notified_at | timestamptz | NULL 허용 | 사장님께 알린 시각. 끝난 지 6시간이 넘어 알리지 않고 넘긴 리포트도 적는다 |

- UNIQUE (cafeteria_id, date, meal_type): 같은 끼니 리포트는 하나
- 리포트의 의견 수는 담긴 의견(`feedbacks.report_id`) 중 지금도 `accepted`인 것. 운영진이 나중에 반영을 거두면 빠진다
- 표를 처음 만들 때 한 번, 예전에 반영된 의견으로 지난 리포트를 채운다 (어제까지의 끼니와, 오늘 이미 리포트 알림을 보낸 끼니). 알린 것으로 적는다

## 시드 데이터 (처음에 넣어둘 것)

출처: 제주대학교 금주의메뉴 페이지 (2026-12-06 확인)
- 교수회관: https://www.jejunu.ac.kr/camp/stud/foodmenu/fifthmenu.htm
- 6호관: https://www.jejunu.ac.kr/camp/stud/foodmenu/fixfirst.htm
- 1호관: https://www.jejunu.ac.kr/camp/stud/foodmenu/fixmenu.htm

### 식당 (`cafeterias`)

| name | menu_fixed | meal_types | close_time | open_weekdays |
|---|---|---|---|---|
| 교수회관 | true | `{lunch}` | 15:00 | `{1,2,3,4,5}` (월~금) |
| 6호관 | false | `{simple,breakfast,lunch,dinner}` | 19:00 | `{1,2,3,4,5,6,7}` |
| 1호관 | false | `{simple,breakfast,lunch,dinner}` | 19:00 | `{1,2,3,4,5,6,7}` |
| 백두관 | false | `{lunch,lunch2,dinner}` | 18:30 | `{1,2,3,4,5}` (월~금. 금요일은 정식만) |

실제 운영 시간 (`meal_hours`에 저장, 2026-12-10 다시 확인):

| 식당 | 조식 | 중식 | 석식 |
|---|---|---|---|
| 교수회관 (돌담식당) | - | 10:30~15:00 (식권 마감 14:30) | - |
| 6호관 | 07:30~09:30, 월~토 (일 미운영) · 간편식(천원의 아침밥, 50개 한정) / 일반식 | 11:40~13:30 (토·일 ~13:00) | 17:00~19:00, 매일 |
| 1호관 | 07:30~09:30, 일~금 (토 휴무) · 간편식(천원의 아침밥 Take out) / 천원의 아침밥 | 11:00~14:00 | 17:00~19:00 |
| 백두관 | - (조식 없음) | 정식 11:00~14:30 (식권 마감 14:00), 월~금 · 일품 11:30~ 한정 수량 다 팔리면 마감, 월~목 | 17:00~18:30 (식권 마감 18:30), 월~목 |

- 6호관 홈페이지의 "조식(간편식)" 칸 = `simple`, "조식(일반식)" 칸 = `breakfast`. 1호관 메뉴판의 "[간편식-Take out]" = `simple`, 그냥 "[Breakfast]" = `breakfast`
- 가격: 6호관 간편식(천원의 아침밥, 재학생만) 1,000원, 그 밖의 끼니 6,000원 · 1호관 간편식·조식(천원의 아침밥) 1,000원 (간편식은 메뉴판에 시간·가격이 따로 없어 조식과 같게 둠), 중식·석식(오늘의 정식) 6,000원 · 교수회관 8,000원 (잇츠미 조합원 7,000원)
- 백두관 가격 (조합원 = 잇츠미 조합원, 조합원은 3% 추가 적립): 정식 6,500원 (구성원·조합원 6,000원) · 일품 7,000원 (구성원·조합원 6,500원) · 석식 6,500원 (구성원·조합원 6,000원). 일품은 끝나는 시각이 따로 없어 `close_time`을 정식 운영 끝(14:30)으로 두고 `note`에 한정 수량이라고 적는다
- 위치: 교수회관 "교수회관", 6호관 "학생생활관 6호관 F동 지하 1층", 1호관 "학생생활관 1호관 지하 1층", 백두관 "학생회관 1층"
- 찾아오는 길 (`directions`): 6호관 CU 편의점 오른쪽 건물 안쪽 계단 또는 관리사무소 서쪽 바깥 계단 · 1호관 GS25 편의점 안쪽
- 공휴일 휴무(교수회관·1호관)와 방학 미운영(백두관 일품·석식)은 DB가 아니라 `app/seed.py`의 `HOLIDAYS`, `VACATION`에 날짜로 적는다. 해마다 날짜를 더해야 한다

### 교수회관 고정 메뉴 (`menu_items`, `date = NULL`, `meal_type = lunch`)

| sort_order | name | 분류 |
|---|---|---|
| 1 | 돌담아래순두부 | 돌담 밥상 |
| 2 | 제주도새기국밥 | 돌담 밥상 |
| 3 | 장인떡만둣국(고기) | 돌담 밥상 |
| 4 | 장인떡만둣국(김치) | 돌담 밥상 |
| 5 | 제주돔베고기국수 | 돌담 국수 |
| 6 | 들기름비빔국수 | 돌담 국수 |

- 분류는 `corner` 칸에 저장한다
- 가격은 모두 8,000원. 조합원(구성원)은 잇츠미로 결제하거나 잇츠미로 조합원 인증을 하면 7,000원이다. 메뉴마다 같아서 `meal_hours.price_label`에 한 번만 저장한다
- 홈페이지에 "구좌당근비빔밥, 감귤비빔국수, 돌담흑짜장덮밥은 잠시 쉬어 갑니다"라고 되어 있어 넣지 않았다
- 고정 사진(`food_photos`, `date = NULL`)은 메뉴별 사진이 아니라 끼니별 1장이다 → **교수회관 사진 준비 필요**

### 1호관 상시 메뉴는 넣지 않는다

1호관은 매일 바뀌는 "오늘의 정식"(식당이 등록) 외에 항상 파는 "이벤트 식사"(덮밥, 우동, 튀김 등)가 있지만, 정식만 보여주기로 했다.
예전에 고정 메뉴로 넣었던 행은 서버가 켜질 때 지운다 (`schema.sql` 맨 아래)

### 그 밖에

- 각 식당의 slug와 PIN(6자리)은 시드할 때 만들어 식당에 전달한다
