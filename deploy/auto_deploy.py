#!/usr/bin/env python3
"""두 저장소의 main에 새 커밋이 있고 CI가 통과했으면 배포하고, 결과를 디스코드에 알린다. 서버의 cron이 1분마다 실행한다.

배포에 실패하면 이전 커밋으로 되돌리고, 그 커밋은 다시 시도하지 않는다 (고친 커밋이 병합되면 다시 배포한다).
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

    # 새 코드가 DB를 바꿀 수 있으니 먼저 백업한다
    ok = run("backup.sh")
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

    for repo, old, new in targets:
        failed[repo].write_text(new)
        git(repo, "reset", "-q", "--hard", old)
    back = "이전 버전으로 되돌렸어요" if run("deploy.sh", NO_PULL="1") else "⚠️ 이전 버전으로도 못 되돌렸어요. 서버를 확인해 주세요"
    for repo, _, new in targets:
        notify(f"❌ **{REPOS[repo]} 배포 실패** · {back}\n{describe(repo, new)}")


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)
    with open(ROOT / ".deploy.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit()  # 앞의 배포가 아직 끝나지 않았다
        main()
