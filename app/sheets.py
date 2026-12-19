"""구글 시트 연동. DB가 원본이고 시트는 관리자가 의견을 보고 상태(보류·반영)를 고르는 화면이다.

의견 종류별로 탭을 나눠 쓴다: 식당 의견은 '학생의견', 서비스 의견은 '학생서비스의견' 탭 (TABS).
식당(사장님)이 보낸 요청은 '식당서비스의견' 탭 (REQUEST_TAB). 끼니는 비우고 경로는 '식당웹'.
각 탭의 A~H 칸: id · 접수 시각 · 종류 · 식당 · 끼니 · 내용 · 경로 · 상태 (1행은 제목 줄)
GOOGLE_SHEET_ID나 GOOGLE_SERVICE_ACCOUNT_FILE이 없으면 시트 없이 돈다 (의견 저장은 그대로 된다).
"""

import logging
import os
from functools import cache
from urllib.parse import quote

from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

from app.ai import meal_name
from app.db import connect

log = logging.getLogger(__name__)

# 의견 종류 → 시트 아래 탭 이름. 시트의 탭 이름과 글자 하나까지 같아야 한다
TABS = {"cafeteria": "학생의견", "service": "학생서비스의견"}

LABELS = {"pending": "대기", "blocked": "차단", "held": "보류", "accepted": "반영", "replaced": "수정됨"}
STATUSES = {v: k for k, v in LABELS.items()}

# 식당 요청: 탭 · 종류 · 상태 글자
REQUEST_TAB = "식당서비스의견"
REQUEST_KINDS = {"bug": "오류", "feature": "기능 요청", "etc": "기타"}
REQUEST_LABELS = {"open": "접수", "doing": "처리 중", "done": "완료"}
REQUEST_STATUSES = {v: k for k, v in REQUEST_LABELS.items()}
REQUEST_ROW_SQL = """SELECT r.id, r.created_at, r.kind, c.name AS cafeteria, r.content, r.status
                     FROM owner_requests r JOIN cafeterias c ON c.id = r.cafeteria_id"""

# 시트에 적을 한 줄을 만드는 데 필요한 칸
ROW_SQL = """SELECT f.id, f.created_at, f.kind, c.name AS cafeteria, c.meal_types, f.meal_type, f.content, f.source, f.status
             FROM feedbacks f LEFT JOIN cafeterias c ON c.id = f.cafeteria_id"""


@cache
def _session():
    sheet_id, key_file = os.environ.get("GOOGLE_SHEET_ID"), os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE")
    if not (sheet_id and key_file):
        return None
    creds = service_account.Credentials.from_service_account_file(key_file, scopes=["https://www.googleapis.com/auth/spreadsheets"])
    return AuthorizedSession(creds), f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}/values"


def _range(tab, cells):
    """'학생의견'!A2:H 처럼 탭과 칸을 정해 주소에 넣을 수 있게 바꾼다"""
    return quote(f"'{tab}'!{cells}", safe="")


def read(tab):
    """그 탭의 줄들을 읽는다. 시트가 없거나 연결에 실패하면 None."""
    try:
        s = _session()
        if not s:
            return None
        r = s[0].get(f"{s[1]}/{_range(tab, 'A2:H')}", timeout=5)
        r.raise_for_status()
        return r.json().get("values", [])
    except Exception:
        log.exception("구글 시트 읽기 실패")
        return None


def append(feedbacks):
    """의견을 종류에 맞는 탭 맨 아래에 줄로 추가한다. 실패해도 넘어간다 (다음 동기화 때 다시 추가됨)."""
    try:
        s = _session()
    except Exception:
        log.exception("구글 시트 연결 실패")
        return
    if not s or not feedbacks:
        return
    for kind, tab in TABS.items():
        rows = [
            [
                f["id"], f["created_at"].strftime("%Y-%m-%d %H:%M"), "식당" if f["kind"] == "cafeteria" else "서비스",
                f["cafeteria"] or "", meal_name(f["meal_type"], f.get("meal_types")), f["content"], f["source"], LABELS[f["status"]],
            ]
            for f in feedbacks
            if f["kind"] == kind
        ]
        _append(s, tab, rows)


