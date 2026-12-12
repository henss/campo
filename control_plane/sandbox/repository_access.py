"""Admit one workspace per repository and publish the company grant policy."""

import json
import secrets
from pathlib import Path
from typing import Any

from control_plane.sandbox import forge_access_config as config
from control_plane.sandbox import organization, staffing, team
from control_plane.sandbox.services import (
    Api,
    ApiError,
    container,
    docker,
    find_or_create,
)
from control_plane.sandbox.settings import atomic_json

FILE = "forgejo-agent-access.json"


def read(directory: Path) -> dict[str, Any]:
    path = directory / FILE
    return json.loads(path.read_text()) if path.is_file() else {}


def saved(directory: Path) -> dict[str, Any] | None:
    return read(directory).get("access")


def aliases(directory: Path) -> set[str]:
    return {
        row["repo"]
        for projects in read(directory).get("companies", {}).values()
        for row in projects.values()
    }


def validate_aliases(access: dict[str, Any] | None, admitted: set[str]) -> None:
    if len(admitted) > config.policy.MAX_REPOSITORIES:
        raise ValueError("At most 20 repositories can be admitted to the team.")
    rules = (access or {}).get("repositories")
    if rules is None:
        if len(admitted) > 1:
            raise ValueError(
                "Multiple repositories require explicit forge.access rules."
            )
    elif set(rules) != admitted:
        raise ValueError(
            "forge.access needs exactly one rule per admitted repository alias."
        )


def validate_subjects(
    directory: Path, access: dict[str, Any] | None, agents: list[dict[str, Any]]
) -> None:
    rules = (access or {}).get("repositories")
    if rules is None:
        return
    seed_file = directory / organization.SEED
    seed = json.loads(seed_file.read_text()) if seed_file.is_file() else {}
    identities = staffing.declared_roles(seed) | {"lead": "lead"}
    for agent in agents:
        metadata = agent.get("metadata") or {}
        identity = metadata.get("campoIdentity")
        role = metadata.get("campoRole")
        if isinstance(identity, str) and isinstance(role, str):
            identities[identity] = role
    roles = set(identities.values())
    for rule in rules.values():
        for role in config.ROLES:
            unknown = set(rule[role]) - roles | (
                set(rule["identities"].get(role, [])) - identities.keys()
            )
            if unknown:
                raise ValueError(
                    "Unknown Forgejo access subjects: " + ", ".join(sorted(unknown))
                )


def roster(managed: dict[str, Any], paperclip: Api) -> list[dict[str, Any]]:
    company = managed["companyId"]
    lead = paperclip.object(f"/api/projects/{managed['projectId']}").get("leadAgentId")
    return [
        agent
        for agent in paperclip.call(f"/api/companies/{company}/agents")
        if agent.get("lifecycleState") not in ("terminated", "terminating")
        and (
            agent["id"] == lead
            or (agent.get("adapterConfig") or {}).get("managedProfile") is True
        )
    ]


def connect(
    paperclip: Api, company: str, project: str, repository: str, *, primary: bool
) -> str:
    if not primary:
        project = find_or_create(
            paperclip,
            f"/api/companies/{company}/projects",
            "Repository: " + repository,
            {},
        )["id"]
    workspace = f"/api/projects/{project}/workspaces"
    url = f"{team.GIT_ORIGIN}/{team.ORGANIZATION}/{repository}.git"
    rows = paperclip.call(workspace)
    if rows:
        if len(rows) != 1 or rows[0]["repoUrl"] != url or rows[0]["repoRef"] != "main":
            raise RuntimeError(
                "The Paperclip project already has a different workspace."
            )
    else:
        paperclip.call(
            workspace,
            {
                "name": repository,
                "sourceType": "git_repo",
                "repoUrl": url,
                "repoRef": "main",
                "defaultRef": "main",
                "isPrimary": True,
            },
        )
    return project


def setup(directory: Path, forge: Api) -> str:
    """Ensure the private probe repository exists for negative token checks.

    Token isolation checks (`tokens.usable`) rely on Forgejo returning HTTP 404
    (not 200 or 403) when a repository-scoped token queries a private repository
    outside its grant list. If a future Forgejo release changes unauthorized
    private-repo responses from 404 to 403, re-test `tests/forgejo/test_agent_access.py`
    against that Forgejo version and update `tokens.usable` accordingly.
    """
    full_name = f"{team.ORGANIZATION}/{config.PROBE}"
    endpoint = "/api/v1/repos/" + full_name
    marker = "Campo managed repository access probe"
    try:
        row = forge.object(endpoint)
    except ApiError as error:
        if error.status != 404:
            raise
        row = forge.call(
            f"/api/v1/orgs/{team.ORGANIZATION}/repos",
            {
                "name": config.PROBE,
                "private": True,
                "description": marker,
                "auto_init": False,
            },
        )
    if (
        row.get("description") != marker
        or row.get("private") is not True
        or row.get("full_name") != full_name
    ):
        raise RuntimeError(
            "The Forgejo access probe repository is not private or has an ownership conflict."
        )
    return full_name


