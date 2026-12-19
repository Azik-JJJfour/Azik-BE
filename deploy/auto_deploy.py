#!/usr/bin/env python3
"""두 저장소의 main에 새 커밋이 있고 CI가 통과했으면 배포하고, 결과를 디스코드에 알린다. 서버의 cron이 1분마다 실행한다.

배포에 실패하면 이전 커밋으로 되돌리고, 그 커밋은 다시 시도하지 않는다 (고친 커밋이 병합되면 다시 배포한다).
새 코드가 켜지면서 DB 구조(표·칸·제약)를 바꿨으면 이전 코드가 깨질 수 있어서, DB도 배포 직전 백업으로 되돌린다.
"""
import fcntl
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(os.environ.get("AZIK_ROOT", "/opt/azik"))
ORG = "Azik-JJJfour"
REPOS = {"Azik-BE": "BE", "Azik-MCP": "MCP"}
DEPLOY_TIMEOUT = 15 * 60


def git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", ROOT / repo, *args], check=True, capture_output=True, text=True, timeout=120).stdout.strip()


def ci_result(repo: str, sha: str) -> str:
    """CI의 test 결과. success · failure · pending(아직 도는 중이거나 확인 못 함)"""
    url = f"https://api.github.com/repos/{ORG}/{repo}/commits/{sha}/check-runs?check_name=test"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "azik-deploy"}), timeout=15) as r:
            runs = [c for c in json.load(r)["check_runs"] if c["app"]["slug"] == "github-actions"]
    except (OSError, ValueError, KeyError) as e:
        print(f"{repo} CI 확인 실패: {e}")
        return "pending"
    if not runs or any(c["status"] != "completed" for c in runs):
        return "pending"
    return "success" if all(c["conclusion"] == "success" for c in runs) else "failure"


def notify(text: str) -> None:
    """디스코드에 알린다. 알림이 안 되어도 배포는 계속한다."""
    print(text)
    try:
        url = (ROOT / "discord.url").read_text().strip()
        # @everyone 같은 글이 커밋 제목에 있어도 알림이 가지 않게 한다
        body = json.dumps({"content": text[:1900], "allowed_mentions": {"parse": []}}).encode()
        headers = {"Content-Type": "application/json", "User-Agent": "azik-deploy"}  # 기본 이름은 디스코드가 막는다
        urllib.request.urlopen(urllib.request.Request(url, body, headers), timeout=15).close()
    except Exception as e:
        # 오류 글에 주소(비밀)가 섞일 수 있어 종류만 남긴다
        print(f"디스코드 알림 실패: {type(e).__name__}")


def describe(repo: str, sha: str) -> str:
    """"PR 제목 (PR #21)" + 커밋 주소"""
    subject, _, body = git(repo, "log", "-1", "--format=%s%n%b", sha).partition("\n")
    if subject.startswith("Merge pull request #"):
        number = subject.split()[3]
        subject = f"{body.strip().splitlines()[0] if body.strip() else subject} (PR {number})"
    return f"{subject}\n<https://github.com/{ORG}/{repo}/commit/{sha}>"


DB_EXEC = ["docker", "exec", "-i", "azik-db-1"]
COMPOSE = ["docker", "compose", "--env-file", "db.env", "-f", "Azik-BE/deploy/compose.yaml"]
# 이전 코드가 쓰는 표·칸·제약. 배포 전후를 비교해 새 코드가 DB 구조를 바꿨는지 본다 (색인은 이전 코드를 깨지 않아 뺀다)
SCHEMA_SQL = """SELECT table_name || '.' || column_name || ' ' || data_type || ' ' || is_nullable || ' ' || coalesce(column_default, '')
                FROM information_schema.columns WHERE table_schema = 'public'
                UNION ALL
                SELECT conrelid::regclass || ' ' || conname || ' ' || pg_get_constraintdef(oid)
                FROM pg_constraint WHERE connamespace = 'public'::regnamespace
                ORDER BY 1"""
# 백업으로 되돌리는 명령. public 을 통째로 지우고 백업을 다시 넣는다 (새 코드가 만든 표까지 지워진다).
# 백업을 끝까지 읽은 뒤에만 DB에 넣는다 (깨진 백업을 읽다 멈추면, 지운 뒤 반만 채운 채로 저장될 수 있어서).
# 넣는 것은 한 트랜잭션이라 중간에 실패하면 아무것도 바뀌지 않는다
RESTORE_SH = ('pg_restore -f /tmp/restore.sql'
              ' && { echo "DROP SCHEMA public CASCADE; CREATE SCHEMA public;"; cat /tmp/restore.sql; }'
              ' | psql -U azik -d azik -X -q -o /dev/null -v ON_ERROR_STOP=1 --single-transaction;'
              ' s=$?; rm -f /tmp/restore.sql; exit $s')


