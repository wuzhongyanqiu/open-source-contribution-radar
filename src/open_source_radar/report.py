from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import AccountRepository, RepositoryCandidate


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def write_discovery_report(path: Path, candidates: list[RepositoryCandidate], thresholds: tuple[int, int, int], *, scan_complete: bool = True, max_idle_days: int = 180, maximum_stars: int | None = None, require_external_merge: bool = False, minimum_external_merge_share: float = 0.0) -> None:
    project_threshold, contribution_threshold, minimum_stars = thresholds
    lines = [
        "# Open-source contribution radar",
        "",
        f"Generated: {datetime.now().astimezone().isoformat()}",
        "",
        "Only candidates meeting configured thresholds and recent activity are eligible for agent review. Eligibility is not permission to publish.",
        "" if scan_complete else "**INCOMPLETE SCAN: all contribution decisions are blocked. The previous complete baseline is preserved.**",
        "",
    ]
    for index, candidate in enumerate(candidates, 1):
        eligible = scan_complete and is_eligible(candidate, project_threshold, contribution_threshold, minimum_stars, maximum_stars=maximum_stars, require_external_merge=require_external_merge, minimum_external_merge_share=minimum_external_merge_share, max_idle_days=max_idle_days)
        lines.extend([
            f"## {index}. [{candidate.full_name}]({candidate.url})",
            "",
            f"- Decision: {'BLOCKED_INCOMPLETE_SCAN' if not scan_complete else 'ELIGIBLE_FOR_REVIEW' if eligible else 'OBSERVE'}",
            f"- Project score: {candidate.project_score}/100",
            f"- Contribution score: {candidate.contribution_score}/100",
            f"- Language: {candidate.language or 'unknown'}; stars: {candidate.stars}; forks: {candidate.forks}",
            f"- License: {candidate.license_id or 'unknown'}; last push: {candidate.pushed_at or 'unknown'}",
            f"- External merges ({'checked' if candidate.external_merge_checked else 'unverified'}): "
            f"{candidate.external_merge_count}/{candidate.external_merge_total} "
            f"({external_merge_share(candidate) * 100:.0f}%)",
            f"- Signals: {'; '.join(candidate.reasons)}",
            "",
        ])
        for issue in candidate.issues[:5]:
            lines.append(f"- [#{issue.number} {issue.title}]({issue.url}) ({', '.join(issue.labels)})")
        if candidate.issues:
            lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def write_account_report(path: Path, owner: str, repositories: list[AccountRepository]) -> None:
    lines = [
        f"# GitHub account audit: {owner}",
        "",
        f"Generated: {datetime.now().astimezone().isoformat()}",
        "",
        "Recommendations are read-only. `delete_candidate` never authorizes deletion.",
        "",
        "| Recommendation | Repository | Visibility | Last push | Evidence |",
        "| --- | --- | --- | --- | --- |",
    ]
    order = {"delete_candidate": 0, "archive": 1, "review": 2, "keep": 3}
    repositories.sort(key=lambda item: (order.get(item.recommendation, 9), item.name.lower()))
    for repository in repositories:
        visibility = "private" if repository.private else "public"
        evidence = "; ".join(repository.reasons).replace("|", "\\|")
        lines.append(
            f"| {repository.recommendation} | [{repository.name}]({repository.url}) | {visibility} | "
            f"{repository.pushed_at or 'unknown'} | {evidence} |"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def external_merge_share(candidate: RepositoryCandidate) -> float:
    if candidate.external_merge_total <= 0:
        return 0.0
    return candidate.external_merge_count / candidate.external_merge_total


def is_eligible(candidate: RepositoryCandidate, project_threshold: int, contribution_threshold: int, minimum_stars: int = 0, *, maximum_stars: int | None = None, require_external_merge: bool = False, minimum_external_merge_share: float = 0.0, max_idle_days: int = 180, now: datetime | None = None) -> bool:
    try:
        pushed_at = datetime.fromisoformat(candidate.pushed_at.replace("Z", "+00:00"))
        age = ((now or datetime.now(timezone.utc)) - pushed_at).days
        recently_active = 0 <= age <= max_idle_days
    except (ValueError, TypeError):
        recently_active = False
    within_star_band = candidate.stars >= minimum_stars and (
        maximum_stars is None or candidate.stars <= maximum_stars
    )
    # Fail closed: an unverified repository never passes the farm filter.
    farm_ok = (not require_external_merge) or (
        candidate.external_merge_checked
        and candidate.external_merge_count > 0
        and external_merge_share(candidate) >= minimum_external_merge_share
    )
    return (
        candidate.project_score >= project_threshold
        and candidate.contribution_score >= contribution_threshold
        and within_star_band
        and farm_ok
        and bool(candidate.issues)
        and bool(candidate.license_id)
        and candidate.license_id != "NOASSERTION"
        and not candidate.archived
        and not candidate.fork
        and recently_active
    )
