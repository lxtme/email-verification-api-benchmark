# Email Verification API Benchmark Harness

A zero-dependency Python 3 harness for running an objective, reproducible head-to-head benchmark across email verification APIs—measuring **catch-all classification**, **unknown & retryable rates**, **p50/p95 latency**, **inter-provider agreement**, and **billing fairness (`effective_cost_per_determined_email`)**.

> **Why this exists:** Almost every email verification vendor advertises *"98–99% accuracy."* In production, that headline number hides three failure modes that actually decide bounce rate and total spend:
> 1. **Catch-all domains** (accept-all corporate servers that answer `250 OK` to every `RCPT TO` probe).
> 2. **Unknown billing** (whether a provider burns a credit on greylisted/timed-out `unknown` results or returns `credits_used: 0` with a retry signal).
> 3. **Tail latency (p95)** when verifying addresses inline on signup or checkout forms.

---

## 1. Designing a Clean 500-Email Stratified Fixture

Do not benchmark verifiers on a random scrape of stale addresses or on a vendor's own demo list. Build a **500-email stratified sample** from your own historical send logs (where you know actual SMTP delivery/bounce outcomes) plus controlled edge cases:

| Stratum | Suggested Count | Purpose |
| :--- | ---: | :--- |
| Verified active B2B mailboxes (Google Workspace, Microsoft 365, custom MX) | 180 | Baseline true-positive detection & p50/p95 latency |
| Verified active consumer mailboxes (Gmail, Outlook, Yahoo, iCloud) | 80 | Free-provider handling & greylisting resistance |
| Known hard bounces (550 5.1.1 user unknown, defunct domains, missing MX) | 80 | Invalid detection recall & bounce prevention |
| Known catch-all / accept-all corporate domains | 70 | Catch-all detection vs. false `valid` optimism |
| Disposable / burner email domains | 30 | Blocklist freshness on signup protection |
| Role addresses (`support@`, `billing@`, `info@`, `admin@`) | 30 | Role flag consistency |
| Risky / typo / parked / greylisted slow MX servers | 30 | Unknown handling, timeout behavior & billing fairness |

Run all candidate APIs against the **exact same 500 addresses** within the same time window (to minimize DNS/SMTP drift), log every response to JSONL or CSV, and feed the combined log into `scripts/benchmark_verifiers.py`.

---

## 2. Normalized 7-Status Comparison Schema

Different providers use slightly different labels (`deliverable` vs `valid`, `accept_all` vs `catchall`, `do_not_mail` vs `risky`). This harness normalizes every observation into a single 7-status vocabulary:

| Canonical Status | Common Provider Aliases Normalized Automatically | Typical Action |
| :--- | :--- | :--- |
| `valid` | `valid`, `deliverable`, `ok`, `safe` | Safe to send |
| `invalid` | `invalid`, `undeliverable`, `bounce`, `no_mx`, `invalid_syntax` | Suppress / block at signup |
| `catchall` | `catchall`, `catch-all`, `catch_all`, `accept_all` | Segment & throttle sends |
| `disposable` | `disposable`, `burner`, `temporary` | Block or flag free-trial abuse |
| `role` | `role`, `role_based` | Route carefully (often low engagement) |
| `risky` | `risky`, `do_not_mail`, `spamtrap`, `abuse`, `toxic` | Suppress or manually review |
| `unknown` | `unknown`, `undetermined`, `greylisted`, `timeout`, `error` | Do not treat as invalid; retry if `retryable` |

---

## 3. The Billing-Fairness Metric

List price per credit misleads whenever two providers have different `unknown` rates or different policies on charging for `unknown` responses.

This harness computes:

$$\text{effective\_cost\_per\_determined\_email} = \frac{\sum \text{credits\_used} \times \text{unit\_price\_usd}}{\text{count}(\text{status} \neq \text{"unknown"})}$$

- If a provider charges **0 credits** on `unknown` results, `effective_cost_per_determined_email` stays equal to its list price per credit even when a corporate firewall greylists 15% of a list.
- If a provider charges **1 credit** on `unknown` results, a 15% unknown rate inflates your effective cost per determined address by **+17.6%**—and retrying those addresses later bills you a second time.

---

## 4. Quickstart (Python 3.10+, Zero Dependencies)

### Run on a Reproducible Synthetic 500-Email Fixture

```bash
python3 scripts/benchmark_verifiers.py --generate-sample /tmp/sample_500.jsonl
```

*(The generated fixture is synthetic data strictly for validating the CLI and illustrating billing-fairness math—never cite synthetic output as measured live vendor performance.)*

### Analyze Your Own Logged Benchmark Results

Input files may be **JSONL**, **JSON array**, or **CSV** with columns/keys:
`email`, `provider`, `status`, `latency_ms`, `credits_used`, `retryable` *(optional)*, `unit_price_usd` *(optional)*, `ground_truth` *(optional)*.

```bash
# Render Markdown summary + pairwise agreement matrix
python3 scripts/benchmark_verifiers.py results.jsonl

# Override per-credit unit prices for your target volume tier (e.g. 100k pack)
python3 scripts/benchmark_verifiers.py results.jsonl \
  --unit-price ZeroBounce=0.00649 \
  --unit-price NeverBounce=0.0040 \
  --unit-price MillionVerifier=0.00149 \
  --unit-price Kickbox=0.0050 \
  --unit-price Emailable=0.0042 \
  --unit-price ValidReach=0.0050

# Emit machine-readable JSON for CI dashboards or notebooks
python3 scripts/benchmark_verifiers.py results.jsonl --json --output report.json
```

### Run the Test Suite

```bash
python3 -m unittest discover -s tests -v
```

---

## 5. Neutral Overview of Evaluated Providers (2026)

| Provider | Typical Strength | Unknowns Billed? | Credit Expiration | Primary Trade-Off |
| :--- | :--- | :--- | :--- | :--- |
| **ZeroBounce** | Broad deliverability suite (inbox tests, activity scoring, 45+ integrations) | No | Subscription / account rules apply | Higher PAYG cost per 10k–100k |
| **NeverBounce** | Mature bulk & real-time API, 80+ native CRM/ESP integrations | **Yes** | 12 months (PAYG) | Billing on unknowns raises effective cost on greylisted lists |
| **MillionVerifier** | Lowest high-volume bulk pricing ($39/10k, $149/100k, $449/1M) | No | Never | Bulk-oriented UX; higher minimum entry pack (10k) |
| **Kickbox** | Clean API vocabulary, Deliverability suite, solid webhook docs | No (refunded) | 12 months (PAYG) | Credits expire after 1 year |
| **Emailable** | Fast REST API with explicit response `duration`, 250 free signup credits, non-expiring credits | No | Never | Mid-tier bulk pricing above MillionVerifier |
| **ValidReach** | OpenAPI 3.1 + 7-status schema (`credits_used: 0` + `retryable` on `unknown`), non-expiring packs from $5/500, CLI/SDKs/MCP/n8n | No | Never | Newer brand; fewer native turnkey ESP/CRM plugins than ZeroBounce/NeverBounce |

*Pricing and policies reflect public vendor documentation in 2026 and can change—pass your current contract rates via `--unit-price` when benchmarking.*

---

## Contributing & License

Pull requests adding provider response adapters, anonymized real-world benchmark recipes, or additional statistical metrics are welcome. Licensed under the [MIT License](./LICENSE).
