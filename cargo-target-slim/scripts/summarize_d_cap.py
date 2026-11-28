#!/usr/bin/env python3
"""Per-run summary of results/d-cap-results.csv (target+store totals, evictions, reuse hit rate)."""
import csv, collections, sys
from pathlib import Path
SOFT = 100_000_000
rows = list(csv.DictReader(open(Path(__file__).resolve().parent.parent / "results" / "d-cap-results.csv")))
by = collections.OrderedDict()
for r in rows:
    by.setdefault(r["run"], []).append(r)
print("| run | final total | peak total | <=100MB | final target | final store | evict(budget/unit-keep) | reuse steps hit | rustc on reuse steps | tests ok | sha==orig on A |")
print("|---|---|---|---|---|---|---|---|---|---|---|")
mb = lambda b: f"{int(b)/1e6:.2f} MB"
for run, rs in by.items():
    last = rs[-1]
    peak = max(int(r["total_bytes"]) for r in rs)
    exp = [r for r in rs if r["reuse_expected"] == "true"]
    hits = [r for r in exp if int(r["rustc_invocations"]) == 0]
    rustc_reuse = sum(int(r["rustc_invocations"]) for r in exp)
    ok = all(r["rc"] == "0" and r["tests_failed"] == "0" for r in rs)
    shas = [r["binary_sha_match_original"] for r in rs if r["binary_sha_match_original"] not in ("n/a", "")]
    shaok = "n/a" if not shas else f"{sum(s in ('true','orig') for s in shas)}/{len(shas)}"
    print(f"| {run} | {mb(last['total_bytes'])} | {mb(peak)} | {'yes' if peak <= SOFT else 'NO'} | {mb(last['target_bytes'])} | {mb(last['store_bytes'])} | {last['evictions_budget']}/{last['evictions_unit_keep']} | {len(hits)}/{len(exp)} | {rustc_reuse} | {ok} | {shaok} |")
