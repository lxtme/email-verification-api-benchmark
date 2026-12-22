#!/usr/bin/env python3
"""Zero-dependency CLI harness for benchmarking email verification APIs.

Computes per-provider metrics across a normalized 7-status schema:
  valid | invalid | risky | disposable | catchall | role | unknown

Metrics reported per provider:
  - Status distribution (catch-all %, disposable %, unknown %, retryable unknown %)
  - Latency percentiles (p50, p95 in milliseconds)
  - Billing fairness: billed credits, billed unknowns, and
    effective_cost_per_determined_email (accounting for billed vs. unbilled unknowns)
  - Pairwise inter-provider agreement matrix (exact normalized status & binary send/suppress)

Run `--generate-sample sample_results.jsonl` to generate a reproducible synthetic
500-email benchmark dataset for validating the pipeline.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable, Sequence

CANONICAL_STATUSES: tuple[str, ...] = (
    "valid",
    "invalid",
    "risky",
    "disposable",
    "catchall",
    "role",
    "unknown",
)

STATUS_ALIASES: dict[str, str] = {
    # Valid / deliverable
    "valid": "valid",
    "deliverable": "valid",
    "ok": "valid",
    "safe": "valid",
    # Invalid / undeliverable
    "invalid": "invalid",
    "undeliverable": "invalid",
    "bounce": "invalid",
    "bad": "invalid",
    "invalid_syntax": "invalid",
    "no_mx": "invalid",
    # Catch-all / accept-all
    "catchall": "catchall",
    "catch-all": "catchall",
    "catch_all": "catchall",
    "accept_all": "catchall",
    "accept-all": "catchall",
    "acceptall": "catchall",
    # Disposable / burner
    "disposable": "disposable",
    "burner": "disposable",
    "temporary": "disposable",
    # Role-based
    "role": "role",
    "role_based": "role",
    "role-based": "role",
    # Risky / toxic / do-not-mail
    "risky": "risky",
    "do_not_mail": "risky",
    "do-not-mail": "risky",
    "spamtrap": "risky",
    "abuse": "risky",
    "toxic": "risky",
    "low_deliverability": "risky",
    # Unknown / undetermined
    "unknown": "unknown",
    "undetermined": "unknown",
    "timeout": "unknown",
    "greylisted": "unknown",
    "grey_listed": "unknown",
    "error": "unknown",
    "unverifiable": "unknown",
}

DEFAULT_UNIT_PRICES_USD: dict[str, float] = {
    "zerobounce": 0.0129,      # $129 / 10k PAYG
    "neverbounce": 0.0050,     # $50 / 10k PAYG
    "millionverifier": 0.0039, # $39 / 10k PAYG
    "kickbox": 0.0070,         # $70 / 10k PAYG
    "emailable": 0.0060,       # $60 / 10k PAYG
    "validreach": 0.0070,      # $70 / 10k PAYG
}


def normalize_status(raw: str) -> str:
    """Map provider-specific status labels to the canonical 7-status schema."""
    key = (raw or "").strip().lower().replace(" ", "_")
    if key in STATUS_ALIASES:
        return STATUS_ALIASES[key]
    return "unknown"


def to_binary_decision(canonical_status: str) -> str:
    """Collapse canonical status to a binary send/suppress bucket for coarse agreement."""
    if canonical_status in ("valid", "role"):
        return "send"
    if canonical_status in ("invalid", "disposable", "risky"):
        return "suppress"
    return "review"  # catchall & unknown


def percentile(values: Sequence[float], pct: float) -> float | None:
    """Compute linear-interpolated percentile (0..100) without external deps."""
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return ordered[lo]
    weight = rank - lo
    return ordered[lo] * (1.0 - weight) + ordered[hi] * weight


def parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y")
    return False


def load_records(path: Path) -> list[dict[str, Any]]:
    """Load benchmark observations from JSONL, JSON array, or CSV."""
    text = path.read_text(encoding="utf-8")
    suffix = path.suffix.lower()
    raw_rows: list[dict[str, Any]] = []

    if suffix == ".csv":
        reader = csv.DictReader(text.splitlines())
        for row in reader:
            raw_rows.append(dict(row))
    elif suffix == ".json":
        parsed = json.loads(text)
        if not isinstance(parsed, list):
            raise ValueError("JSON input must be a list of observation objects.")
        raw_rows = parsed
    else:
        for line_no, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON on line {line_no}: {exc}") from exc
            if not isinstance(obj, dict):
                raise ValueError(f"Line {line_no} must be a JSON object.")
            raw_rows.append(obj)

    normalized: list[dict[str, Any]] = []
    for row in raw_rows:
        provider = str(row.get("provider", "")).strip()
        email = str(row.get("email", "")).strip().lower()
        if not provider or not email:
            continue
        status = normalize_status(str(row.get("status", "unknown")))
        latency_raw = row.get("latency_ms", 0.0)
        latency_ms = float(latency_raw) if latency_raw not in ("", None) else 0.0
        credits_raw = row.get("credits_used", 0 if status == "unknown" else 1)
        credits_used = float(credits_raw) if credits_raw not in ("", None) else 0.0
        retryable_raw = row.get("retryable", status == "unknown")
        retryable = parse_bool(retryable_raw)
        unit_price_raw = row.get("unit_price_usd")
        unit_price_usd = (
            float(unit_price_raw) if unit_price_raw not in ("", None) else None
        )
        gt_raw = row.get("ground_truth")
        ground_truth = normalize_status(str(gt_raw)) if gt_raw not in ("", None) else None

        normalized.append(
            {
                "email": email,
                "provider": provider,
                "status": status,
                "latency_ms": latency_ms,
                "credits_used": credits_used,
                "retryable": retryable,
                "unit_price_usd": unit_price_usd,
                "ground_truth": ground_truth,
            }
        )
    return normalized


def compute_provider_metrics(
    records: Iterable[dict[str, Any]],
    unit_prices: dict[str, float] | None = None,
) -> dict[str, dict[str, Any]]:
    """Aggregate benchmark metrics per provider."""
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in records:
        grouped[rec["provider"]].append(rec)

    price_overrides = {k.lower(): v for k, v in (unit_prices or {}).items()}
    results: dict[str, dict[str, Any]] = {}

    for provider in sorted(grouped.keys()):
        rows = grouped[provider]
        total = len(rows)
        counts = Counter(r["status"] for r in rows)
        unknown_count = counts["unknown"]
        determined_count = total - unknown_count
        catchall_count = counts["catchall"]
        disposable_count = counts["disposable"]
        retryable_unknown_count = sum(
            1 for r in rows if r["status"] == "unknown" and r["retryable"]
        )
        latencies = [r["latency_ms"] for r in rows if r["latency_ms"] >= 0]
        total_credits = sum(r["credits_used"] for r in rows)
        billed_unknowns = sum(
            1 for r in rows if r["status"] == "unknown" and r["credits_used"] > 0
        )

        # Resolve unit price: CLI override > record field > default table > None
        record_prices = [
            r["unit_price_usd"] for r in rows if r.get("unit_price_usd") is not None
        ]
        unit_price = price_overrides.get(provider.lower())
        if unit_price is None and record_prices:
            unit_price = record_prices[0]
        if unit_price is None:
            unit_price = DEFAULT_UNIT_PRICES_USD.get(provider.lower())

        total_cost_usd = (
            total_credits * unit_price if unit_price is not None else None
        )
        effective_cost_per_determined = (
            total_cost_usd / determined_count
            if total_cost_usd is not None and determined_count > 0
            else None
        )
        credits_per_determined = (
            total_credits / determined_count if determined_count > 0 else None
        )

        # Optional ground-truth exact accuracy (evaluated on rows with ground_truth)
        gt_rows = [r for r in rows if r.get("ground_truth") is not None]
        gt_accuracy_pct = (
            100.0
            * sum(1 for r in gt_rows if r["status"] == r["ground_truth"])
            / len(gt_rows)
            if gt_rows
            else None
        )

        results[provider] = {
            "provider": provider,
            "total_emails": total,
            "determined_count": determined_count,
            "status_counts": {s: counts.get(s, 0) for s in CANONICAL_STATUSES},
            "catchall_rate_pct": round(100.0 * catchall_count / total, 2) if total else 0.0,
            "disposable_rate_pct": round(100.0 * disposable_count / total, 2) if total else 0.0,
            "unknown_rate_pct": round(100.0 * unknown_count / total, 2) if total else 0.0,
            "retryable_unknown_rate_pct": (
                round(100.0 * retryable_unknown_count / unknown_count, 2)
                if unknown_count
                else 0.0
            ),
            "latency_p50_ms": round(percentile(latencies, 50) or 0.0, 1),
            "latency_p95_ms": round(percentile(latencies, 95) or 0.0, 1),
            "billed_credits": round(total_credits, 4),
            "billed_unknowns": billed_unknowns,
            "credits_per_determined_email": (
                round(credits_per_determined, 4)
                if credits_per_determined is not None
                else None
            ),
            "unit_price_usd": unit_price,
            "total_cost_usd": round(total_cost_usd, 4) if total_cost_usd is not None else None,
            "effective_cost_per_determined_email": (
                round(effective_cost_per_determined, 6)
                if effective_cost_per_determined is not None
                else None
            ),
            "effective_cost_per_1k_determined_usd": (
                round(effective_cost_per_determined * 1000.0, 2)
                if effective_cost_per_determined is not None
                else None
            ),
            "ground_truth_exact_match_pct": (
                round(gt_accuracy_pct, 2) if gt_accuracy_pct is not None else None
            ),
        }

    return results


def compute_agreement_matrix(
    records: Iterable[dict[str, Any]],
) -> dict[str, dict[str, dict[str, float | int | None]]]:
    """Compute pairwise exact & coarse decision agreement across shared emails."""
    by_provider: dict[str, dict[str, str]] = defaultdict(dict)
    for rec in records:
        by_provider[rec["provider"]][rec["email"]] = rec["status"]

    providers = sorted(by_provider.keys())
    matrix: dict[str, dict[str, dict[str, float | int | None]]] = {}

    for p1 in providers:
        matrix[p1] = {}
        emails_1 = by_provider[p1]
        for p2 in providers:
            emails_2 = by_provider[p2]
            shared = sorted(set(emails_1.keys()) & set(emails_2.keys()))
            if not shared:
                matrix[p1][p2] = {
                    "shared_emails": 0,
                    "exact_agreement_pct": None,
                    "decision_agreement_pct": None,
                }
                continue
            exact_hits = sum(1 for e in shared if emails_1[e] == emails_2[e])
            decision_hits = sum(
                1
                for e in shared
                if to_binary_decision(emails_1[e]) == to_binary_decision(emails_2[e])
            )
            matrix[p1][p2] = {
                "shared_emails": len(shared),
                "exact_agreement_pct": round(100.0 * exact_hits / len(shared), 2),
                "decision_agreement_pct": round(100.0 * decision_hits / len(shared), 2),
            }

    return matrix


def generate_sample_dataset(
    output_path: Path,
    email_count: int = 500,
    seed: int = 2026,
) -> int:
    """Generate a deterministic synthetic 500-email multi-provider benchmark fixture.

    NOTE: Synthetic data is strictly for testing the benchmark CLI and illustrating
    how unknown billing and catch-all classification shift effective unit cost.
    Replace with live API outputs from your own stratified email fixture for real
    vendor selection.
    """
    rng = random.Random(seed)

    # Stratified ground-truth mix for a realistic B2B + SaaS signup list
    strata: list[tuple[str, float]] = [
        ("valid", 0.52),
        ("invalid", 0.16),
        ("catchall", 0.14),
        ("disposable", 0.06),
        ("role", 0.06),
        ("risky", 0.03),
        ("unknown", 0.03),  # transient greylisting / unreachable MX
    ]
    labels: list[str] = []
    for label, weight in strata:
        labels.extend([label] * int(round(email_count * weight)))
    while len(labels) < email_count:
        labels.append("valid")
    labels = labels[:email_count]
    rng.shuffle(labels)

    # Synthetic provider behavior profiles (illustrative only)
    provider_profiles: list[dict[str, Any]] = [
        {
            "provider": "ZeroBounce",
            "unit_price_usd": 0.0129,
            "bills_unknown": False,
            "base_ms": 480.0,
            "tail_ms": 1450.0,
            "extra_unknown_prob": 0.025,
            "catchall_detect_prob": 0.92,
            "disposable_detect_prob": 0.96,
        },
        {
            "provider": "NeverBounce",
            "unit_price_usd": 0.0050,
            "bills_unknown": True,
            "base_ms": 390.0,
            "tail_ms": 1150.0,
            "extra_unknown_prob": 0.045,
            "catchall_detect_prob": 0.89,
            "disposable_detect_prob": 0.90,
        },
        {
            "provider": "MillionVerifier",
            "unit_price_usd": 0.0039,
            "bills_unknown": False,
            "base_ms": 410.0,
            "tail_ms": 1320.0,
            "extra_unknown_prob": 0.040,
            "catchall_detect_prob": 0.87,
            "disposable_detect_prob": 0.91,
        },
        {
            "provider": "Kickbox",
            "unit_price_usd": 0.0070,
            "bills_unknown": False,
            "base_ms": 430.0,
            "tail_ms": 1220.0,
            "extra_unknown_prob": 0.030,
            "catchall_detect_prob": 0.91,
            "disposable_detect_prob": 0.94,
        },
        {
            "provider": "Emailable",
            "unit_price_usd": 0.0060,
            "bills_unknown": False,
            "base_ms": 360.0,
            "tail_ms": 1080.0,
            "extra_unknown_prob": 0.032,
            "catchall_detect_prob": 0.90,
            "disposable_detect_prob": 0.93,
        },
        {
            "provider": "ValidReach",
            "unit_price_usd": 0.0070,
            "bills_unknown": False,
            "base_ms": 380.0,
            "tail_ms": 1180.0,
            "extra_unknown_prob": 0.030,
            "catchall_detect_prob": 0.91,
            "disposable_detect_prob": 0.95,
        },
    ]

    output_path.parent.mkdir(parents=True, exist_ok=True)
    rows_written = 0
    with output_path.open("w", encoding="utf-8") as fh:
        for idx, truth in enumerate(labels, start=1):
            email = f"bench-{idx:04d}@fixture-{truth}.example"
            for prof in provider_profiles:
                status = truth
                if truth == "catchall" and rng.random() > prof["catchall_detect_prob"]:
                    status = "valid"
                elif truth == "disposable" and rng.random() > prof["disposable_detect_prob"]:
                    status = "risky"
                elif truth != "unknown" and rng.random() < prof["extra_unknown_prob"]:
                    status = "unknown"

                is_tail = rng.random() < 0.08 or status == "unknown"
                if is_tail:
                    latency = rng.uniform(prof["base_ms"] * 1.4, prof["tail_ms"])
                else:
                    latency = max(60.0, rng.gauss(prof["base_ms"], prof["base_ms"] * 0.22))

                credits_used = 1 if (status != "unknown" or prof["bills_unknown"]) else 0
                record = {
                    "email": email,
                    "provider": prof["provider"],
                    "status": status,
                    "latency_ms": round(latency, 1),
                    "credits_used": credits_used,
                    "retryable": status == "unknown",
                    "unit_price_usd": prof["unit_price_usd"],
                    "ground_truth": truth,
                    "synthetic": True,
                }
                fh.write(json.dumps(record) + "\n")
                rows_written += 1

    return rows_written


def format_markdown_report(
    metrics: dict[str, dict[str, Any]],
    agreement: dict[str, dict[str, dict[str, float | int | None]]],
) -> str:
    """Render summary metrics and pairwise agreement matrix as Markdown tables."""
    lines: list[str] = []
    lines.append("## Provider Benchmark Summary")
    lines.append("")
    lines.append(
        "| Provider | Emails | Determined | Catch-All % | Disposable % | Unknown % | Retryable Unk % | p50 (ms) | p95 (ms) | Billed Credits | Billed Unk | List $/1k | Eff. $/1k Determined |"
    )
    lines.append(
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
    )
    for provider, m in metrics.items():
        list_per_1k = (
            f"${m['unit_price_usd'] * 1000:.2f}"
            if m["unit_price_usd"] is not None
            else "n/a"
        )
        eff_per_1k = (
            f"${m['effective_cost_per_1k_determined_usd']:.2f}"
            if m["effective_cost_per_1k_determined_usd"] is not None
            else "n/a"
        )
        lines.append(
            f"| {provider} | {m['total_emails']} | {m['determined_count']} "
            f"| {m['catchall_rate_pct']:.2f}% | {m['disposable_rate_pct']:.2f}% "
            f"| {m['unknown_rate_pct']:.2f}% | {m['retryable_unknown_rate_pct']:.2f}% "
            f"| {m['latency_p50_ms']:.1f} | {m['latency_p95_ms']:.1f} "
            f"| {m['billed_credits']:g} | {m['billed_unknowns']} "
            f"| {list_per_1k} | {eff_per_1k} |"
        )

    lines.append("")
    lines.append("## Pairwise Exact Status Agreement Matrix (%)")
    lines.append("")
    providers = list(agreement.keys())
    header = "| Provider | " + " | ".join(providers) + " |"
    sep = "| :--- | " + " | ".join(["---:"] * len(providers)) + " |"
    lines.append(header)
    lines.append(sep)
    for p1 in providers:
        cells = []
        for p2 in providers:
            pct = agreement[p1][p2]["exact_agreement_pct"]
            cells.append(f"{pct:.1f}%" if pct is not None else "n/a")
        lines.append(f"| {p1} | " + " | ".join(cells) + " |")

    return "\n".join(lines) + "\n"


def parse_unit_price_args(items: Sequence[str]) -> dict[str, float]:
    overrides: dict[str, float] = {}
    for item in items:
        if "=" not in item:
            raise ValueError(f"Invalid --unit-price '{item}'. Expected Provider=0.007.")
        name, val = item.split("=", 1)
        overrides[name.strip().lower()] = float(val.strip())
    return overrides


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Benchmark email verification APIs across status, latency, agreement, and effective billing fairness."
    )
    parser.add_argument(
        "input",
        nargs="?",
        type=Path,
        help="Path to JSONL, JSON, or CSV file containing provider verification records.",
    )
    parser.add_argument(
        "--generate-sample",
        type=Path,
        metavar="PATH",
        help="Generate a synthetic 500-email multi-provider JSONL fixture at PATH.",
    )
    parser.add_argument(
        "--emails",
        type=int,
        default=500,
        help="Number of synthetic emails to generate with --generate-sample (default: 500).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=2026,
        help="Random seed for --generate-sample (default: 2026).",
    )
    parser.add_argument(
        "--unit-price",
        action="append",
        default=[],
        metavar="PROVIDER=USD",
        help="Override per-credit price in USD (repeatable, e.g., --unit-price NeverBounce=0.005).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of Markdown tables.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Optional output path (defaults to stdout).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.generate_sample:
        rows = generate_sample_dataset(
            args.generate_sample, email_count=args.emails, seed=args.seed
        )
        print(
            f"Generated {rows} synthetic observations ({args.emails} emails) at {args.generate_sample}",
            file=sys.stderr,
        )
        if args.input is None:
            args.input = args.generate_sample

    if args.input is None:
        parser.error("Provide an input file path or pass --generate-sample PATH.")

    unit_prices = parse_unit_price_args(args.unit_price)
    records = load_records(args.input)
    if not records:
        print("No valid benchmark records found.", file=sys.stderr)
        return 1

    metrics = compute_provider_metrics(records, unit_prices=unit_prices)
    agreement = compute_agreement_matrix(records)

    if args.json:
        payload = {
            "schema": list(CANONICAL_STATUSES),
            "providers": metrics,
            "agreement_matrix": agreement,
        }
        rendered = json.dumps(payload, indent=2) + "\n"
    else:
        rendered = format_markdown_report(metrics, agreement)

    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
