from datetime import datetime, timezone
import unittest

from open_source_radar.config import RadarConfig
from open_source_radar.models import AccountRepository, IssueCandidate, RepositoryCandidate
from open_source_radar.report import is_eligible
from open_source_radar.scoring import audit_repository, score_candidate


NOW = datetime(2026, 10, 8, tzinfo=timezone.utc)


def config() -> RadarConfig:
    return RadarConfig(
        queries=("topic:agent",),
        issue_queries=("agent is:issue",),
        languages=("Python",),
        relevance_terms=("agent", "evaluation"),
        excluded_owners=frozenset(),
        excluded_repositories=frozenset(),
        excluded_issue_labels=frozenset({"security"}),
        max_results_per_query=10,
        max_candidates=20,
        project_score=55,
        contribution_score=55,
        minimum_stars=50,
        maximum_stars=2000,
        require_external_merge=True,
        external_merge_window_days=30,
        minimum_external_merge_share=0.10,
        stale_days=180,
        audit_owner="owner",
        protected_repositories=frozenset({"production"}),
    )


class ScoringTest(unittest.TestCase):
    def test_active_well_documented_candidate_scores_highly(self) -> None:
        candidate = RepositoryCandidate(
            full_name="example/agent-evaluation",
            url="https://github.com/example/agent-evaluation",
            description="Agent evaluation framework",
            language="Python",
            topics=["agent"],
            stars=1500,
            forks=100,
            open_issues=20,
            pushed_at="2026-10-07T00:00:00Z",
            created_at="2025-01-01T00:00:00Z",
            license_id="MIT",
            archived=False,
            fork=False,
            has_contributing=True,
            has_ci=True,
            has_tests=True,
            issues=[IssueCandidate(1, "Fix edge case", "https://example/1", ["good first issue"], "", "")],
        )
        result = score_candidate(candidate, config(), now=NOW)
        self.assertGreaterEqual(result.project_score, 65)
        self.assertGreaterEqual(result.contribution_score, 65)
        self.assertTrue(any("activity" in reason for reason in result.reasons))
        self.assertTrue(is_eligible(result, 55, 55))

    def test_stale_or_unknown_activity_cannot_be_bought_with_high_scores(self) -> None:
        candidate = RepositoryCandidate('example/old', 'https://github.com/example/old', '', 'Python', [], 50000, 1000, 10,
            '2025-01-01T00:00:00Z', '', 'MIT', False, False, issues=[IssueCandidate(1, 'Fix', '', [], '', '')],
            project_score=100, contribution_score=100)
        self.assertFalse(is_eligible(candidate, 55, 55, 50, max_idle_days=120, now=NOW))
        candidate.pushed_at = ''
        self.assertFalse(is_eligible(candidate, 55, 55, now=NOW))
        candidate.pushed_at = '2026-10-07T00:00:00Z'
        candidate.archived = True
        self.assertFalse(is_eligible(candidate, 55, 55, now=NOW))

    def test_candidate_without_issue_is_not_eligible(self) -> None:
        candidate = RepositoryCandidate(
            full_name="example/agent",
            url="https://github.com/example/agent",
            description="Agent framework",
            language="Python",
            topics=["agent"],
            stars=5000,
            forks=100,
            open_issues=10,
            pushed_at="2026-10-07T00:00:00Z",
            created_at="2025-01-01T00:00:00Z",
            license_id="MIT",
            archived=False,
            fork=False,
            has_contributing=True,
            has_ci=True,
            has_tests=True,
        )
        result = score_candidate(candidate, config(), now=NOW)
        self.assertFalse(is_eligible(result, 55, 55))

    def test_low_audience_candidate_is_not_eligible(self) -> None:
        candidate = RepositoryCandidate(
            full_name="example/tiny-agent",
            url="https://github.com/example/tiny-agent",
            description="Agent framework",
            language="Python",
            topics=["agent"],
            stars=4,
            forks=1,
            open_issues=3,
            pushed_at="2026-10-07T00:00:00Z",
            created_at="2026-01-01T00:00:00Z",
            license_id="MIT",
            archived=False,
            fork=False,
            has_contributing=True,
            has_ci=True,
            has_tests=True,
            issues=[IssueCandidate(1, "Add parser test", "https://example/1", ["good first issue"], "", "")],
        )
        result = score_candidate(candidate, config(), now=NOW)
        self.assertFalse(is_eligible(result, 55, 55, 50))

    def test_empty_repository_is_delete_candidate(self) -> None:
        repository = AccountRepository(
            name="empty",
            url="https://github.com/owner/empty",
            description="",
            private=True,
            fork=False,
            archived=False,
            size_kb=0,
            stars=0,
            forks=0,
            pushed_at="2024-01-01T00:00:00Z",
            created_at="2024-01-01T00:00:00Z",
            open_issues=0,
            license_id="",
            default_branch="main",
        )
        result = audit_repository(repository, config(), now=NOW)
        self.assertEqual(result.recommendation, "delete_candidate")

    def test_protected_repository_is_kept(self) -> None:
        repository = AccountRepository(
            name="production",
            url="https://github.com/owner/production",
            description="service",
            private=True,
            fork=False,
            archived=False,
            size_kb=0,
            stars=0,
            forks=0,
            pushed_at="2024-01-01T00:00:00Z",
            created_at="2024-01-01T00:00:00Z",
            open_issues=0,
            license_id="",
            default_branch="main",
        )
        result = audit_repository(repository, config(), now=NOW)
        self.assertEqual(result.recommendation, "keep")


