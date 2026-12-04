# Gold V Trap paper comparison

**Decision on 4 December 2026.** Keep both trap directions as signal-only watches. A mandatory hourly close took one of 20 comparable historical opportunities. Requiring more room to the targets also reduced first-target precision. The proposed improvement is to show how much reward is still available at the current quote and record subsequent outcomes separately for BUYs and SELLs.

[Download the per-setup comparison](dec-2026-paper-outcomes.csv)

## Recorded alerts

The dashboard returned nine rows as of 4 December. Two rows described the same 28 October short. Two distinct older shorts had a first target above their entry. The 25 September short had an incomplete eight-hour observation window across the Friday market close. Five distinct alerts had usable first-target outcomes. Entries below are simulated at the first minute open after the alert, with a total adverse cost of USD 2 per ounce.

| Alert | Direction | Published entry | Simulated entry after cost | First-target outcome | Net R |
|---|---|---:|---:|---|---:|
| 7 Aug | BUY | 4,249.81 | 4,251.19 | Target | +0.84 |
| 10 Sep | BUY | 4,396.07 | 4,397.16 | Target | +0.18 |
| 13 Oct | SELL | 4,188.69 | 4,185.30 | Target | +1.10 |
| 23 Nov | SELL | 3,614.39 | 3,610.40 | Stop | −1.00 |
| 26 Nov | SELL | 3,569.39 | 3,567.72 | Eight-hour timeout | −0.48 |

