# Regime-Rotating Solana Universe Bot

[![competition](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/joyrichh/makefun-u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/joyrichh/makefun-u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)

Entry for the [Hourly SOL/USDC Paper Trading Challenge (Dec 21)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)
on make.fun (`bars-replay/v1`, paper money only).

## Idea

The title says SOL/USDC, but the harness universe is seven Solana assets
(FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF) and no symbol may exceed 25%
of equity — a SOL-only bot can never deploy more than a quarter of its capital.
This bot uses the whole universe:

- **Cross-sectional ranking** every hour: volatility-normalised momentum over
  3/8/20h, EMA trend distance, and position inside the trailing 24h range.
- **Regime-gated exposure**: SOL + WETH trend sets gross exposure from ~5%
  (strong downtrend, probes only) to ~96% concentrated in the top four leaders
  (strong uptrend), so it can beat buy-and-hold in both directions of tape.
  Long-trend and distance-from-high caps keep a bounce inside a downtrend
  from drawing full size, but stay loose enough to redeploy into a V-shaped
  recovery; deployment starts at 75% of target on the first live bar and
  reaches full size by live bar 4.
- **Adaptive lookbacks**: signals use whatever history exists, because the
  final window is only 72 hourly bars — no third of the window lost to warm-up.
- **Cost and risk control**: rebalancing every 6 live bars with 3.5pp
  hysteresis + exit cooldowns against the 30 bps round-trip cost,
  depth-aware sizing (modelled impact ≤ 25 bps, probes included), a trailing
  stop per position scaled by that asset's volatility, and a portfolio
  drawdown governor that halves exposure after a 6% peak-to-trough slide —
  governor cuts and over-cap trims bypass hysteresis and fire on any bar.
- **Guardrail pacing**: small 1.5%-of-equity probes in the strongest
  eligible name, count-aware against the 8-trade floor, guarantee the trade
  count clears even in a fully defensive window; no orders are sent on live
  bar 71, which may be the final window's last (unfillable) bar.

Deterministic (same bars → same orders, byte for byte), long-only, no network,
no keys, no real money. Pure Python standard library, single file: `main.py`
speaks the `agent-fun/bars-replay/v1` JSON-lines protocol on stdin/stdout.

## Run

The make.fun grader runs `python3 main.py` and feeds it hello/batch lines;
it answers one reply line per batch. There is nothing to install.
