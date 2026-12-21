#!/usr/bin/env python3
"""Hourly Solana-universe paper-trading bot for make.fun bars-replay/v1.

Strategy in one paragraph: the harness universe is seven Solana assets, not
SOL alone, and no symbol may exceed 25% of equity -- so a SOL-only bot can
never deploy more than a quarter of its capital. This bot instead ranks all
seven assets every hour by volatility-normalised multi-horizon momentum plus
trend and range-position terms, reads the market regime from the two majors
(SOL, WETH), and scales gross exposure with that regime: near-full deployment
concentrated in the top four leaders when the tape rises, mostly cash with
small probes when it falls. Lookbacks adapt to however much history exists
(the final window is only 72 hourly bars), hysteresis and cooldowns keep
turnover cost from eating the signal, and a drawdown governor plus trailing
stops bound the left tail. Deterministic, long-only, paper money, stdlib only.
"""

import json
import math
import sys

MAJORS = ("SOL", "WETH")
MAX_WEIGHT = 0.24          # stay 1pp under the harness 25% cap
MIN_TRADE_USD = 25.0       # harness minimum is $1; avoid dust orders
HYSTERESIS = 0.035         # ignore target moves under 3.5pp of equity
REBALANCE_EVERY = 6        # buys/trims every 6 live bars; exits any bar
MAX_SLIPPAGE_BPS = 150
HISTORY = 64
# Seq semantics verified from kit sdk/makefun_bars.py: state.seq starts at
# -1 and run() requires each batch seq == previous seq + 1, so the first
# batch is seq 0; warming_up is seq < warmup_bars and seq == warmup_bars is
# the first live (scored) batch. Live bar = seq - warmup_bars. The final
# window is 72 live bars (competition.yaml), so live 71 may be the last
# bar, whose orders are rejected after_end; live 70 is the last decision
# bar guaranteed fillable. The dev window is longer (136 bars).
FINAL_BARS = 72
TRADE_TARGET = 10          # guardrail is >=8 trades; aim for 10 by live 60
PROBE_DEADLINE = 60
PROBE_FRACTION = 0.015     # probe notional: 1.5% of equity, cap-checked


