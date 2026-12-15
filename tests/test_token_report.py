from __future__ import annotations

import json
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from otel_log import journal_files, read_journal
from tests.collectors import CLAUDE_FIXTURES, cc_usage, token_report


FIXTURES = Path(__file__).parent / "fixtures" / "token-report"
PROJECTS = FIXTURES / "projects"
SESSION = "11111111-aaaa-4aaa-8aaa-111111111111"
START = datetime(2026, 12, 14, tzinfo=timezone.utc)
END = datetime(2026, 12, 15, tzinfo=timezone.utc)
TABLE = cc_usage.build_rate_table(json.loads((CLAUDE_FIXTURES / "litellm-prices.json").read_text()))


def report(with_otel: bool):
    dirs = token_report.project_dirs(PROJECTS, "gamma")
    read = token_report.read_transcripts(dirs, START, END)
    journal = None
    if with_otel:
        journal = read_journal(journal_files(FIXTURES / "otel", START.date(), date(2026, 12, 14)),
                               START.timestamp(), END.timestamp())
    return token_report.build_report(read, TABLE, journal, [d.name for d in dirs], START, END)


class TranscriptReportTests(unittest.TestCase):
    def setUp(self):
        self.report = report(with_otel=False)

    def test_only_the_project_folders_containing_the_needle_are_read(self):
        self.assertEqual(self.report.projects, ("-workspace-gamma",))

    def test_the_repository_name_is_spelled_the_way_claude_code_names_its_folder(self):
        self.assertEqual(token_report.default_needle(Path("/nowhere/my.repo_2")), "my-repo-2")

    def test_each_billed_message_counts_once_with_its_last_usage(self):
        # msg_1 streams over two lines (10 then 100 output tokens), the
        # api-request-blob copy of msg_2 is not a billed line, msg_old is before the window.
        total = self.report.total

        self.assertEqual((total.messages, total.output), (5, 180))

    def test_the_computed_cost_leaves_an_unpriced_model_out_and_says_so(self):
        self.assertEqual((round(self.report.total.cost, 6), self.report.total.unpriced), (0.018, 1))

    def test_subagents_are_grouped_by_type_and_workflow_agents_by_run(self):
        self.assertEqual(({k: v.members for k, v in self.report.subagents.items()},
                          {k: v.members for k, v in self.report.workflows.items()}),
                         ({"Explore": {"a1"}, "workflow-subagent": {"w1"}}, {"wf_r1": {"w1"}}))

    def test_a_skill_gathers_the_messages_attributed_to_it(self):
        plan = self.report.skills["plan"]

        self.assertEqual((set(self.report.skills), plan.messages, round(plan.cost, 6)),
                         ({"plan"}, 1, 0.006))

    def test_without_an_otel_journal_the_report_says_it_stands_on_transcripts(self):
        self.assertIn(token_report.NO_OTEL, token_report.render_report(self.report))


class OtelEnrichmentTests(unittest.TestCase):
    def setUp(self):
        self.report = report(with_otel=True)

    def test_a_joined_request_carries_claude_codes_cost_next_to_the_computed_one(self):
        plan = self.report.skills["plan"]

        self.assertEqual((round(plan.cost, 6), plan.otel_cost, plan.otel_matched), (0.006, 0.0061, 1))

    def test_a_session_otel_total_includes_side_calls_the_transcript_never_records(self):
        self.assertAlmostEqual(self.report.otel_by_session[SESSION], 0.0142)

    def test_requests_of_sessions_outside_the_project_are_left_out(self):
        otel = self.report.otel

        self.assertEqual((otel.requests, otel.unmatched_requests, otel.other_sessions), (3, 1, 1))

    def test_cache_writes_compactions_and_hooks_come_from_the_journal(self):
        otel = self.report.otel

        self.assertEqual((otel.cache_write_5m, otel.cache_write_1h, len(otel.compactions), len(otel.hooks)),
                         (40, 60, 1, 1))


if __name__ == "__main__":
    unittest.main()
