"""Repository rules use staffing metadata, not model placement."""

import json
from pathlib import Path
from typing import Any, cast

import pytest

from control_plane.sandbox import (
    access_check,
    board,
    delivery,
    forge,
    forge_access_config,
    guest,
    install,
    lead_access,
    repository_access,
    team,
)
from control_plane.sandbox.services import Api, ApiError


def test_explicit_repository_rules_and_default():
    assert forge_access_config.parse({}) == {}
    conf = forge_access_config.parse(
        {
            "access": {
                "repositories": {
                    "app": {"developer": ["builder"]},
                    "data": {
                        "reviewer": ["builder"],
                        "identities": {"developer": ["lead"]},
                    },
                }
            }
        }
    )["access"]
    rules = conf["repositories"]
    grants = forge_access_config.policy.agent_grants
    repository_access.validate_aliases(conf, {"app", "data"})
    assert grants(rules, rules, {"campoRole": "builder"}) == {
        "app": "developer",
        "data": "reviewer",
    }
    assert grants(rules, rules, {"campoIdentity": "lead"}) == {"data": "developer"}
    assert grants(rules, rules, {"role": "builder", "pool": "builder"}) == {}
    assert grants(None, ["app"], {}) == {"app": "developer"}
    with pytest.raises(ValueError, match=r"explicit forge\.access"):
        repository_access.validate_aliases(None, {"app", "data"})
    with pytest.raises(ValueError, match="exactly one rule"):
        repository_access.validate_aliases(conf, {"app"})


def test_unknown_subjects_are_rejected(tmp_path):
    access = forge_access_config.parse(
        {
            "access": {
                "repositories": {
                    "app": {
                        "developer": ["model-pool"],
                        "identities": {"reviewer": ["missing"]},
                    },
                }
            }
        }
    )["access"]
    agents = [{"metadata": {"campoRole": "builder", "campoIdentity": "dev"}}]
    with pytest.raises(ValueError, match="Unknown Forgejo access subjects"):
        repository_access.validate_subjects(tmp_path, access, agents)


class _FakeForge:
    def __init__(self) -> None:
        self.repos: dict[str, dict[str, object]] = {}
        self.teams: dict[tuple[str, str], int] = {}
        self._next_team = 10

    def object(self, path: str) -> dict[str, object]:
        if path.startswith("/api/v1/repos/"):
            slug = path.removeprefix("/api/v1/repos/")
            if slug in self.repos:
                return self.repos[slug]
            raise ApiError("not found", 404)
        return {}

    def call(
        self, path: str, body: dict[str, Any] | None = None, method: str = "POST"
    ) -> dict[str, Any]:
        if method == "POST" and path == f"/api/v1/orgs/{team.ORGANIZATION}/repos":
            assert body is not None
            slug = f"{team.ORGANIZATION}/{body['name']}"
            row = {
                "full_name": slug,
                "private": body.get("private"),
                "description": body.get("description"),
            }
            self.repos[slug] = row
            return row
        if method == "POST" and path.endswith("/tokens"):
            return {"sha1": "synthetic-operator-token"}
        return {}

    def team_id(self, repo: str, role: str) -> int:
        key = (repo, role)
        if key not in self.teams:
            self.teams[key] = self._next_team
            self._next_team += 1
        return self.teams[key]


def _seed_v1_team(team_dir: Path, company: str, project: str) -> None:
    team_dir.mkdir(parents=True, exist_ok=True)
    (team_dir / team.POLICY).write_text(
        json.dumps({"companyId": company, "projectId": project})
    )
    (team_dir / repository_access.FILE).write_text(
        json.dumps(
            {
                "companies": {
                    company: {
                        project: {
                            "owner": team.ORGANIZATION,
                            "repo": "app",
                            "teams": {"developer": 1},
                        }
                    }
                }
            }
        )
    )


def test_configure_publishes_v2_policy_for_two_repositories(tmp_path, monkeypatch):
    company = "11111111-1111-4111-8111-111111111111"
    project = "22222222-2222-4222-8222-222222222222"
    second_project = "33333333-3333-4333-8333-333333333333"
    team_dir = tmp_path / "team"
    _seed_v1_team(team_dir, company, project)

    fake_forge = _FakeForge()
    agents = [
        {"id": "dev-1", "metadata": {"campoIdentity": "dev", "campoRole": "engineer"}},
        {"id": "qa-1", "metadata": {"campoIdentity": "qa", "campoRole": "qa"}},
        {"id": "lead-1", "metadata": {"campoIdentity": "lead", "campoRole": "lead"}},
    ]
    monkeypatch.setattr(team, "paperclip_owner", lambda *_a: object())
    monkeypatch.setattr(repository_access, "roster", lambda *_a: agents)
    monkeypatch.setattr(repository_access, "connect", lambda *_a, **_kw: second_project)
    monkeypatch.setattr(
        team,
        "repository_team",
        lambda _f, repo, role="developer": fake_forge.team_id(repo, role),
    )
    monkeypatch.setattr(repository_access, "setup_secrets", lambda *_a: None)

    access = forge_access_config.parse(
        {
            "access": {
                "repositories": {
                    "app": {"developer": ["engineer"], "reviewer": ["qa"]},
                    "data": {
                        "developer": ["qa"],
                        "reviewer": ["engineer"],
                        "identities": {"developer": ["lead"]},
                    },
                }
            }
        }
    )["access"]

    repository_access.configure(team_dir, cast(Api, fake_forge), access, adding="data")
    saved = json.loads((team_dir / repository_access.FILE).read_text())

    assert saved["version"] == 2
    assert saved["primaryRepository"] == "app"
    assert (
        saved["negativeRepository"]
        == f"{team.ORGANIZATION}/{forge_access_config.PROBE}"
    )
    assert saved["companies"][company][project]["teams"] == {
        "developer": fake_forge.teams[("app", "developer")],
        "reviewer": fake_forge.teams[("app", "reviewer")],
    }
    assert saved["companies"][company][second_project]["teams"] == {
        "developer": fake_forge.teams[("data", "developer")],
        "reviewer": fake_forge.teams[("data", "reviewer")],
    }
    assert saved["agents"][company] == {
        "dev-1": {
            f"{team.ORGANIZATION}/app": "developer",
            f"{team.ORGANIZATION}/data": "reviewer",
        },
        "qa-1": {
            f"{team.ORGANIZATION}/app": "reviewer",
            f"{team.ORGANIZATION}/data": "developer",
        },
        "lead-1": {f"{team.ORGANIZATION}/data": "developer"},
    }