def _append(s, tab, rows):
    """그 탭 맨 아래에 줄들을 추가한다. 실패해도 넘어간다."""
    if not rows:
        return
    try:
        # RAW: 학생이 쓴 글이 =로 시작해도 수식으로 실행하지 않고 글자 그대로 적는다
        r = s[0].post(f"{s[1]}/{_range(tab, 'A1')}:append", params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
                      json={"values": rows}, timeout=5)
        r.raise_for_status()
    except Exception:
        log.exception("구글 시트 쓰기 실패 (%s 탭)", tab)


def _put(s, tab, line, label):
    """그 탭 line번째 줄의 상태 칸(H)을 label로 바꾼다"""
    r = s[0].put(f"{s[1]}/{_range(tab, f'H{line}')}", params={"valueInputOption": "RAW"}, json={"values": [[label]]}, timeout=5)
    r.raise_for_status()


def _put_status(s, tab, rid, label):
    """그 탭에서 id가 rid인 줄의 상태 칸(H)을 label로 바꾼다. 바꿨으면 True, 줄이 없으면 False, 못 읽으면 None"""
    rows = read(tab)
    if rows is None:
        return None
    line = next((i + 2 for i, r in enumerate(rows) if r and str(r[0]) == str(rid)), None)
    if line is None:
        return False
    _put(s, tab, line, label)
    return True


def _mark_written(db, table, rid, status):
    """디스코드에서 바꾼 상태를 시트에 썼다고 적는다. 그 사이 상태가 또 바뀌었으면 그대로 둔다 (그 상태도 시트에 써야 해서)"""
    db.execute(f"UPDATE {table} SET sheet_stale = false, sheet_written_at = clock_timestamp() WHERE id = %s AND status = %s",
               (rid, status))


def set_status(fid, status, kind):
    """시트에서 그 의견 줄의 상태 칸(H)을 바꾼다 (디스코드에서 처리했을 때). 실패해도 넘어간다 (다음 동기화 때 다시 쓴다).
    종류에 맞는 탭부터 찾고, 없으면 다른 탭도 본다 (탭을 나누기 전에 첫 탭에 적힌 줄)."""
    try:
        s = _session()
        if not s:
            return
        for tab in sorted(TABS.values(), key=lambda t: t != TABS[kind]):
            done = _put_status(s, tab, fid, LABELS[status])
            if done:
                with connect() as db:
                    _mark_written(db, "feedbacks", fid, status)
            if done is not False:  # 바꿨거나 못 읽었으면 그만
                return
    except Exception:
        log.exception("구글 시트 상태 바꾸기 실패")


