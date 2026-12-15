from __future__ import annotations

import unittest
from datetime import date
from pathlib import Path

from otel_log import journal_files, read_journal


OTEL = Path(__file__).parent / "fixtures" / "token-report" / "otel"
DAY_START = 1797206400.0   # 2026-12-14T00:00:00Z
DAY_END = DAY_START + 86400


class OtelJournalTests(unittest.TestCase):
    def setUp(self):
        self.journal = read_journal(journal_files(OTEL, date(2026, 12, 13), date(2026, 12, 15)),
                                    DAY_START, DAY_END)

    def test_only_the_days_present_in_the_folder_are_read(self):
        self.assertEqual([p.name for p in self.journal.files], ["2026-12-14.jsonl"])

    def test_a_duplicate_request_and_a_cut_line_become_warnings_naming_their_line(self):
        self.assertEqual(self.journal.warnings,
                         ("2026-12-14.jsonl:5: request req_2 seen twice, kept once",
                          "2026-12-14.jsonl:6: not JSON"))

    def test_a_request_after_the_window_is_left_out(self):
        ids = [r.request_id for r in self.journal.api_requests]

        self.assertEqual(ids, ["req_1", "req_2", "req_side", "req_9"])

    def test_figures_sent_as_strings_are_read_as_numbers(self):
        side = self.journal.api_requests[2]
        compaction, = self.journal.compactions
        hook, = self.journal.hook_runs

        self.assertEqual((side.cache_creation_1h_tokens, compaction.pre_tokens, hook.num_blocking,
                          hook.total_duration_ms), (60, 150000, 1, 120))


if __name__ == "__main__":
    unittest.main()