def test_apply_sandbox_rotates_single_repo_to_v2_and_refreshes_agents(
    tmp_path, monkeypatch
):
    company = "11111111-1111-4111-8111-111111111111"
    project = "22222222-2222-4222-8222-222222222222"
    private = tmp_path / "private"
    team_dir = private / "team"
    _seed_v1_team(team_dir, company, project)

    fake_forge = _FakeForge()
    agents = [
        {"id": "dev-1", "metadata": {"campoIdentity": "dev", "campoRole": "engineer"}}
    ]
    enrolled: list[str] = []
    docker_calls: list[tuple[str, ...]] = []

    monkeypatch.setattr(install, "PRIVATE", private)
    monkeypatch.setattr(guest, "model_only", lambda _req: None)
    monkeypatch.setattr(guest, "inventory", lambda: {})
    monkeypatch.setattr(delivery, "apply_guest", lambda *_a: None)
    timers = []
    monkeypatch.setattr(access_check, "apply", lambda *a: timers.append(a))
    monkeypatch.setattr(board, "configure", lambda *_a: None)
    monkeypatch.setattr(forge, "local_forge", lambda _port: fake_forge)
    monkeypatch.setattr(team, "paperclip_owner", lambda *_a: object())
    monkeypatch.setattr(repository_access, "roster", lambda *_a: agents)
    monkeypatch.setattr(repository_access, "setup_secrets", lambda *_a: None)
    monkeypatch.setattr(
        team,
        "repository_team",
        lambda _f, repo, role="developer": fake_forge.team_id(repo, role),
    )
    monkeypatch.setattr(
        lead_access, "enroll", lambda _dir, _f, repo: enrolled.append(repo)
    )
    monkeypatch.setattr(repository_access, "container", lambda *_a: "paperclip-server")

    def _fake_docker(*args: str) -> str:
        docker_calls.append(args)
        return ""

    monkeypatch.setattr(repository_access, "docker", _fake_docker)
    grants_dir = team_dir / "grants"
    grants_dir.mkdir(mode=0o700)

    access = forge_access_config.parse(
        {"access": {"repositories": {"app": {"developer": ["engineer"]}}}}
    )["access"]
    guest.apply_sandbox(
        "model",
        {"ports": {"forgejo": 33689}, "forge_access": access, "board": False},
    )

    saved = json.loads((team_dir / repository_access.FILE).read_text())
    assert saved["version"] == 2
    assert saved["agents"][company] == {
        "dev-1": {f"{team.ORGANIZATION}/app": "developer"}
    }
    assert enrolled == ["app"]
    assert timers == [(private, 33689)]
    owner = grants_dir.stat()
    assert docker_calls == [
        (
            "exec",
            "-u",
            f"{owner.st_uid}:{owner.st_gid}",
            "paperclip-server",
            "python3",
            "/app/server/campo-plugins/forgejo-agent-access/reconcile.py",
            "--refresh",
            "--policy",
            "/etc/paperclip/forgejo-agent-access.json",
        )
    ]


def test_refresh_refuses_when_grants_state_directory_is_missing(tmp_path, monkeypatch):
    team_dir = tmp_path / "team"
    team_dir.mkdir()
    (team_dir / repository_access.FILE).write_text(json.dumps({"version": 2}))
    monkeypatch.setattr(team, "admitted_repository", lambda _dir: "app")
    monkeypatch.setattr(lead_access, "enroll", lambda _dir, _f, _repo: None)
    with pytest.raises(RuntimeError, match="grant state directory is missing"):
        repository_access.refresh(team_dir, Api("http://127.0.0.1:33689"))


def test_refresh_refuses_when_grants_state_directory_is_symlink(tmp_path, monkeypatch):
    team_dir = tmp_path / "team"
    team_dir.mkdir()
    target = tmp_path / "outside"
    target.mkdir()
    (team_dir / "grants").symlink_to(target)
    (team_dir / repository_access.FILE).write_text(json.dumps({"version": 2}))
    monkeypatch.setattr(team, "admitted_repository", lambda _dir: "app")
    monkeypatch.setattr(lead_access, "enroll", lambda _dir, _f, _repo: None)
    with pytest.raises(RuntimeError, match="grant state directory is missing"):
        repository_access.refresh(team_dir, Api("http://127.0.0.1:33689"))