if __name__ == "__main__":
    unittest.main()


class StarBandAndFarmFilterTest(unittest.TestCase):
    def _candidate(self, **overrides):
        base = dict(
            full_name="example/mid-tier", url="", description="agent tooling",
            language="Python", topics=["agent"], stars=800, forks=20, open_issues=3,
            pushed_at=NOW.isoformat(), created_at=NOW.isoformat(), license_id="MIT",
            archived=False, fork=False,
            issues=[IssueCandidate(1, "Fix bug", "", ["help wanted"], "", "")],
            project_score=90, contribution_score=90,
        )
        base.update(overrides)
        return RepositoryCandidate(**base)

    SHARE = 0.10

    def test_star_ceiling_excludes_mega_repo(self):
        big = self._candidate(stars=120_000, external_merge_count=9, external_merge_total=9, external_merge_checked=True)
        self.assertFalse(is_eligible(big, 65, 55, 50, maximum_stars=2000, require_external_merge=True, minimum_external_merge_share=self.SHARE))

    def test_farm_without_external_merges_is_ineligible(self):
        farm = self._candidate(external_merge_count=0, external_merge_total=37, external_merge_checked=True)
        self.assertFalse(is_eligible(farm, 65, 55, 50, maximum_stars=2000, require_external_merge=True, minimum_external_merge_share=self.SHARE))

    def test_unverified_external_merge_fails_closed(self):
        unknown = self._candidate(external_merge_count=0, external_merge_total=0, external_merge_checked=False)
        self.assertFalse(is_eligible(unknown, 65, 55, 50, maximum_stars=2000, require_external_merge=True, minimum_external_merge_share=self.SHARE))

    def test_mid_tier_with_external_merges_is_eligible(self):
        ok = self._candidate(external_merge_count=4, external_merge_total=8, external_merge_checked=True)
        self.assertTrue(is_eligible(ok, 65, 55, 50, maximum_stars=2000, require_external_merge=True, minimum_external_merge_share=self.SHARE))

    def test_low_external_share_is_ineligible_even_with_one_merge(self):
        # yeongseon-shaped: 1 external merge out of 23 is 4%, below the 10% floor.
        farm = self._candidate(external_merge_count=1, external_merge_total=23, external_merge_checked=True)
        self.assertFalse(is_eligible(farm, 65, 55, 50, maximum_stars=2000, require_external_merge=True, minimum_external_merge_share=self.SHARE))

    def test_share_is_computed_from_human_merges_only(self):
        ok = self._candidate(external_merge_count=18, external_merge_total=69, external_merge_checked=True)
        self.assertTrue(is_eligible(ok, 65, 55, 50, maximum_stars=2000, require_external_merge=True, minimum_external_merge_share=self.SHARE))


class ReasonPreservationTest(unittest.TestCase):
    def test_enrichment_notes_survive_scoring(self) -> None:
        candidate = RepositoryCandidate(
            full_name="example/agent", url="", description="agent tooling", language="Python",
            topics=["agent"], stars=120, forks=3, open_issues=2,
            pushed_at=NOW.isoformat(), created_at=NOW.isoformat(), license_id="MIT",
            archived=False, fork=False, reasons=["farm check failed: timeout"],
        )
        scored = score_candidate(candidate, config(), {}, now=NOW)
        self.assertIn("farm check failed: timeout", scored.reasons)
        self.assertTrue(any(reason.startswith("relevance") for reason in scored.reasons))
