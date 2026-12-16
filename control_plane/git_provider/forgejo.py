"""Forgejo Git host provider built on `control_plane.clients.forgejo`."""

from typing import Any

from control_plane.clients import forgejo as forgejo_client
from control_plane.git_provider.protocol import Row


class ForgejoProvider:
    """Read pull requests, reviews, checks, and files from a Forgejo server."""

    def __init__(
        self,
        origin: str,
        token: str,
        *,
        client: forgejo_client.ForgejoClient | None = None,
        **options: Any,
    ) -> None:
        self.client = client or forgejo_client.ForgejoClient(origin, token, **options)

    def list_open_pulls(self, owner: str, repo: str) -> list[Row]:
        rows = forgejo_client.paginate(
            self.client, f"/repos/{owner}/{repo}/pulls?state=open"
        )
        return [row for row in rows if isinstance(row, dict)]

    def get_pull(self, owner: str, repo: str, number: int) -> Row:
        result = self.client.call(f"/repos/{owner}/{repo}/pulls/{number}")
        if not isinstance(result, dict):
            raise ValueError("Forgejo pull response must be a JSON object")
        return result

    def list_reviews(self, owner: str, repo: str, number: int) -> list[Row]:
        rows = forgejo_client.paginate(
            self.client, f"/repos/{owner}/{repo}/pulls/{number}/reviews"
        )
        return [row for row in rows if isinstance(row, dict)]

    def list_statuses(self, owner: str, repo: str, sha: str) -> list[Row]:
        rows = forgejo_client.paginate(
            self.client, f"/repos/{owner}/{repo}/commits/{sha}/statuses"
        )
        return [row for row in rows if isinstance(row, dict)]

    def get_combined_status(self, owner: str, repo: str, sha: str) -> Row:
        result = self.client.call(f"/repos/{owner}/{repo}/commits/{sha}/status")
        if not isinstance(result, dict):
            return {"statuses": []}
        return result

    def list_files(self, owner: str, repo: str, number: int) -> list[Row]:
        rows = forgejo_client.paginate(
            self.client, f"/repos/{owner}/{repo}/pulls/{number}/files"
        )
        return [row for row in rows if isinstance(row, dict)]