def _sync_status(db, table, tabs, statuses, labels, time_col):
    """시트와 DB의 상태를 맞춘다. 시트에 있는 id 목록을 돌려준다 (한 탭이라도 못 읽었으면 None).

    - 디스코드에서 바꿨는데 시트에 아직 못 쓴 줄(sheet_stale)은 DB 상태를 시트에 쓴다
    - 나머지는 관리자가 시트에서 고른 상태를 DB로 옮긴다. 단, 시트를 읽기 시작한 뒤에 디스코드 상태가 시트에 쓰였으면
      읽어 둔 값이 그보다 옛것이라 옮기지 않는다
    """
    read_at = db.execute("SELECT clock_timestamp() AS t").fetchone()["t"]
    found = {}  # id → (탭, 줄 번호, 시트의 상태 글자)
    for tab in tabs:
        rows = read(tab)
        if rows is None:  # 못 읽은 탭의 줄을 다시 추가하지 않게 이번에는 건너뛴다
            return None
        for line, r in enumerate(rows, 2):
            if r and str(r[0]).isdigit():
                found.setdefault(int(r[0]), (tab, line, r[7].strip() if len(r) > 7 else ""))
    stale = db.execute(f"SELECT id, status FROM {table} WHERE sheet_stale AND id = ANY(%s)", (list(found),)).fetchall()
    for r in stale:
        tab, line, _ = found[r["id"]]
        try:
            _put(_session(), tab, line, labels[r["status"]])
        except Exception:
            log.exception("구글 시트 상태 다시 쓰기 실패 (%s 탭 %d줄)", tab, line)
            continue
        _mark_written(db, table, r["id"], r["status"])
    changes = [(status, rid, status, read_at) for rid, (_, _, label) in found.items() if (status := statuses.get(label))]
    if changes:
        with db.cursor() as cur:
            cur.executemany(
                f"""UPDATE {table} SET status = %s, {time_col} = now()
                    WHERE id = %s AND status <> %s AND NOT sheet_stale AND (sheet_written_at IS NULL OR sheet_written_at < %s)""",
                changes)
    return list(found)


def sync(db):
    """시트에서 관리자가 고른 상태를 DB에 옮기고(디스코드 상태를 못 쓴 줄은 거꾸로), 시트에 빠진 의견을 다시 추가한다."""
    # ponytail: 식당이 피드백 화면을 열 때마다 시트 전체를 읽는다. 의견이 수만 줄이 되면 2차 관리자 페이지로 옮긴다
    seen = _sync_status(db, "feedbacks", TABS.values(), STATUSES, LABELS, "reviewed_at")
    if seen is None:
        return
    # 막 들어와 시트에 쓰는 중인 의견까지 다시 넣지 않도록 1분 지난 것만
    append(db.execute(f"{ROW_SQL} WHERE f.id <> ALL(%s) AND f.created_at < now() - interval '1 minute' ORDER BY f.id", (seen,)).fetchall())


# ---------- 식당 요청 ('식당서비스의견' 탭) ----------

def append_requests(requests):
    """식당 요청을 '식당서비스의견' 탭 맨 아래에 줄로 추가한다. 실패해도 넘어간다 (다음 동기화 때 다시 추가됨)."""
    try:
        s = _session()
    except Exception:
        log.exception("구글 시트 연결 실패")
        return
    if not s or not requests:
        return
    _append(s, REQUEST_TAB, [
        [r["id"], r["created_at"].strftime("%Y-%m-%d %H:%M"), REQUEST_KINDS[r["kind"]], r["cafeteria"], "", r["content"], "식당웹",
         REQUEST_LABELS[r["status"]]]
        for r in requests
    ])


def set_request_status(rid, status):
    """시트에서 그 요청 줄의 상태 칸을 바꾼다 (디스코드에서 처리했을 때). 실패해도 넘어간다 (다음 동기화 때 다시 쓴다)."""
    try:
        s = _session()
        if s and _put_status(s, REQUEST_TAB, rid, REQUEST_LABELS[status]):
            with connect() as db:
                _mark_written(db, "owner_requests", rid, status)
    except Exception:
        log.exception("구글 시트 상태 바꾸기 실패 (%s 탭)", REQUEST_TAB)


def sync_requests(db):
    """시트에서 관리자가 고른 요청 상태(접수·처리 중·완료)를 DB에 옮기고(디스코드 상태를 못 쓴 줄은 거꾸로), 시트에 빠진 요청을 다시 추가한다."""
    seen = _sync_status(db, "owner_requests", [REQUEST_TAB], REQUEST_STATUSES, REQUEST_LABELS, "handled_at")
    if seen is None:
        return
    append_requests(db.execute(f"{REQUEST_ROW_SQL} WHERE r.id <> ALL(%s) AND r.created_at < now() - interval '1 minute' ORDER BY r.id",
                               (seen,)).fetchall())