def backup() -> Path | None:
    """DB를 백업하고 만든 파일 경로를 돌려준다. 실패하면 None"""
    try:
        out = subprocess.run([ROOT / "Azik-BE/deploy/backup.sh"], stdout=subprocess.PIPE, text=True, timeout=DEPLOY_TIMEOUT, check=True)
        return Path(out.stdout.strip().splitlines()[-1])
    except (OSError, subprocess.SubprocessError, IndexError) as e:
        print(f"backup.sh 실패: {e}")
        return None


def schema() -> str | None:
    """지금 DB 구조. 읽지 못하면 None"""
    try:
        return subprocess.run([*DB_EXEC, "psql", "-U", "azik", "-d", "azik", "-AtX", "-c", SCHEMA_SQL],
                              check=True, capture_output=True, text=True, timeout=120).stdout
    except (OSError, subprocess.SubprocessError) as e:
        print(f"DB 구조 읽기 실패: {e}")
        return None


def restore(dump: Path) -> bool:
    """DB를 백업 파일로 되돌린다. 되돌리는 동안 DB에 쓰지 않게 백엔드를 먼저 멈춘다 (이어서 deploy.sh 가 다시 띄운다)"""
    try:
        subprocess.run([*COMPOSE, "stop", "be"], cwd=ROOT, check=True, timeout=300)
        with open(dump, "rb") as f:
            subprocess.run([*DB_EXEC, "sh", "-c", RESTORE_SH], stdin=f, check=True, timeout=DEPLOY_TIMEOUT)
        return True
    except (OSError, subprocess.SubprocessError) as e:
        print(f"DB 되돌리기 실패: {e}")
        return False


def run(script: str, **env: str) -> bool:
    try:
        return subprocess.run([ROOT / "Azik-BE/deploy" / script], env=os.environ | env, timeout=DEPLOY_TIMEOUT).returncode == 0
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"{script} 실패: {e}")
        return False


def main() -> None:
    failed = {repo: ROOT / f".failed-{repo}" for repo in REPOS}  # 다시 시도하지 않을 커밋
    targets = []  # (저장소, 지금 커밋, 새 커밋)
    for repo in REPOS:
        git(repo, "fetch", "-q", "origin", "main")
        old, new = git(repo, "rev-parse", "HEAD"), git(repo, "rev-parse", "origin/main")
        if old == new or (failed[repo].exists() and failed[repo].read_text() == new):
            continue
        result = ci_result(repo, new)
        if result == "failure":
            failed[repo].write_text(new)
            notify(f"❌ **{REPOS[repo]} 배포 안 함** · 테스트가 실패했어요\n{describe(repo, new)}")
        elif result == "success":
            targets.append((repo, old, new))
    if not targets:
        return

    # 새 코드가 DB를 바꿀 수 있으니 먼저 백업하고, 바꿨는지 알 수 있게 지금 구조를 적어 둔다
    dump = backup()
    before = schema() if dump else None
    ok = before is not None
    if ok:
        try:
            for repo, _, new in targets:
                git(repo, "merge", "-q", "--ff-only", new)
            ok = run("deploy.sh", NO_PULL="1")
        except subprocess.CalledProcessError as e:
            print(e.stderr)
            ok = False
    if ok:
        for repo, _, new in targets:
            notify(f"✅ **{REPOS[repo]} 배포 완료** · {describe(repo, new)}")
        return

    db_note = ""
    # 새 코드를 띄우려 했고 그 사이 DB 구조가 바뀌었으면(읽지 못해도) 이전 코드가 깨지지 않게 DB도 되돌린다.
    # 구조가 그대로면 이전 코드가 그대로 돌아가므로, 배포하는 동안 들어온 의견을 잃지 않게 DB는 그대로 둔다
    if before is not None and schema() != before:
        db_note = ("\nDB도 배포 직전 백업으로 되돌렸어요. 배포하던 몇 분 사이에 들어온 의견 등은 사라졌을 수 있어요"
                   if restore(dump) else "\n⚠️ 새 코드가 DB 구조를 바꿨는데 DB를 되돌리지 못했어요. 서버를 확인해 주세요")
    for repo, old, new in targets:
        failed[repo].write_text(new)
        git(repo, "reset", "-q", "--hard", old)
    back = "이전 버전으로 되돌렸어요" if run("deploy.sh", NO_PULL="1") else "⚠️ 이전 버전으로도 못 되돌렸어요. 서버를 확인해 주세요"
    for repo, _, new in targets:
        notify(f"❌ **{REPOS[repo]} 배포 실패** · {back}{db_note}\n{describe(repo, new)}")


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)
    with open(ROOT / ".deploy.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit()  # 앞의 배포가 아직 끝나지 않았다
        main()