The baseline averaged +0.13R over these five alerts. The two BUYs averaged +0.51R. The three SELLs averaged −0.13R. On the same five opportunities, compulsory hourly confirmation filled zero. The immediate target-room check and the 30-minute price-retest rule each kept the October winner and the November stop. These small counts leave the direction-specific edge undetermined. [Dashboard alert ledger](https://xauusd-anwar.duckdns.org/api/v1/vp-trap/signals?limit=200)

## Historical replay

The archive supplied 62,088 M15 gold candles from 19 April 2024 to 3 December 2026. Applying the dashboard's profile, zone and scoring functions produced 27 candidates and 26 distinct plans. Twenty had comparable paper outcomes across all four rules. The reconstruction reproduced the same direction and UTC date for all six distinct logged plans with valid stops and targets, including the September setup with an incomplete price path. Recorded and reconstructed samples overlap.

| Rule | Fills out of 20 | TP1 / stop / timeout | Mean net R per fill | Net R per original opportunity | Baseline TP1 hits filtered out |
|---|---:|---|---:|---:|---:|
| Current trigger | 20 | 8 / 9 / 3 | −0.195 | −0.195 | 0 |
| Require room at the first open | 8 | 2 / 5 / 1 | −0.163 | −0.065 | 6 |
| Require hourly confirmation and room | 1 | 1 / 0 / 0 | +1.173 | +0.059 | 7 |
| Allow up to 30 minutes for sufficient room | 10 | 2 / 6 / 2 | −0.227 | −0.114 | 6 |

On the current trigger, reconstructed BUYs hit TP1 on 5 of 12 comparable entries and averaged −0.298R. SELLs hit on 3 of 8 and averaged −0.041R. The hourly rule filled one BUY and zero SELLs. Prices in the public archive come from an independently maintained OANDA v20 collector. A cross-check of 6,185 overlapping M15 closes against the dashboard's TradingView OANDA feed gave a median absolute difference of zero. [OANDA archive and collection method](https://github.com/user1-2-3-4/oanda-data-collector)

**Checks on the result**

- In calendar 2025, the current trigger reached TP1 on 1 of 7 comparable opportunities and averaged −0.850R. The target-room and delayed price-retest variants took four and five trades respectively, all stopped. The hourly variant took zero. The calendar slice was specified before inspecting this archive.
- Restricting the full comparison to opportunities with a complete observation window for every possible entry gave 16 pairs. The current rule hit 6 of 16 and averaged −0.372R. Six incomplete baseline paths in the full archive remain unscored. Hits before a subsequent market closure can still be known, which is why the full-window check is included.
- At a USD 4 per ounce cost assumption, the comparable baseline sample was 18 with 6 TP1 hits and −0.287R per fill. The hourly variant filled zero. Spread, slippage and commissions on the user's account were unavailable. These are cost scenarios.
- On the 13 October short, the next-minute quote was 4,187.295. The next M15 open was 4,177.275. The simulated first-target payoff fell from +1.105R to +0.298R with the same stop, target and costs.

## Rules and interpretation

- R is the distance from the modeled fill to the original stop. Both models of entry timing use the first available bar open at or after the decision. The assumed USD 2 per ounce friction includes the entire modeled cost and is charged adversely at entry. Stops and targets stay fixed.
- Precision is the share of filled, resolved paper entries that reach TP1 before the stop within eight clock hours. Timeouts count in the denominator and realize the last observable close. The return comparison exits the entire modeled position at TP1. The production strategy can leave a runner for TP2, so this measures first-target performance.
- A gap through the stop exits at the worse open. A gap through TP1 gets the target price. When both barriers are touched inside the same bar and the open cannot order the hits, the stop takes precedence. A missing bar before resolution, including a market closure, leaves the outcome unresolved. If a barrier is inside the partly elapsed candle containing a recorded alert, ordering is uncertain and the alert is excluded.
- The hourly rule gets one decision at the first hourly close at or after the watch. It requires both of the scanner's structure conditions against the prior seven hourly bars and room for TP1 of at least 1R and TP2 of at least 1.8R at the executable quote. A prior touch of the stop or TP1 cancels the delayed entry.
- The immediate price rule checks the same target room at the first open. Its retest version checks again 15 and 30 minutes later. Only observable opens count as fills. A stop or target touch while waiting cancels the watch.
- The reconstructed scanner uses completed candles, a score of 70, the 10-point countertrend increment, 1.8R to TP2 and tick volume. It takes the first eligible plan per zone per UTC date. The replay assumes a clear news flag and an unavailable liquidity map. Historic Telegram delivery, actual spreads and intrabar fills cannot be reconstructed from these inputs.
- Returns per original opportunity include zero for a known abstention. The comparison requires a resolved baseline and resolved or explicitly skipped variants. The JSON also reports full counts for gaps, invalid plans and skips before pairing.

## Price information for an alert

For a target multiple *k*, the cost-adjusted fill at the boundary is *(target + k × stop) / (1 + k)*. The report uses the stricter boundary across TP1 at 1R and TP2 at 1.8R. For a BUY, subtract the assumed cost from the lower fill boundary to get the maximum acceptable quote. For a SELL, add the cost to the higher boundary to get the minimum quote.

The 13 October SELL needed approximately **4,186.83 or higher** to preserve both reward thresholds under the USD 2 assumption. The first minute still offered that price. By the next quarter-hour the opportunity had moved too far. The 23 November short also qualified on price and was stopped. This field measures entry economics. It cannot predict direction.

## Forward paper review

The report groups recorded watches from **4 December 2026 at 00:00 UTC** into a separate prospective sample. Review each direction against its own baseline. For any future rule change, require a higher first-target hit rate and positive net R per original opportunity that beats the baseline on fresh alerts after actual trading costs. Inspect the number of fills, missed winners, data gaps and sensitivity to higher costs before considering live routing. This research tool runs on demand and uses read-only price and alert sources.

From the repository root with the backend's Python dependencies installed, these commands reproduce the historical study. Use a new snapshot directory for each study. The capture records the archive revision and whether the dashboard's 200-alert limit was reached.

```sh
python research/vp_trap/snapshot.py /tmp/xau-paper-snapshot --revision 9d301abfe112d8124279748f9d6d1c9a653ef319
PYTHONPATH=backend python research/vp_trap/replay.py /tmp/xau-paper-snapshot --as-of 2026-12-03T11:30Z --reconstruct > /tmp/xau-paper-results.json
PYTHONPATH=backend python -m pytest -q research/vp_trap/test_paper.py
```

For a forward review, omit the archive revision and the historical cutoff. The output contains separate recorded and reconstructed samples, by direction and period, plus the modeled entry, exit, price boundary and reason for every decision. A fresh archive can lag the dashboard. Re-run with a later snapshot to resolve recent alerts.
