"""Unit tests for the zero-dependency email verification API benchmark harness."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import benchmark_verifiers as bv  # noqa: E402


class TestBenchmarkVerifiers(unittest.TestCase):
    def test_status_normalization(self) -> None:
        self.assertEqual(bv.normalize_status("deliverable"), "valid")
        self.assertEqual(bv.normalize_status("undeliverable"), "invalid")
        self.assertEqual(bv.normalize_status("accept_all"), "catchall")
        self.assertEqual(bv.normalize_status("catch-all"), "catchall")
        self.assertEqual(bv.normalize_status("do_not_mail"), "risky")
        self.assertEqual(bv.normalize_status("role_based"), "role")
        self.assertEqual(bv.normalize_status("greylisted"), "unknown")
        self.assertEqual(bv.normalize_status("something_unexpected"), "unknown")

    def test_percentile_interpolation(self) -> None:
        data = [100.0, 200.0, 300.0, 400.0, 1000.0]
        self.assertAlmostEqual(bv.percentile(data, 50), 300.0)
        self.assertAlmostEqual(bv.percentile(data, 95), 880.0)
        self.assertIsNone(bv.percentile([], 50))

    def test_billing_fairness_unknown_penalty(self) -> None:
        # Both providers have identical $0.01/credit list price and 20% unknown rate.
        # ProviderA never bills unknowns; ProviderB bills unknowns.
        records = []
        for i in range(10):
            status = "unknown" if i < 2 else "valid"
            records.append(
                {
                    "email": f"u{i}@example.com",
                    "provider": "ProviderA",
                    "status": status,
                    "latency_ms": 200.0,
                    "credits_used": 0 if status == "unknown" else 1,
                    "retryable": status == "unknown",
                    "unit_price_usd": 0.01,
                    "ground_truth": status,
                }
            )
            records.append(
                {
                    "email": f"u{i}@example.com",
                    "provider": "ProviderB",
                    "status": status,
                    "latency_ms": 200.0,
                    "credits_used": 1,
                    "retryable": False,
                    "unit_price_usd": 0.01,
                    "ground_truth": status,
                }
            )

        metrics = bv.compute_provider_metrics(records)
        a = metrics["ProviderA"]
        b = metrics["ProviderB"]

        self.assertEqual(a["determined_count"], 8)
        self.assertEqual(a["billed_credits"], 8)
        self.assertEqual(a["billed_unknowns"], 0)
        self.assertAlmostEqual(a["effective_cost_per_determined_email"], 0.01)

        self.assertEqual(b["determined_count"], 8)
        self.assertEqual(b["billed_credits"], 10)
        self.assertEqual(b["billed_unknowns"], 2)
        self.assertAlmostEqual(b["effective_cost_per_determined_email"], 0.0125)
        self.assertGreater(
            b["effective_cost_per_determined_email"],
            a["effective_cost_per_determined_email"],
        )

    def test_agreement_matrix_exact_and_decision(self) -> None:
        records = [
            {"email": "a@ex.com", "provider": "P1", "status": "valid"},
            {"email": "a@ex.com", "provider": "P2", "status": "valid"},
            {"email": "b@ex.com", "provider": "P1", "status": "disposable"},
            {"email": "b@ex.com", "provider": "P2", "status": "risky"},
            {"email": "c@ex.com", "provider": "P1", "status": "catchall"},
            {"email": "c@ex.com", "provider": "P2", "status": "valid"},
            {"email": "d@ex.com", "provider": "P1", "status": "invalid"},
            {"email": "d@ex.com", "provider": "P2", "status": "invalid"},
        ]
        matrix = bv.compute_agreement_matrix(records)
        self.assertEqual(matrix["P1"]["P1"]["exact_agreement_pct"], 100.0)
        self.assertEqual(matrix["P1"]["P2"]["shared_emails"], 4)
        # Exact match on a@ and d@ -> 2/4 = 50%
        self.assertEqual(matrix["P1"]["P2"]["exact_agreement_pct"], 50.0)
        # Coarse decision match adds b@ (both suppress) -> 3/4 = 75%
        self.assertEqual(matrix["P1"]["P2"]["decision_agreement_pct"], 75.0)
        self.assertEqual(matrix["P1"]["P2"], matrix["P2"]["P1"])

    def test_all_unknown_no_zero_division(self) -> None:
        records = [
            {
                "email": "x@ex.com",
                "provider": "OnlyUnknown",
                "status": "unknown",
                "latency_ms": 950.0,
                "credits_used": 1,
                "retryable": True,
                "unit_price_usd": 0.01,
                "ground_truth": None,
            }
        ]
        metrics = bv.compute_provider_metrics(records)
        m = metrics["OnlyUnknown"]
        self.assertEqual(m["determined_count"], 0)
        self.assertIsNone(m["effective_cost_per_determined_email"])
        self.assertIsNone(m["effective_cost_per_1k_determined_usd"])

    def test_cli_generate_sample_json_and_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            sample_path = Path(tmpdir) / "sample_500.jsonl"

            buf_json = io.StringIO()
            with redirect_stdout(buf_json):
                rc = bv.main(
                    [
                        "--generate-sample",
                        str(sample_path),
                        "--emails",
                        "500",
                        "--seed",
                        "2026",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            parsed = json.loads(buf_json.getvalue())
            self.assertEqual(len(parsed["providers"]), 6)
            for p_name, stats in parsed["providers"].items():
                self.assertEqual(stats["total_emails"], 500, msg=p_name)
                self.assertGreater(stats["latency_p95_ms"], stats["latency_p50_ms"])

            # Verify NeverBounce billed unknowns in synthetic sample while ValidReach did not
            self.assertGreater(parsed["providers"]["NeverBounce"]["billed_unknowns"], 0)
            self.assertEqual(parsed["providers"]["ValidReach"]["billed_unknowns"], 0)

            buf_md = io.StringIO()
            with redirect_stdout(buf_md):
                rc_md = bv.main([str(sample_path)])
            self.assertEqual(rc_md, 0)
            md_text = buf_md.getvalue()
            self.assertIn("## Provider Benchmark Summary", md_text)
            self.assertIn("## Pairwise Exact Status Agreement Matrix (%)", md_text)
            self.assertIn("Eff. $/1k Determined", md_text)

    def test_csv_input_loading(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = Path(tmpdir) / "results.csv"
            csv_path.write_text(
                "email,provider,status,latency_ms,credits_used,retryable,unit_price_usd\n"
                "a@ex.com,Alpha,deliverable,180,1,false,0.006\n"
                "b@ex.com,Alpha,greylisted,1200,0,true,0.006\n",
                encoding="utf-8",
            )
            recs = bv.load_records(csv_path)
            self.assertEqual(len(recs), 2)
            self.assertEqual(recs[0]["status"], "valid")
            self.assertEqual(recs[1]["status"], "unknown")
            self.assertTrue(recs[1]["retryable"])


if __name__ == "__main__":
    unittest.main()
