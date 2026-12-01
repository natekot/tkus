import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tkus import __main__, ledger
from tkus.pricing import RateTable, compute_cost, compute_cost_from_totals
from tkus.providers.base import aggregate_by_model, parse_timestamp


class PiProviderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        agent = Path(tmp.name) / "agent"
        env = patch.dict(os.environ, {
            "PI_CODING_AGENT_DIR": str(agent),
            "TKUS_CLAUDE_PROJECTS": str(Path(tmp.name) / "claude"),
            "TKUS_COPILOT_HOME": str(Path(tmp.name) / "copilot"),
            "XDG_CONFIG_HOME": str(Path(tmp.name) / "config"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.sessions = agent / "sessions"
        fixture = Path(__file__).with_name("fixtures") / "pi_sample.jsonl"
        self.rows = [json.loads(line) for line in fixture.read_text().splitlines()]
        self.rows[0]["cwd"] = str(self.repo / "src")
        self.write_session("source", self.rows)
        self.end = parse_timestamp("2026-11-20T12:02:00Z")

    def write_session(self, name, rows):
        path = self.sessions / "--encoded-repo--" / (name + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(map(json.dumps, rows)) + "\n{", encoding="utf-8")
        return str(path)

    def collect(self, since=None, until=None, repo=None):
        return __main__.collect_all(str(repo or self.repo), since, until or self.end)

    def test_window_and_duplicates(self):
        self.write_session("copy", self.rows)
        cutoff = parse_timestamp("2026-11-20T12:00:00Z")
        records = self.collect(until=cutoff)
        self.assertEqual(len(records), 1)
        row = records[0]
        self.assertEqual((row.timestamp, row.input_tokens, row.output_tokens,
                          row.cache_read, row.cache_write_5m, row.reasoning_tokens),
                         (cutoff, 1000, 20, 2000, 300, 8))
        self.assertEqual([r.model for r in self.collect(since=cutoff)], ["unpriced-example"])

    def test_fork_and_repo_attribution(self):
        other = self.repo.with_name("repo-other")
        header = dict(self.rows[0], id="fork-example", cwd=str(other),
                      timestamp="2026-11-20T12:01:30Z", parentSession="source.jsonl")
        new = dict(self.rows[3], id="b0000001")
        self.write_session("fork", [header, *self.rows[1:3], new])
        self.assertEqual(len(self.collect()), 2)
        self.assertEqual([r.model for r in self.collect(repo=other)], ["unpriced-example"])

    def test_pricing_ledger_and_report(self):
        records = self.collect()
        table = RateTable.load(str(self.repo))
        cost = compute_cost(records, table, self.end)
        expected = (1000 * 2 + 20 * 10 + 2000 * 0.10 + 300 * 2.50) / 1_000_000
        self.assertAlmostEqual(cost.total, expected)
        self.assertEqual(cost.unpriced_models, ["unpriced-example"])
        totals = aggregate_by_model(records)
        entry = ledger.build_entry(totals, cost)
        self.assertAlmostEqual(entry["usd"], expected)
        self.assertEqual({r["provider"] for r in entry["providers"]}, {"pi"})
        self.assertAlmostEqual(compute_cost_from_totals(ledger.totals_from_entry(entry),
                                                       table, self.end).total, expected)
        with redirect_stdout(io.StringIO()) as output:
            __main__._print_table(totals, cost)
        self.assertIn("no rate for unpriced-example", output.getvalue())
        self.assertNotIn("self-hosted", output.getvalue())

    def test_codex_rate_variants(self):
        table = RateTable.load(str(self.repo))
        self.assertEqual(table.rate_for("gpt-5.3-codex", "standard", self.end), (1.75, 14))
        self.assertAlmostEqual(table.cache_rates("gpt-5.3-codex", "standard", self.end)[-1],
                               0.175)
        record = self.collect()[0]
        record.input_tokens = 270000
        expected = (270000 * 4 + 2000 * 0.20 + 300 * 5 + 20 * 15) / 1_000_000
        self.assertAlmostEqual(compute_cost([record], table, self.end).total, expected)
        self.assertIsNone(table.rate_for("gpt-5.3-codex-spark", "standard", self.end))