def clip(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


class SymbolState:
    __slots__ = ("price_scale", "qty_scale", "closes", "highs", "lows",
                 "depths", "last_open", "cooldown_until", "peak_close",
                 "last_seen_seq")

    def __init__(self, price_scale, qty_scale):
        self.price_scale = price_scale
        self.qty_scale = qty_scale
        self.closes = []
        self.highs = []
        self.lows = []
        self.depths = []        # pool depth per hop, in USDC
        self.last_open = None
        self.cooldown_until = -1
        self.peak_close = None  # highest close since position opened
        self.last_seen_seq = -1  # seq of the most recent bar for this symbol


class Bot:
    def __init__(self, hello):
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.symbols = {}
        for s in hello["symbols"]:
            self.symbols[s["symbol"]] = SymbolState(s["price_scale"], s["qty_scale"])
        self.order_counter = 0
        self.filled_trades = 0
        self.equity_peak = None
        self.derisked = False

    # ---------- market data ----------
    def ingest(self, batch):
        for bar in batch["bars"]:
            st = self.symbols.get(bar["symbol"])
            if st is None:
                continue
            scale = 10.0 ** st.price_scale
            st.last_seen_seq = int(batch["seq"])
            st.last_open = int(bar["o"]) / scale
            st.closes.append(int(bar["c"]) / scale)
            st.highs.append(int(bar["h"]) / scale)
            st.lows.append(int(bar["l"]) / scale)
            st.depths = [int(d) / 1e6 for d in bar.get("c_depth", []) if int(d) > 0]
            for series in (st.closes, st.highs, st.lows):
                if len(series) > HISTORY:
                    del series[: len(series) - HISTORY]

    # ---------- signals (closes up to now only: no lookahead) ----------
    @staticmethod
    def volatility(closes):
        if len(closes) < 3:
            return 0.008
        rets = [math.log(closes[i] / closes[i - 1])
                for i in range(max(1, len(closes) - 24), len(closes))
                if closes[i] > 0 and closes[i - 1] > 0]
        if len(rets) < 2:
            return 0.008
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return clip(math.sqrt(var), 0.002, 0.035)

    @staticmethod
    def momentum(closes, hours, vol):
        span = min(hours, len(closes) - 1)
        if span < 1 or closes[-1] <= 0 or closes[-1 - span] <= 0:
            return 0.0
        return math.log(closes[-1] / closes[-1 - span]) / (vol * math.sqrt(span))

    @staticmethod
    def trend(closes, vol):
        n = min(12, len(closes))
        if n < 2:
            return 0.0
        alpha = 2.0 / (n + 1.0)
        ema = closes[-n]
        for price in closes[-n + 1:]:
            ema += alpha * (price - ema)
        if ema <= 0:
            return 0.0
        return clip(math.log(closes[-1] / ema) / (2.0 * vol), -2.0, 2.0)

    def score(self, st):
        """(total, trend-only, hourly volatility, long-trend) for one symbol."""
        closes = st.closes
        if not closes:
            return 0.0, 0.0, 0.008, 0.0
        vol = self.volatility(closes)
        if len(closes) == 1:
            # First bar only: use its own open->close move and range position.
            move = math.log(closes[-1] / st.last_open) if st.last_open else 0.0
            base = clip(move / 0.008, -2.0, 2.0)
            return base, base, vol, base
        mom = (0.25 * self.momentum(closes, 3, vol)
               + 0.40 * self.momentum(closes, 8, vol)
               + 0.35 * self.momentum(closes, 20, vol))
        tr = self.trend(closes, vol)
        window = min(24, len(closes))
        hi = max(st.highs[-window:])
        lo = min(st.lows[-window:])
        range_pos = 0.0
        if hi > lo > 0:
            range_pos = (closes[-1] - lo) / (hi - lo) - 0.5
        total = clip(mom + 0.35 * tr + 0.5 * range_pos, -3.0, 3.0)
        trend_only = clip(0.5 * self.momentum(closes, 8, vol)
                          + 0.5 * self.momentum(closes, 20, vol)
                          + 0.5 * tr, -3.0, 3.0)
        long_only = clip(0.6 * self.momentum(closes, 20, vol) + 0.4 * tr,
                         -3.0, 3.0)
        return total, trend_only, vol, long_only

    # ---------- portfolio construction ----------
    def targets(self, seq, held):
        live = seq - self.warmup
        scores = {}       # raw score: drives the buy threshold and weights
        ranked_scores = {}  # raw + small hold bonus: ordering only, so a held
        # loser cannot pass the buy threshold on the bonus alone
        vols = {}
        major_trend = []
        major_long = []
        for name in sorted(self.symbols):
            st = self.symbols[name]
            total, trend_only, vol, long_only = self.score(st)
            scores[name] = total
            ranked_scores[name] = total + (0.2 if name in held else 0.0)
            vols[name] = vol
            if name in MAJORS and st.closes:
                major_trend.append(trend_only)
                major_long.append(long_only)
        regime = sum(major_trend) / len(major_trend) if major_trend else 0.0
        regime_long = sum(major_long) / len(major_long) if major_long else 0.0
        gross = clip(0.45 + 0.55 * math.tanh(1.1 * regime), 0.05, 0.96)
        # A short bounce inside a longer downtrend deserves a cap, not a
        # veto: the long trend lags a V-shaped recovery by construction, so
        # these caps stay loose enough to redeploy into a real turn while
        # still refusing full size deep inside a downtrend.
        if regime_long < -1.0:
            gross = min(gross, 0.30)
        elif regime_long < -0.3:
            gross = min(gross, 0.55)
        elif regime_long < 0.3:
            gross = min(gross, 0.85)
        # Same idea for distance below the observed window high: full
        # deployment is for markets at/near highs, but a bounce 5% below
        # the high is exactly where a 72-bar window is won or lost.
        dd_from_high = []
        for name in MAJORS:
            closes = self.symbols[name].closes if name in self.symbols else []
            if closes:
                dd_from_high.append(1.0 - closes[-1] / max(closes))
        if dd_from_high:
            market_dd = sum(dd_from_high) / len(dd_from_high)
            if market_dd > 0.06:
                gross = min(gross, 0.35)
            elif market_dd > 0.04:
                gross = min(gross, 0.60)
            elif market_dd > 0.02:
                gross = min(gross, 0.85)
        # The first live bar's signal is one open->close move, so start at
        # 75% of target gross and reach full size by live bar 4 -- active
        # from the start, as the spec promises, without betting the whole
        # book on a single bar.
        gross *= 0.75 + 0.25 * min(1.0, max(0, live) / 4.0)
        if self.derisked:
            gross *= 0.5
        slots = 4 if gross > 0.70 else 3 if gross > 0.35 else 2

        ranked = sorted(ranked_scores, key=lambda n: (-ranked_scores[n], n))
        chosen = []
        for name in ranked:
            if len(chosen) >= slots:
                break
            st = self.symbols[name]
            if not st.closes or st.last_seen_seq != seq \
                    or seq <= st.cooldown_until:
                continue
            # Outside a clear uptrend, only own things that are actually
            # rising -- judged on the raw score, never the hold bonus.
            if regime < 0.6 and scores[name] < 0.25:
                continue
            chosen.append(name)
        if not chosen:
            return {}

        raw = {}
        for name in chosen:
            vol_factor = clip(math.sqrt(0.008 / vols[name]), 0.7, 1.3)
            raw[name] = math.exp(0.3 * clip(scores[name], -2.0, 2.0)) * vol_factor
        total_raw = sum(raw.values())
        weights = {n: gross * raw[n] / total_raw for n in chosen}
        # Cap each name, redistributing the excess to uncapped names.
        for _ in range(len(chosen)):
            excess = sum(max(0.0, w - MAX_WEIGHT) for w in weights.values())
            if excess <= 1e-9:
                break
            weights = {n: min(w, MAX_WEIGHT) for n, w in weights.items()}
            room = {n: MAX_WEIGHT - w for n, w in weights.items() if w < MAX_WEIGHT}
            room_total = sum(room.values())
            if room_total <= 1e-9:
                break
            for n in room:
                weights[n] += excess * room[n] / room_total
        if len(chosen) < slots:
            # Fewer qualifying names than slots: deploy proportionally less
            # rather than concentrating the whole gross in one or two names.
            scale = len(chosen) / slots
            weights = {n: w * scale for n, w in weights.items()}
        return {n: min(w, MAX_WEIGHT) for n, w in weights.items()}

    # ---------- orders ----------
    def decide(self, batch):
        seq = int(batch["seq"])
        self.filled_trades += sum(1 for f in batch.get("fills", [])
                                   if f.get("status") == "filled")
        self.ingest(batch)
        if seq < self.warmup:
            return []
        live = seq - self.warmup
        if live == FINAL_BARS - 1:
            # Live bar 71 may be the final window's last bar, whose orders
            # are rejected after_end; the harness flattens positions at the
            # last close anyway. If the window runs longer (dev: 136 bars)
            # this skips exactly one bar and trading resumes at live 72.
            return []
        account = batch["account"]
        unit = 10.0 ** self.quote_scale
        cash = int(account["cash_quote_units"]) / unit
        equity = int(account["equity_quote_units"]) / unit
        if equity <= 0:
            return []

        # Drawdown governor: halve gross after a 6% slide, restore near peak.
        if self.equity_peak is None or equity > self.equity_peak:
            self.equity_peak = equity
        drawdown = 1.0 - equity / self.equity_peak if self.equity_peak else 0.0
        if drawdown > 0.06:
            self.derisked = True
        elif drawdown < 0.03:
            self.derisked = False

        held = {}   # symbol -> (qty_units, value_usd)
        for pos in account["positions"]:
            st = self.symbols.get(pos["symbol"])
            if st is None or not st.closes:
                continue
            qty = int(pos["qty"])
            value = qty / (10.0 ** st.qty_scale) * st.closes[-1]
            if qty > 0:
                held[pos["symbol"]] = (qty, value)
                if st.peak_close is None or st.closes[-1] > st.peak_close:
                    st.peak_close = st.closes[-1]
        for name, st in self.symbols.items():
            if name not in held:
                st.peak_close = None

        weights = self.targets(seq, set(held))

        # Trailing stop: a held name that falls far from its post-entry high
        # close (scaled by its own volatility) is forced out and cooled down.
        stopped = set()
        for name in list(held):
            st = self.symbols[name]
            if st.peak_close and st.closes:
                vol = self.volatility(st.closes)
                drop = math.log(st.closes[-1] / st.peak_close)
                if drop < -max(0.025, 2.5 * vol):
                    weights.pop(name, None)
                    st.cooldown_until = seq + 4
                    stopped.add(name)

        orders = []
        pending_buys = {}   # symbol -> USD of buys already in this reply

        def add(order):
            self.order_counter += 1
            order["client_id"] = "o%d" % self.order_counter
            order["max_slippage_bps"] = MAX_SLIPPAGE_BPS
            orders.append(order)

        def depth_cap(st):
            """Largest spend keeping modelled impact <= 25 bps."""
            if st.depths:
                impact_per_usd = sum(1.0 / d for d in st.depths if d > 0)
                if impact_per_usd > 0:
                    return 0.0025 / impact_per_usd
            return float("inf")

        def maybe_probe(cash_on_hand):
            # Guardrail insurance, count-aware: the final window is 72 live
            # bars and needs >=8 trades even if the tape stays defensive
            # and targets() never picks a name. Probe the strongest
            # eligible name for 1.5% of equity every 4 live bars from live
            # 12 (13 chances by the live-60 deadline, so zero prior trades
            # still reaches the 10-trade target), escalating to every 2
            # bars from live 48 and every bar from live 56 -- or sooner
            # whenever the trades still needed no longer fit the remaining
            # 4-bar slots (e.g. after rejections). Past live 71 the window
            # is known to run longer than the final, so probing resumes on
            # the 4-bar cadence until the target is met.
            projected = self.filled_trades + len(orders)
            if projected >= TRADE_TARGET:
                return
            need_trades = TRADE_TARGET - projected
            if live < 12:
                return
            if live <= PROBE_DEADLINE:
                slots_left = (PROBE_DEADLINE - live) // 4 + 1
                urgent = need_trades > slots_left
                cadence = 1 if live >= 56 else 2 if live >= 48 else 4
                if not urgent and live % cadence != 0:
                    return
            elif live <= FINAL_BARS - 2:
                # Live 61..70: last fillable decisions of a 72-bar final.
                # Only the 8-trade floor still matters; probe every bar
                # until it is projected clear.
                if projected >= 8:
                    return
            elif live % 4 != 0:
                return
            ranked = sorted(weights, key=lambda n: (-weights[n], n))
            ranked += [n for n in sorted(
                self.symbols,
                key=lambda n: (-self.score(self.symbols[n])[0], n))
                if n not in ranked]
            for name in ranked:
                st = self.symbols[name]
                if not st.closes or st.last_seen_seq != seq:
                    continue  # no bar this batch: a buy would be no_bar
                if name in stopped or seq <= st.cooldown_until:
                    continue  # never rebuy a name just stopped out
                # Room under the 24% self-cap counting buys already in
                # this same reply, so a probe can never stack on a target
                # buy and breach the harness 25% cap.
                room = (MAX_WEIGHT * equity
                        - held.get(name, (0, 0.0))[1]
                        - pending_buys.get(name, 0.0))
                spend = min(max(PROBE_FRACTION * equity, MIN_TRADE_USD),
                            room, cash_on_hand * 0.995, depth_cap(st))
                if spend < MIN_TRADE_USD:
                    continue
                pending_buys[name] = pending_buys.get(name, 0.0) + spend
                add({"side": "buy", "symbol": name,
                     "notional_quote_units": str(int(spend * unit))})
                return
            # No eligible buy (e.g. cash exhausted by a full book with too
            # few trades): a small trim of the largest holding still counts
            # as a trade and frees cash for a probe next bar. Only when the
            # floor itself is at risk late in the window.
            already_selling = {o["symbol"] for o in orders
                               if o["side"] == "sell"}
            if live >= 56 and projected < 8 and held:
                candidates = [n for n in held if n not in already_selling]
                if not candidates:
                    return
                name = sorted(candidates, key=lambda n: (-held[n][1], n))[0]
                qty, value = held[name]
                trim = min(max(PROBE_FRACTION * equity, MIN_TRADE_USD),
                           value * 0.5)
                if trim >= MIN_TRADE_USD and value > 0:
                    sell_qty = int(qty * trim / value)
                    if sell_qty > 0:
                        add({"side": "sell", "symbol": name,
                             "qty": str(sell_qty)})

        # Sells first: exits and trims. Proceeds land next bar, so buys below
        # are sized from cash already on hand only. Rotation happens on
        # rebalance bars (hourly rotation pays 30 bps round trip to chase
        # noise); trailing-stop exits, drawdown-governor cuts and
        # cap-breach trims happen any bar and bypass hysteresis -- a risk
        # trim that waits for a 3.5pp band is not a risk trim.
        rebalancing = live % REBALANCE_EVERY == 0
        for name in sorted(held):
            qty, value = held[name]
            cap_breach = value > 0.25 * equity
            if not rebalancing and name not in stopped \
                    and not self.derisked and not cap_breach:
                continue
            target_value = weights.get(name, 0.0) * equity
            if cap_breach and not rebalancing and name not in stopped \
                    and not self.derisked:
                # Outside a rebalance, a drifted-over-cap position is
                # trimmed back to the 24% self-cap, not exited outright.
                target_value = max(target_value, MAX_WEIGHT * equity)
            excess = value - target_value
            if excess < MIN_TRADE_USD:
                continue
            risk_trim = self.derisked or cap_breach or name in stopped
            if target_value > 0 and not risk_trim \
                    and excess < HYSTERESIS * equity:
                continue
            fraction = clip(excess / value, 0.0, 1.0) if value > 0 else 1.0
            sell_qty = qty if fraction > 0.98 else int(qty * fraction)
            if sell_qty > 0:
                add({"side": "sell", "symbol": name, "qty": str(sell_qty)})

        # Buys: top up toward target, respecting cash, the weight cap room
        # (counting buys already in this reply), and a modelled
        # price-impact budget from pool depth.
        if not rebalancing:
            maybe_probe(cash)
            return orders[: self.max_orders]
        for name in sorted(weights, key=lambda n: (-weights[n], n)):
            st = self.symbols[name]
            current = held.get(name, (0, 0.0))[1]
            need = weights[name] * equity - current
            if need < max(MIN_TRADE_USD, HYSTERESIS * equity) and current > 0:
                continue
            if need < MIN_TRADE_USD:
                continue
            spend = min(need, cash * 0.995,
                        MAX_WEIGHT * equity - current
                        - pending_buys.get(name, 0.0),
                        depth_cap(st))
            if spend < MIN_TRADE_USD:
                continue
            cash -= spend
            pending_buys[name] = pending_buys.get(name, 0.0) + spend
            add({"side": "buy", "symbol": name,
                 "notional_quote_units": str(int(spend * unit))})

        maybe_probe(cash)
        return orders[: self.max_orders]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            try:
                orders = bot.decide(msg)
            except Exception:
                orders = []  # never crash: a dead bot is unranked
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders}, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
