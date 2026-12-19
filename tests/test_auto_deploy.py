"""deploy/auto_deploy.py: 배포가 실패했을 때 DB를 되돌릴지 정하는 흐름. 서버 명령(git·docker)은 흉내 낸다."""
import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("auto_deploy", Path(__file__).parent.parent / "deploy" / "auto_deploy.py")
auto_deploy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(auto_deploy)


@pytest.fixture
def server(monkeypatch, tmp_path):
    """Azik-BE에만 새 커밋이 있고 CI가 통과한 서버. deploy_ok로 새 코드 배포의 성공 여부, schemas로 읽힐 DB 구조를 차례로 정한다"""
    s = type("Server", (), {})()
    s.log, s.notes, s.deploy_ok, s.schemas = [], [], True, ["구조1", "구조1"]

    def git(repo, *args):
        s.log.append(("git", repo, *args))
        return {"HEAD": "old", "origin/main": "new" if repo == "Azik-BE" else "old"}.get(args[-1], "")

    def run(script, **env):
        s.log.append(("run", script))
        # 처음 deploy.sh는 새 코드, 다음은 되돌린 이전 코드 (늘 성공)
        return s.deploy_ok if sum(1 for e in s.log if e == ("run", "deploy.sh")) == 1 else True

    monkeypatch.setattr(auto_deploy, "ROOT", tmp_path)
    monkeypatch.setattr(auto_deploy, "git", git)
    monkeypatch.setattr(auto_deploy, "run", run)
    monkeypatch.setattr(auto_deploy, "ci_result", lambda repo, sha: "success")
    monkeypatch.setattr(auto_deploy, "describe", lambda repo, sha: sha)
    monkeypatch.setattr(auto_deploy, "notify", s.notes.append)
    monkeypatch.setattr(auto_deploy, "backup", lambda: s.log.append(("backup",)) or Path("/backups/a.dump"))
    monkeypatch.setattr(auto_deploy, "schema", lambda: s.schemas.pop(0))
    monkeypatch.setattr(auto_deploy, "restore", lambda dump: s.log.append(("restore", dump)) or True)
    return s


def test_success_keeps_db(server):
    auto_deploy.main()
    assert not [e for e in server.log if e[0] == "restore"]
    assert "배포 완료" in server.notes[0]


def test_failed_deploy_with_schema_change_restores_db_before_old_code(server):
    server.deploy_ok, server.schemas = False, ["구조1", "구조2"]
    auto_deploy.main()
    order = [e[0] if e[0] != "git" else e[2] for e in server.log]
    # 백업 → 새 코드 → DB 되돌리기 → 이전 커밋으로 → 이전 코드 띄우기
    assert order[order.index("backup"):] == ["backup", "merge", "run", "restore", "reset", "run"]
    assert ("restore", Path("/backups/a.dump")) in server.log
    assert "DB도 배포 직전 백업으로 되돌렸어요" in server.notes[0]


def test_failed_deploy_without_schema_change_keeps_db(server):
    server.deploy_ok = False
    auto_deploy.main()
    assert not [e for e in server.log if e[0] == "restore"]
    assert "배포 실패" in server.notes[0] and "DB" not in server.notes[0]


def test_unreadable_schema_after_failure_restores_db(server):
    server.deploy_ok, server.schemas = False, ["구조1", None]  # 바뀌었는지 모르면 이전 코드를 위해 되돌린다
    auto_deploy.main()
    assert [e for e in server.log if e[0] == "restore"]


def test_no_backup_means_no_deploy_and_no_restore(server, monkeypatch):
    monkeypatch.setattr(auto_deploy, "backup", lambda: None)
    auto_deploy.main()
    assert ("git", "Azik-BE", "merge", "-q", "--ff-only", "new") not in server.log
    assert not [e for e in server.log if e[0] == "restore"]
