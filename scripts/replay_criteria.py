#!/usr/bin/env python3
"""Offline replay: apply the current radar.json criteria to a stored discovery run.

Why this exists: changing thresholds without replaying the same pool proves
nothing — a "better" list may just be a different ordering. This script takes a
saved discovery-*.json, replays every candidate through today's config, and
prints the old decision next to the new one.

The only live call is the farm check (merged PRs by non-owners), because that
data is not stored in the discovery payload. Results are cached per repository
so the replay itself is deterministic and repeatable offline.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from open_source_radar.config import load_config
from open_source_radar.github import GithubClient, GithubError
from open_source_radar.models import IssueCandidate, RepositoryCandidate
from open_source_radar.report import external_merge_share, is_eligible

# A threshold re-tune may only be proposed after this many repositories were
# blocked by that gate ALONE, collected across days with fixed snapshots.
MIN_RETUNE_SAMPLES = 10


def to_candidate(raw: dict) -> RepositoryCandidate:
    issues = [
        IssueCandidate(
            number=item.get("number", 0),
            title=item.get("title", ""),
            url=item.get("url", ""),
            labels=list(item.get("labels") or []),
            created_at=item.get("created_at", ""),
            updated_at=item.get("updated_at", ""),
        )
        for item in raw.get("issues") or []
    ]
    return RepositoryCandidate(
        full_name=raw["full_name"],
        url=raw.get("url", ""),
        description=raw.get("description", "") or "",
        language=raw.get("language") or "",
        topics=list(raw.get("topics") or []),
        stars=int(raw.get("stars") or 0),
        forks=int(raw.get("forks") or 0),
        open_issues=int(raw.get("open_issues") or 0),
        pushed_at=raw.get("pushed_at") or "",
        created_at=raw.get("created_at") or "",
        license_id=raw.get("license_id") or "",
        archived=bool(raw.get("archived")),
        fork=bool(raw.get("fork")),
        has_contributing=bool(raw.get("has_contributing")),
        has_ci=bool(raw.get("has_ci")),
        has_tests=bool(raw.get("has_tests")),
        issues=issues,
        project_score=int(raw.get("project_score") or 0),
        contribution_score=int(raw.get("contribution_score") or 0),
    )


def external_merges(client: GithubClient, full_name: str, days: int, cache: dict, cache_path: Path) -> tuple[int, int, bool]:
    key = full_name.lower()
    if key.startswith("_"):
        return 0, 0, False
    cached = cache.get(key)
    if isinstance(cached, dict):
        return int(cached.get("external", 0)), int(cached.get("total", 0)), True
    if isinstance(cached, int):
        return cached, 0, True
    try:
        external, total = client.recent_merge_stats(full_name, days)
    except GithubError as error:
        print(f"  ! farm check failed for {full_name}: {error}", file=sys.stderr)
        return 0, 0, False
    cache[key] = {"external": external, "total": total}
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(cache, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return external, total, True


def gate_breakdown(candidate, config) -> list[str]:
    """Every gate this candidate fails, in the same order is_eligible checks them.

    The point is to stop reporting a single lumped "blocked by thresholds": a
    repository blocked only by the project score is a different signal from one
    blocked by stars, and only the first one argues for re-tuning that threshold.
    """
    failed: list[str] = []
    if candidate.project_score < config.project_score:
        failed.append("project_score")
    if candidate.contribution_score < config.contribution_score:
        failed.append("contribution_score")
    if candidate.stars < config.minimum_stars:
        failed.append("stars_below")
    if candidate.stars > config.maximum_stars:
        failed.append("stars_above")
    if not candidate.issues:
        failed.append("no_issues")
    if not candidate.license_id or candidate.license_id == "NOASSERTION":
        failed.append("license")
    if candidate.archived:
        failed.append("archived")
    if candidate.fork:
        failed.append("fork")
    try:
        pushed = datetime.fromisoformat(candidate.pushed_at.replace("Z", "+00:00"))
        if not 0 <= (datetime.now(timezone.utc) - pushed).days <= config.stale_days:
            failed.append("stale")
    except (ValueError, TypeError):
        failed.append("stale")
    if config.require_external_merge:
        if not candidate.external_merge_checked:
            failed.append("farm_unverified")
        elif candidate.external_merge_count <= 0:
            failed.append("farm_no_external")
        elif external_merge_share(candidate) < config.minimum_external_merge_share:
            failed.append("farm_share_low")
    return failed


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("run", type=Path, help="discovery-YYYY-MM-DD.json to replay")
    parser.add_argument("--config", type=Path, default=Path("radar.json"))
    parser.add_argument("--cache", type=Path, default=None)
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args()

    config = load_config(args.config)
    payload = json.loads(args.run.read_text(encoding="utf-8"))
    cache_path = args.cache or args.run.with_name("replay-external-merges.json")
    cache: dict = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    client = GithubClient()
    now = datetime.now(timezone.utc)

    rows = []
    for position, raw in enumerate(payload["candidates"], 1):
        candidate = to_candidate(raw)
        old_eligible = is_eligible(
            candidate, config.project_score, config.contribution_score, config.minimum_stars
        )
        count, total, checked = external_merges(client, candidate.full_name, config.external_merge_window_days, cache, cache_path)
        candidate.external_merge_count = count
        candidate.external_merge_total = total
        candidate.external_merge_checked = checked
        new_eligible = is_eligible(
            candidate,
            config.project_score,
            config.contribution_score,
            config.minimum_stars,
            maximum_stars=config.maximum_stars,
            require_external_merge=config.require_external_merge,
            minimum_external_merge_share=config.minimum_external_merge_share,
        )
        in_band = config.minimum_stars <= candidate.stars <= config.maximum_stars
        rows.append({
            "failed_gates": gate_breakdown(candidate, config),
            "blocked_by_project_score_only": gate_breakdown(candidate, config) == ["project_score"],
            "old_position": position,
            "repo": candidate.full_name,
            "stars": candidate.stars,
            "project_score": candidate.project_score,
            "contribution_score": candidate.contribution_score,
            "issues": len(candidate.issues),
            "external_merges": count,
            "total_merges": total,
            "external_share": round(count / total, 3) if total else 0.0,
            "checked": checked,
            "in_star_band": in_band,
            "old_eligible": old_eligible,
            "new_eligible": new_eligible,
        })

    # New ordering: eligible first, then inside the star band, then score.
    rows.sort(key=lambda r: (r["new_eligible"], r["in_star_band"], r["contribution_score"], r["project_score"]), reverse=True)
    for index, row in enumerate(rows, 1):
        row["new_position"] = index

    header = f"{'new':>3} {'old':>3}  {'repo':<42} {'stars':>7} {'ext':>4} {'all':>4} {'share':>6} {'band':>4} {'old':>7} {'new':>7}"
    print(f"run: {args.run.name}  generated: {payload.get('generated_at')}")
    print(f"criteria: stars {config.minimum_stars}-{config.maximum_stars}, "
          f"external merge share >= {config.minimum_external_merge_share*100:.0f}% "
          f"within {config.external_merge_window_days}d, "
          f"scores {config.project_score}/{config.contribution_score}")
    print(header)
    print("-" * len(header))
    for row in rows:
        print(f"{row['new_position']:>3} {row['old_position']:>3}  {row['repo'][:42]:<42} "
              f"{row['stars']:>7} {row['external_merges']:>4} {row['total_merges']:>4} "
              f"{row['external_share']*100:>5.0f}% "
              f"{('yes' if row['in_star_band'] else 'no'):>4} "
              f"{('ELIGIBLE' if row['old_eligible'] else '-'):>7} "
              f"{('ELIGIBLE' if row['new_eligible'] else '-'):>7}")

    old_set = {r["repo"] for r in rows if r["old_eligible"]}
    new_set = {r["repo"] for r in rows if r["new_eligible"]}
    print()
    print(f"old eligible: {len(old_set)}  {sorted(old_set)}")
    print(f"new eligible: {len(new_set)}  {sorted(new_set)}")
    print(f"added:   {sorted(new_set - old_set)}")
    print(f"removed: {sorted(old_set - new_set)}")

    only_project = [r for r in rows if r["blocked_by_project_score_only"]]
    print()
    print(f"blocked by project score ALONE: {len(only_project)}")
    for row in only_project:
        print(f"  - {row['repo']} ({row['stars']}★, project {row['project_score']}, contribution {row['contribution_score']})")
    # Guard rail: one day's replay is not evidence. Re-tuning the project-score
    # threshold needs MIN_RETUNE_SAMPLES distinct repositories blocked by that
    # gate ALONE, accumulated across days, and then the same fixed-snapshot replay.
    samples = set(cache.get("_project_score_only_samples") or [])
    samples.update(r["repo"] for r in only_project)
    cache["_project_score_only_samples"] = sorted(samples)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(cache, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    holding = samples - {r["repo"] for r in only_project}
    print(f"re-tune guard: cumulative samples {len(samples)}/{MIN_RETUNE_SAMPLES} distinct repositories")
    if holding:
        print(f"  carried over from earlier runs: {', '.join(sorted(holding))}")
    verdict = (
        "ENOUGH samples -> a project-score re-tune replay is allowed"
        if len(samples) >= MIN_RETUNE_SAMPLES
        else f"NOT enough ({len(samples)}/{MIN_RETUNE_SAMPLES}) -> do not re-tune the project-score threshold yet"
    )
    print(f"  verdict: {verdict}")

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps({"run": str(args.run), "rows": rows}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {args.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
