# Bitcoin settlement comparison, December 12, 2026

**Keep the two 15-minute contracts out of the equivalence matcher.** We found
four opposite settlements in 664 paired markets in the December 5–11 UTC week.
For example, in the window opening December 9 at 16:45 UTC,
[Kalshi](https://external-api.kalshi.com/trade-api/v2/markets/KXBTC15M-26DEC091200-00)
went from 50,702.01 to 50,702.22, while
[Polymarket](https://gamma-api.polymarket.com/markets/slug/btc-updown-15m-1796834700)
went from about 50,692.97 to 50,692.01. Kalshi YES and Polymarket Down
both paid. The reverse pair paid zero.

## Challenges 1 and 2

The exact settlement index matters to pricing and hedging. Kalshi uses CF
Benchmarks BRTI averages rounded to cents. Polymarket specifies Chainlink BTC/USD
60-second time-weighted averages. Both award a tie to Up. We compare identical
UTC windows using each venue's reported outcomes and independently check the sign
of each move. The opening timestamp is Polymarket's event start, distinct from
the listing creation time.

| UTC opening dates | Valid pairs | Opposite | Kalshi up, Poly down | Kalshi down, Poly up |
| --- | ---: | ---: | ---: | ---: |
| Dec 5–11, primary rule | 664 | 4 (0.60%) | 2 | 2 |
| Nov 28–Dec 4, primary rule | 29 | 0 | 0 | 0 |
| Nov 28–Dec 4, older rule, exploratory | 634 | 5 (0.79%) | 5 | 0 |

The first week's disagreements occurred December 7 at 20:30, December 9 at
16:45 and 21:00, and December 11 at 09:15 UTC. The median absolute difference
between the two fractional moves was 0.452 basis points and the largest was
4.390. One basis point is 0.01% of the underlying price.

| Absolute final Kalshi move | Dec 5–11 disagreements / pairs | Older wording, exploratory |
| --- | ---: | ---: |
| Up to 1 bp | 4 / 16 | 4 / 27 |
| Over 1 through 5 bp | 0 / 74 | 1 / 109 |
| Over 5 through 10 bp | 0 / 78 | 0 / 106 |
| Over 10 bp | 0 / 496 | 0 / 392 |

**Limits.** These groups use the final move. An entry rule based on them would
look into the future. The overall disagreement rate need not apply to the
moments when quoted prices diverge. Consecutive windows share a fixing. There
are no contemporaneous execution prices, market impact, fees or P&L here.

Both weeks had 672 Polymarket rows and 664 Kalshi rows. The missing Kalshi
closes were December 3 and 10, 08:15 through 10:00 UTC. The same gap recurred
on both Thursdays. Its cause is unverified.

The second week's check under the original rules **failed to replicate the
coverage**. Of the earlier week's Polymarket records, 364 had only the older
resolution field and 279 more failed the exact rule check. All 643 used older
wording that leaves the opening reference less clear. Only 29 passed the
primary checks, none within 1 bp. With 635 unpaired Kalshi records the primary
disagreement fraction could be anywhere from 0 to 95.63% for that week.

After looking at the raw outcomes, we separately checked those older descriptions
by a second pinned hash, including the v1 resolution field where applicable.
They still require the same 60-second configuration and payout checks. Eight
had no Kalshi record and one lacked a final price. The resulting 634 pairs
are an exploratory diagnostic only. One disagreement was beyond 1 bp.
No matching rule was widened. See ADR-042 for the order of decisions.

## Reproduce

The [Kalshi snapshot](window-forecasts.md#btc-volatility-from-public-settlements)
and [Polymarket Gamma](https://docs.polymarket.com/api-reference/markets/list-markets)
snapshots were retrieved with keyless HTTPS reads. All 28 Gamma requests
succeeded. Local data is ignored by Git. To replay a saved week run the last
command alone. For a new download use fresh directories. Use 20261205 and
2026-12-05 for the preceding week.

```bash
export PYTHONPATH=src
.venv/bin/python studies/lbtrading/window_volatility.py fetch \
  data/btc-volatility-20261212-observed --end 2026-12-12 --allow-gaps
.venv/bin/python studies/lbtrading/window_basis.py fetch \
  data/btc-volatility-20261212-observed data/btc-basis-20261212
.venv/bin/python studies/lbtrading/window_basis.py report \
  data/btc-volatility-20261212-observed data/btc-basis-20261212 \
  --output data/btc-basis-20261212/replay.json
```

The fetch command freezes the plan and saves one receipt and raw response per
48 requested slugs, up to 5 MB plus one detection byte. Failed reads are
retained. Report checks raw hashes and the Kalshi week, rejects duplicate
conditions and slugs, validates timestamps, resolution source, exact normalized
rule text, configuration, prices and outcomes. It prints the primary summary.
An optional new output path saves every slot, group and earlier-rule diagnostic.
The report exits nonzero for Gamma exclusions or zero pairs, including the
preceding week. Previously disclosed missing Kalshi windows are counted separately.

| Week ending UTC | SHA-256 of Kalshi response | SHA-256 of concatenated lowercase Gamma response hex digests in batch order |
| --- | --- | --- |
| Dec 12 | `15c34239f0fd2472219f6456e65faf2d32369dd23986e98b269f870e1126b9c5` | `fc7e61f137fc3de83bb3119879ccfdc75d47ee655776064a841ce5a8ceed0693` |
| Dec 5 | `efd8df9e0e729349dbae890e8fe76da9883ddc5fcd3b0406ebdf11a1dbb6c263` | `5f16a1515053baf50e91a7b3b1b5613d7b21f4468ebc531f309e498da92d1e0f` |