def setup_secrets(directory: Path, forge: Api) -> None:
    operator = directory / "secrets/operator"
    if not operator.is_file():
        token = forge.call(
            "/api/v1/users/owner/tokens",
            {
                "name": "campo-managed-repository-access",
                "scopes": ["all"],
            },
        )
        operator.write_text(token["sha1"] + "\n")
        operator.chmod(0o600)
    seed = directory / "secrets/seed"
    if not seed.is_file():
        seed.write_text(secrets.token_hex(32) + "\n")
        seed.chmod(0o600)


def configure(
    directory: Path,
    forge: Api,
    access: dict[str, Any] | None,
    adding: str | None = None,
) -> None:
    managed = json.loads((directory / team.POLICY).read_text())
    company, project = managed["companyId"], managed["projectId"]
    existing = read(directory)
    projects = existing.get("companies", {}).get(company, {})
    repositories = {row["repo"] for row in projects.values()}
    if adding:
        if adding == config.PROBE:
            raise ValueError("This repository alias is reserved for the access check.")
        repositories.add(adding)
    validate_aliases(access, repositories)
    paperclip = team.paperclip_owner(directory, managed)
    agents = roster(managed, paperclip)
    validate_subjects(directory, access, agents)
    if not repositories:
        return
    if adding and adding not in {row["repo"] for row in projects.values()}:
        bound = connect(paperclip, company, project, adding, primary=not projects)
        projects[bound] = {"owner": team.ORGANIZATION, "repo": adding}
    setup_secrets(directory, forge)
    common = {
        "forgejoOrigin": team.FORGE_ORIGIN,
        "gitOrigin": team.GIT_ORIGIN,
        "operatorTokenFile": "/etc/paperclip/secrets/operator",
        "setupSeedFile": "/etc/paperclip/secrets/seed",
        "hermesPolicyFile": f"/etc/paperclip/{team.POLICY}",
        "hermesRuntimeRegistryFile": f"/etc/paperclip/{team.REGISTRY}",
        "stateDirectory": "/var/lib/campo/forgejo-access",
        "companies": {company: projects},
    }
    probe = setup(directory, forge)
    for row in projects.values():
        row["teams"] = {
            role: team.repository_team(forge, row["repo"], role)
            for role in sorted(config.ROLES)
        }
    targets = {f"{team.ORGANIZATION}/{alias}" for alias in repositories}
    configured = (access or {}).get("repositories")
    rules = (
        None
        if configured is None
        else {
            f"{team.ORGANIZATION}/{alias}": rule for alias, rule in configured.items()
        }
    )
    atomic_json(
        directory / FILE,
        {
            "version": 2,
            "access": access,
            "negativeRepository": probe,
            "primaryRepository": projects[project]["repo"],
            **common,
            "rules": {company: rules},
            "agents": {
                company: {
                    agent["id"]: config.policy.agent_grants(
                        rules, targets, agent.get("metadata") or {}
                    )
                    for agent in agents
                }
            },
        },
    )


def refresh(directory: Path, forge: Api) -> None:
    """Reconcile slot grants in the server namespace where the dashboards are bound."""
    from control_plane.sandbox import lead_access

    repository = team.admitted_repository(directory)
    if not repository:
        return
    lead_access.enroll(directory, forge, repository)
    if read(directory).get("version") != 2:
        return
    # Run as the account that owns `team/grants` (mounted as
    # `/var/lib/campo/forgejo-access` by `team.py`). `docker exec` defaults to
    # container root (uid 0), which `reconcile.py` rejects to keep grant state
    # private to the Paperclip lifecycle user. This relies on the sandbox guest
    # Docker daemon sharing the host uid namespace (no userns-remap); test under
    # userns-remap or a different lifecycle uid before changing this `-u` value.
    # Refuse if `grants` is absent or a symlink instead of guessing a parent.
    state = directory / "grants"
    if not state.is_dir() or state.is_symlink():
        raise RuntimeError("The Paperclip Forgejo grant state directory is missing.")
    owner = state.stat()
    docker(
        "exec",
        "-u",
        f"{owner.st_uid}:{owner.st_gid}",
        container("paperclip", "server"),
        "python3",
        "/app/server/campo-plugins/forgejo-agent-access/reconcile.py",
        "--refresh",
        "--policy",
        "/etc/paperclip/forgejo-agent-access.json",
    )
