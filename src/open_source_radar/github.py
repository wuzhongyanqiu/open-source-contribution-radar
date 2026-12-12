from __future__ import annotations

import base64
import json
import subprocess
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from .models import AccountRepository, IssueCandidate, RepositoryCandidate


class GithubError(RuntimeError):
    pass


class GithubClient:
    def __init__(self, executable: str = "gh", search_interval_seconds: float = 3.0) -> None:
        self.executable = executable
        self.search_interval_seconds = search_interval_seconds
        self._last_search_request = 0.0

    def request(self, endpoint: str, fields: Optional[Dict[str, str]] = None) -> Any:
        if endpoint.startswith("search/"):
            elapsed = time.monotonic() - self._last_search_request
            if self._last_search_request and elapsed < self.search_interval_seconds:
                time.sleep(self.search_interval_seconds - elapsed)
        command = [self.executable, "api", "--method", "GET", "--hostname", "github.com", endpoint]
        for key, value in (fields or {}).items():
            command.extend(["-f", f"{key}={value}"])
        try:
            result = subprocess.run(command, check=False, capture_output=True, text=True, timeout=45)
        except subprocess.TimeoutExpired as error:
            raise GithubError(f"GitHub request timed out for {endpoint}") from error
        if endpoint.startswith("search/"):
            self._last_search_request = time.monotonic()
        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip() or "unknown gh error"
            raise GithubError(f"GitHub request failed for {endpoint}: {detail}")
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise GithubError(f"GitHub returned invalid JSON for {endpoint}") from error

    def search_repositories(self, query: str, limit: int) -> list[RepositoryCandidate]:
        payload = self.request(
            "search/repositories",
            {"q": query, "sort": "updated", "order": "desc", "per_page": str(limit)},
        )
        if payload.get("incomplete_results"):
            raise GithubError("GitHub repository search returned incomplete results")
        return [self._repository(item) for item in payload.get("items", [])]

    def get_repository(self, full_name: str) -> RepositoryCandidate:
        return self._repository(self.request(f"repos/{full_name}"))

    def search_issues(self, query: str, limit: int) -> list[tuple[str, IssueCandidate]]:
        payload = self.request(
            "search/issues",
            {"q": query, "sort": "updated", "order": "desc", "per_page": str(limit)},
        )
        if payload.get("incomplete_results"):
            raise GithubError("GitHub issue search returned incomplete results")
        results = []
        for item in payload.get("items", []):
            repository_url = str(item.get("repository_url") or "")
            marker = "/repos/"
            if marker not in repository_url:
                continue
            full_name = repository_url.split(marker, 1)[1]
            results.append((full_name, self._issue(item)))
        return results

    def recent_merge_stats(self, full_name: str, window_days: int = 30) -> tuple[int, int]:
        """(external merges, total human merges) inside the window.

        This is the farm filter: a repository whose recent merges are nearly all
        the maintainer's own work is a self-driven issue queue, not an opening
        for outside contributors. Bot merges are excluded from both numbers so a
        dependabot-heavy repository cannot dilute the ratio. Search API is
        throttled by ``request`` itself.
        """
        owner = full_name.split("/", 1)[0].lower()
        since = (datetime.now(timezone.utc) - timedelta(days=window_days)).date().isoformat()
        query = f"repo:{full_name} is:pr is:merged merged:>={since}"
        external = 0
        total = 0
        for page in (1, 2):
            payload = self.request(
                "search/issues",
                {"q": query, "sort": "updated", "order": "desc", "per_page": "100", "page": str(page)},
            )
            if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
                raise GithubError("GitHub merge search returned invalid results")
            if payload.get("incomplete_results"):
                raise GithubError("GitHub merge search returned incomplete results")
            items = payload["items"]
            for item in items:
                login = str(((item.get("user") or {}).get("login")) or "").lower()
                if not login:
                    continue
                if login.endswith("[bot]") or login.endswith("-bot") or login in {"github-actions", "dependabot"}:
                    continue
                total += 1
                if login != owner:
                    external += 1
            if len(items) < 100:
                break
        return external, total

    def unassigned_open_issues(self, full_name: str, limit: int = 50) -> list[IssueCandidate]:
        """Open issues with no assignee, regardless of labels.

        Issue discovery through search needs a query, and the queries we use are
        label-scoped, so a repository whose actionable issues carry no
        "good first issue"/"help wanted" label is invisible to that path. This
        per-repository call closes that gap for the candidates we already
        shortlisted: one request per repository instead of one global query.
        """
        owner, name = full_name.split("/", 1)
        items = self.request(
            f"repos/{quote(owner)}/{quote(name)}/issues"
            f"?state=open&assignee=none&sort=updated&direction=desc&per_page={max(1, min(100, limit))}"
        )
        issues: list[IssueCandidate] = []
        if not isinstance(items, list):
            raise GithubError("GitHub issue list returned invalid results")
        for item in items:
            if not isinstance(item, dict) or item.get("pull_request"):
                continue
            try:
                issues.append(self._issue(item))
            except (KeyError, TypeError, ValueError):
                continue
        return issues

    def count_recent_external_merges(self, full_name: str, window_days: int = 30) -> int:
        """External merges only; see ``recent_merge_stats`` for the total."""
        return self.recent_merge_stats(full_name, window_days)[0]

    def enrich(self, candidate: RepositoryCandidate) -> RepositoryCandidate:
        owner, name = candidate.full_name.split("/", 1)
        root = self.request(f"repos/{quote(owner)}/{quote(name)}/contents")
        names = {str(item.get("name", "")).lower() for item in root if isinstance(item, dict)}
        candidate.has_contributing = any(name.startswith("contributing") for name in names)
        candidate.has_ci = any(name.startswith((".travis", "azure-pipelines")) for name in names)
        # A .github directory may contain only templates or funding metadata.
        # Award policy/CI signals only for concrete files, and propagate API failures.
        if ".github" in names:
            entries = self.request(f"repos/{quote(owner)}/{quote(name)}/contents/.github")
            github_names = {str(item.get("name", "")).lower(): item.get("type") for item in entries}
            candidate.has_contributing |= any(path.startswith("contributing") and kind == "file" for path, kind in github_names.items())
            if github_names.get("workflows") == "dir":
                workflows = self.request(f"repos/{quote(owner)}/{quote(name)}/contents/.github/workflows")
                candidate.has_ci |= any(item.get("type") == "file" and str(item.get("name", "")).lower().endswith((".yml", ".yaml")) for item in workflows)
        candidate.has_tests = any(name in names for name in ("test", "tests", "spec", "specs"))
        return candidate

    def list_account_repositories(self, owner: str) -> list[AccountRepository]:
        authenticated = self.request("user")
        is_self = str(authenticated.get("login", "")).lower() == owner.lower()
        page = 1
        repositories: list[AccountRepository] = []
        while True:
            endpoint = "user/repos" if is_self else f"users/{quote(owner)}/repos"
            fields = {
                "sort": "pushed",
                "direction": "desc",
                "per_page": "100",
                "page": str(page),
            }
            fields["affiliation" if is_self else "type"] = "owner"
            payload = self.request(
                endpoint,
                fields,
            )
            repositories.extend(self._account_repository(item) for item in payload)
            if len(payload) < 100:
                return repositories
            page += 1

    def read_text_file(self, full_name: str, path: str) -> Optional[str]:
        try:
            payload = self.request(f"repos/{full_name}/contents/{quote(path)}")
        except GithubError:
            return None
        encoded = payload.get("content") if isinstance(payload, dict) else None
        if not encoded:
            return None
        return base64.b64decode(encoded).decode("utf-8", errors="replace")

    @staticmethod
    def _issue(item: dict[str, Any]) -> IssueCandidate:
        return IssueCandidate(
            number=int(item["number"]),
            title=str(item.get("title") or ""),
            url=str(item.get("html_url") or ""),
            labels=[str(value.get("name")) for value in item.get("labels", []) if value.get("name")],
            created_at=str(item.get("created_at") or ""),
            updated_at=str(item.get("updated_at") or ""),
        )

    @staticmethod
    def _repository(item: dict[str, Any]) -> RepositoryCandidate:
        license_value = item.get("license") or {}
        return RepositoryCandidate(
            full_name=str(item["full_name"]),
            url=str(item["html_url"]),
            description=str(item.get("description") or ""),
            language=str(item.get("language") or ""),
            topics=[str(topic) for topic in item.get("topics", [])],
            stars=int(item.get("stargazers_count") or 0),
            forks=int(item.get("forks_count") or 0),
            open_issues=int(item.get("open_issues_count") or 0),
            pushed_at=str(item.get("pushed_at") or ""),
            created_at=str(item.get("created_at") or ""),
            license_id=str(license_value.get("spdx_id") or ""),
            archived=bool(item.get("archived")),
            fork=bool(item.get("fork")),
        )

    @staticmethod
    def _account_repository(item: dict[str, Any]) -> AccountRepository:
        license_value = item.get("license") or {}
        return AccountRepository(
            name=str(item["name"]),
            url=str(item["html_url"]),
            description=str(item.get("description") or ""),
            private=bool(item.get("private")),
            fork=bool(item.get("fork")),
            archived=bool(item.get("archived")),
            size_kb=int(item.get("size") or 0),
            stars=int(item.get("stargazers_count") or 0),
            forks=int(item.get("forks_count") or 0),
            pushed_at=str(item.get("pushed_at") or ""),
            created_at=str(item.get("created_at") or ""),
            open_issues=int(item.get("open_issues_count") or 0),
            license_id=str(license_value.get("spdx_id") or ""),
            default_branch=str(item.get("default_branch") or "main"),
        )
