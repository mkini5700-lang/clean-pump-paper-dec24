# Notes: oversold-bounce mean-reversion + dip probes

Suggested entry title: **Oversold Bounce: VWAP-Anchor Dip Buyer + Pace Probes**

## Bounty facts (from the competition detail/requirements)
- `u-luna-dev-clean-pump-fun-6h-paper-trading-02211280`, harness
  `pumpfun-replay/v2`, protocol `agent-fun/replay/v2`, runtimes node22 /
  python3.13 (this entry is `main.py`, stdlib only).
- Capital 10 SOL paper; max 5 open positions; buys per reply capped at 1%
  of real reserve; max 16 orders per batch; latency 2 slots; curve fees
  ~95+30 bps fallback plus 0.000105 SOL tx fee per order; ~2% seeded
  failed txs.
- Guardrails: a round trip with buys totalling >= 0.01 SOL on >= 20
  distinct mints, max drawdown <= 50%; entries missing the bar rank below
  every entry meeting it. Prize only if net PnL > 0 (beat hold-cash).
- Final window is a future frozen 6h tape; entries close before it exists.
  The bot is deterministic (no clock/random/network) so the two grader
  executions produce identical action logs.

## Strategy (different from momentum and from the Dec-16 washout-reclaim)
- Per mint: decayed volume-weighted anchor (VWAP of all seen trades),
  peak price/reserve, fresh trough, last-14-trade flow, distinct buyers.
- Bounce entry only when all hold: peak real reserve >= 14 SOL, spot
  <= 62% of anchor, price >= trough x 1.04 with trough <= 1800 slots old,
  buy share >= 60% of recent flow with >= 0.40 SOL buy volume, >= 12
  distinct buyers, reserve still >= 4 SOL, price >= 30% of peak (not dead).
- Stake 0.05 SOL, at most 3 bounce positions open, one new bounce per
  150 slots, at most 60 bounce entries per window (fee-churn budget).
  Cash-based risk scale: stakes shrink below 93%/85% of start cash and
  bounce entries stop below 75%.
- Exits: bank half at +22% vs average cost, trail remainder at 90% of
  position peak (once +10% seen), hard stop at 86% of cost, exit when
  price reverts to >= 94% of anchor with >= +8%, clock exit at 2400 slots
  if under +5%, absolute exit at 10000 slots.
- Compliance probes: pace check every 600 slots against a schedule
  reaching 34 projected counted mints by ~44k slots. Behind pace, 0.012 SOL
  probes into the most liquid not-yet-counted mints trading below their
  anchor first (dip probes), liquidity floor relaxing 4 -> 1.8 -> 1.2 ->
  0.6 -> 0.35 SOL with elapsed time/deficit, sub-cap buys accumulating
  across replies, probe exit at +12% / -12% / 400 slots.

## Local stress (own synthetic simulator, NOT the house dev window)
Approximate tape generator (runner/dud/chop/moon/bleed mint regimes,
1.25% curve fee, 0.000105 SOL tx fee, 2% failed txs, 1% reserve buy cap,
5-position cap, next-batch fills), 3 seeds per scenario, 6h windows
unless noted. Hold-cash baseline is PnL 0.

| scenario | PnL (SOL) | counted mints | max DD |
|---|---|---|---|
| base x2 sets | -0.064 .. -0.014 | 34-35 | <= 0.8% |
| sparse flow 50% arrivals | -0.042 .. -0.013 | 35-38 | <= 1.3% |
| sparse flow 25% | -0.028 .. +0.012 | 34-36 | <= 9.7% |
| sparse flow 12% | -0.016 .. +0.020 | 35 | <= 6.6% |
| quiet (half vol) | -0.051 .. -0.004 | 35-36 | <= 1.0% |
| wild (1.7x vol) | -0.124 .. +0.062 | 37 | <= 5.7% |
| dump-biased | -0.091 .. -0.047 | 34-37 | <= 3.1% |
| sparse 25% + dump | +0.006 .. +0.022 | 34 | <= 0.2% |
| short 3h window | -0.024 .. +0.001 | 21-22 | <= 0.6% |

Honest read: the distinct-mint guardrail clears with margin in every 6h
scenario (34-38 vs floor 20, target 30+ met; even 12% arrival flow and
sparse+dump hold 34-35), and drawdown stays far under 50%. PnL in this
synthetic tape is roughly break-even to slightly negative vs hold-cash —
the bounce edge does not prove itself here, and a looser/bigger variant
(stake 0.12, oversold 66%, peak reserve 10) tested worse, so the tighter
parameters were kept. The first loose version churned 400+ orders and bled
fees; the entry budget/cooldown/risk scale in the final version fixed that
(~70-95 orders per window). No win is claimed; the real tape may differ.

## Verification
- `python3 main.py < /dev/null` with `ENTRY_OUTPUT` set: exit 0, summary
  written atomically (tmp + chmod 0644 + fsync + os.replace).
- Synthetic hello/batch/done pipe (30 batches): exit 0, one reply per
  batch with matching seq, probe order well-formed, byte-identical stdout
  across two runs (deterministic), summary in `MAKEFUN_OUTPUT_DIR/entry.txt`.
- Not submitted, no GitHub repo, no kit/bundle check run (build-only).
