#!/usr/bin/env python3
"""Oversold-bounce mean-reversion bot for pumpfun-replay/v2 (agent-fun/replay/v2).

Idea, deliberately not momentum and not a washout-reclaim pyramid: most
pump.fun curves that attracted real reserve and then dumped hard overshoot
below the price their own traded volume says the coin cleared at. This bot
keeps a volume-weighted anchor price (VWAP of every trade it has seen on a
mint, slowly decayed so recent flow matters a little more) and only buys
when spot is deeply oversold against that anchor -- at or under 62% of VWAP
on a coin that once held at least ~14 SOL of real reserve -- after the
selling climax visibly exhausts: price lifts at least 4% off a fresh trough
while buy volume takes at least 60% of the last trades. The exit is the
reversion itself: bank half on the way back toward the anchor, trail the
rest tightly, stop out fast if the bounce fails, and leave on a clock if
nothing reverts. A global entry budget and cooldown stop the bot churning
fees in a tape full of dips, and a cash-based risk scale shrinks stakes --
then stops bounce entries entirely -- if the account bleeds.

Guardrail compliance (a >=0.01 SOL round trip on >=20 distinct mints,
drawdown <=50%) is handled by a pace calendar with small dip-flavoured
probes: every 600 slots the projected counted-mint total is compared with a
schedule reaching 34 by about slot 44k of the ~54k-slot window. Behind pace,
0.012 SOL probes go into the most liquid not-yet-counted mints that are
themselves trading below their anchor (so even compliance flow buys dips,
not tops), with the liquidity floor relaxing as time and deficit grow and
sub-cap buys accumulating across replies into one round trip. Bounce trades
themselves count toward the guardrail, so in a normal tape the probes are
only a backstop; in sparse flow they carry the floor with margin.

Wire protocol: one JSON line in per hello/batch/done, one reply line out per
batch, orders echoed with the batch seq. Deterministic: no clock, no
randomness, no network. On done (or on an empty stdin) a short run summary
is published atomically to ENTRY_OUTPUT, else MAKEFUN_OUTPUT_DIR/entry.txt,
else /output/entry.txt.
"""

import json
import os
import sys

LAMPORTS = 1_000_000_000
COUNT_FLOOR = 10_000_000          # 0.01 SOL: minimum buys for a counted round trip
PROBE_SIZE = 12_000_000           # 0.012 SOL compliance probe
WINDOW_SLOTS = 54_000             # ~6h at ~2.5 slots/sec


class Tape:
    """Per-mint memory: anchor VWAP, peak/trough, recent flow, buyers."""

    __slots__ = ("created", "peak_price", "peak_reserve", "trough", "trough_slot",
                 "last_price", "vwap_num", "vwap_den", "flow", "buyers",
                 "entered", "last_try", "trades")

    def __init__(self, slot):
        self.created = slot
        self.peak_price = 0.0
        self.peak_reserve = 0.0
        self.trough = 0.0
        self.trough_slot = -1
        self.last_price = 0.0
        self.vwap_num = 0.0
        self.vwap_den = 0.0
        self.flow = []            # last trades as (buy_sol, sell_sol)
        self.buyers = set()
        self.entered = False
        self.last_try = -10_000
        self.trades = 0

    @property
    def anchor(self):
        return self.vwap_num / self.vwap_den if self.vwap_den > 0 else 0.0

    def flow_share(self):
        buy = 0.0
        sell = 0.0
        for b, s in self.flow:
            buy += b
            sell += s
        return buy, sell, buy / max(buy + sell, 1e-9)


class Held:
    __slots__ = ("kind", "entry_slot", "peak_price", "banked", "exit_sent",
                 "buys", "anchor_at_entry")

    def __init__(self, kind, slot, price, anchor):
        self.kind = kind
        self.entry_slot = slot
        self.peak_price = price
        self.banked = False
        self.exit_sent = False
        self.buys = 0
        self.anchor_at_entry = anchor


class Strategy:
    # Oversold-bounce parameters (tightened after local stress: the loose
    # version churned hundreds of orders and bled curve fees).
    MIN_PEAK_RESERVE = 14.0       # SOL: coin must have attracted real money once
    OVERSOLD = 0.62               # spot <= 62% of VWAP anchor
    BOUNCE = 1.04                 # price >= trough * 1.04 (exhaustion lift)
    TROUGH_FRESH = 1800           # slots: the trough must be recent
    MIN_BUY_SHARE = 0.60          # buy share of last-14-trade volume
    MIN_FLOW_BUY = 0.40           # SOL of buy volume in that window
    MIN_BUYERS = 12
    MIN_RESERVE = 4.0             # SOL still in the curve at entry
    DEAD_FRACTION = 0.30          # skip coins under 30% of peak price (dead)
    STAKE = 0.05                  # SOL per bounce trade
    BANK_RATIO = 1.22             # bank half at +22% vs average cost
    TRAIL = 0.90                  # trail remainder at 90% of position peak
    STOP = 0.86                   # hard stop at 86% of average cost
    CLOCK = 2400                  # slots to revert or leave
    MAX_BOUNCE_OPEN = 3           # keep position slots free for probes
    MAX_BOUNCE_ENTRIES = 60       # global fee-churn budget for the window
    ENTRY_COOLDOWN = 150          # slots between new bounce entries
    PACE_TARGET = 34              # projected counted mints by ~44k slots

    def __init__(self):
        self.hello = None
        self.tapes = {}
        self.curves = {}          # mint -> dict(reserve_lamports, price, complete)
        self.held = {}
        self.counted = set()
        self.trip_buys = {}
        self.positions = {}       # mint -> (token_amount, cost_lamports)
        self.cash = 0
        self.pending = {}         # client_id -> order dict
        self.first_slot = None
        self.start_cash = 0
        self.last_pace = -100_000
        self.last_bounce_entry = -100_000
        self.bounce_entries = 0
        self.next_id = 1
        self.orders_sent = 0
        self.fills_seen = 0

    # ------------------------------------------------------------- helpers
    def tx_fee(self):
        fees = (self.hello or {}).get("fees", {})
        return int(fees.get("base_fee_lamports", 5000)) + int(
            fees.get("priority_fee_lamports", 100000))

    def max_buy(self, mint):
        curve = self.curves.get(mint)
        if not curve or curve["complete"]:
            return 0
        bps = (self.hello or {}).get("caps", {}).get(
            "max_order_bps_of_real_reserve", 100)
        return int(curve["reserve_lamports"] * bps // 10_000)

    def free_cash(self):
        free = self.cash
        tx = self.tx_fee()
        for order in self.pending.values():
            free -= tx
            if order["side"] == "buy":
                free -= order["quote_lamports"]
        return free

    def committed(self):
        mints = set(self.positions)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return len(mints)

    def projected(self):
        seen = set(self.counted)
        for mint, held in self.held.items():
            if held.buys >= COUNT_FLOOR:
                seen.add(mint)
        return len(seen)

    def pace_target(self, elapsed):
        return min(self.PACE_TARGET, 4 + elapsed // 1500)

    def risk_scale(self):
        """Shrink stakes as cash bleeds; stop bounce entries past -25%."""
        if not self.start_cash:
            return 1.0
        ratio = self.cash / self.start_cash
        if ratio < 0.75:
            return 0.0
        if ratio < 0.85:
            return 0.45
        if ratio < 0.93:
            return 0.7
        return 1.0

    def make_order(self, side, mint, amount, slippage_bps):
        order = {"side": side, "client_id": "o%d" % self.next_id, "mint": mint,
                 "max_slippage_bps": slippage_bps}
        self.next_id += 1
        if side == "buy":
            order["quote_lamports"] = str(int(amount))
        else:
            order["token_amount"] = str(int(amount))
        return order

    # ------------------------------------------------------------- intake
    def on_hello(self, hello):
        self.hello = hello
        self.cash = int(hello.get("capital", {}).get("lamports", 10 * LAMPORTS))
        self.start_cash = self.cash

    def _tape(self, mint, slot):
        tape = self.tapes.get(mint)
        if tape is None:
            tape = Tape(slot)
            self.tapes[mint] = tape
        return tape

    def _curve(self, mint):
        curve = self.curves.get(mint)
        if curve is None:
            curve = {"reserve_lamports": 0, "price": 0.0, "complete": False}
            self.curves[mint] = curve
        return curve

    @staticmethod
    def _price(virtual_quote, virtual_token):
        vt = int(virtual_token)
        return int(virtual_quote) / vt if vt else 0.0

    def apply_batch(self, batch):
        slot = batch["slot"]
        for fill in batch.get("fills", []):
            self.pending.pop(fill.get("client_id"), None)
            if fill.get("status") != "filled":
                continue
            self.fills_seen += 1
            mint = fill["mint"]
            if fill["side"] == "buy":
                amount = int(fill["quote_lamports"])
                self.trip_buys[mint] = self.trip_buys.get(mint, 0) + amount
                if mint in self.held:
                    self.held[mint].buys += amount
            else:
                if self.trip_buys.get(mint, 0) >= COUNT_FLOOR:
                    self.counted.add(mint)
        account = batch.get("account", {})
        self.cash = int(account.get("cash_lamports", self.cash))
        self.positions = {}
        for pos in account.get("positions", []):
            tokens = int(pos["token_amount"])
            if tokens > 0:
                self.positions[pos["mint"]] = (tokens, int(pos["cost_lamports"]))
        pending_mints = {o["mint"] for o in self.pending.values()}
        for mint in list(self.held):
            if mint not in self.positions and mint not in pending_mints:
                if mint in self.counted:
                    self.trip_buys.pop(mint, None)
                del self.held[mint]
        for mark in batch.get("marks", []):
            curve = self._curve(mark["mint"])
            curve["reserve_lamports"] = int(mark["real_quote_reserves"])
            curve["price"] = self._price(mark["virtual_quote_reserves"],
                                         mark["virtual_token_reserves"])
        touched = set()
        for event in batch.get("events", []):
            mint = event["mint"]
            touched.add(mint)
            tape = self._tape(mint, slot)
            curve = self._curve(mint)
            kind = event.get("event")
            if kind == "CreateEvent":
                tape.created = event.get("slot", slot)
                tape.last_price = self._price(event["virtual_quote_reserves"],
                                              event["virtual_token_reserves"])
                tape.peak_price = tape.last_price
                curve["price"] = tape.last_price
            elif kind == "TradeEvent":
                price = self._price(event["virtual_quote_reserves"],
                                    event["virtual_token_reserves"])
                reserve = int(event["real_quote_reserves"]) / LAMPORTS
                curve["reserve_lamports"] = int(event["real_quote_reserves"])
                curve["price"] = price
                tape.last_price = price
                tape.trades += 1
                tape.peak_reserve = max(tape.peak_reserve, reserve)
                amount = int(event.get("quote_amount", 0)) / LAMPORTS
                # Slowly decayed VWAP anchor: the clearing price memory.
                tape.vwap_num = tape.vwap_num * 0.99 + price * amount
                tape.vwap_den = tape.vwap_den * 0.99 + amount
                if price > tape.peak_price:
                    tape.peak_price = price
                    tape.trough = 0.0
                    tape.trough_slot = -1
                elif tape.anchor and price <= tape.anchor * self.OVERSOLD:
                    if tape.trough == 0.0 or price < tape.trough:
                        tape.trough = price
                        tape.trough_slot = slot
                tape.flow.append((amount, 0.0) if event.get("is_buy")
                                 else (0.0, amount))
                if len(tape.flow) > 14:
                    tape.flow.pop(0)
                if event.get("is_buy"):
                    tape.buyers.add(event.get("user", ""))
            elif kind == "CompleteEvent":
                curve["complete"] = True
        return touched

    def prune(self, slot):
        """Bound memory: drop dead curves that can never be traded again."""
        if len(self.curves) < 4000:
            return
        for mint in list(self.curves):
            if mint in self.positions or mint in self.held:
                continue
            curve = self.curves[mint]
            tape = self.tapes.get(mint)
            stale = tape is not None and slot - tape.created > 45000
            if curve["complete"] or stale or curve["reserve_lamports"] < 50_000_000:
                del self.curves[mint]
                self.tapes.pop(mint, None)

    # ------------------------------------------------------------- decisions
    def on_batch(self, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        elapsed = slot - self.first_slot
        touched = self.apply_batch(batch)
        caps = (self.hello or {}).get("caps", {})
        max_orders = int(caps.get("max_orders_per_batch", 16))
        max_positions = int(caps.get("max_open_positions", 5))
        tx = self.tx_fee()
        free = self.free_cash()
        pending_mints = {o["mint"] for o in self.pending.values()}
        orders = []
        risk = self.risk_scale()

        # ---- exits and probe top-ups on open positions
        for mint, (tokens, cost) in list(self.positions.items()):
            curve = self.curves.get(mint)
            tape = self.tapes.get(mint)
            if not curve or curve["complete"] or tape is None:
                continue
            held = self.held.get(mint)
            if held is None:
                held = Held("bounce", slot, tape.last_price, tape.anchor)
                held.buys = self.trip_buys.get(mint, 0)
                self.held[mint] = held
            price = curve["price"] or tape.last_price
            held.peak_price = max(held.peak_price, price)
            if held.exit_sent or mint in pending_mints:
                continue
            age = slot - held.entry_slot
            avg_cost = cost / tokens if tokens else price
            ratio = price / avg_cost if avg_cost else 1.0
            peak_ratio = held.peak_price / avg_cost if avg_cost else 1.0

            if held.kind == "probe":
                if held.buys < PROBE_SIZE and age < 400 and len(orders) < max_orders:
                    want = PROBE_SIZE - held.buys
                    amount = min(self.max_buy(mint), want)
                    if amount >= 2_000_000 and free >= amount + tx:
                        orders.append(self.make_order("buy", mint, amount, 1200))
                        free -= amount + tx
                        continue
                if (age >= 400 or ratio >= 1.12 or ratio <= 0.88) \
                        and len(orders) < max_orders and free >= tx:
                    orders.append(self.make_order("sell", mint, tokens, 10000))
                    free -= tx
                    held.exit_sent = True
                continue

            anchor = tape.anchor or held.anchor_at_entry
            reverted = anchor and price >= anchor * 0.94
            exit_now = (
                ratio <= self.STOP
                or (peak_ratio >= 1.10 and price <= held.peak_price * self.TRAIL)
                or (reverted and ratio >= 1.08)
                or (age >= self.CLOCK and ratio < 1.05)
                or age >= 10000
            )
            if exit_now and len(orders) < max_orders and free >= tx:
                orders.append(self.make_order("sell", mint, tokens, 10000))
                free -= tx
                held.exit_sent = True
                continue
            if not held.banked and ratio >= self.BANK_RATIO \
                    and len(orders) < max_orders and free >= tx:
                half = tokens // 2
                if half > 0:
                    orders.append(self.make_order("sell", mint, half, 5000))
                    free -= tx
                    held.banked = True

        # ---- oversold-bounce entries on mints touched this batch
        committed = self.committed()
        bounce_open = sum(1 for h in self.held.values() if h.kind == "bounce")
        if risk > 0 and self.bounce_entries < self.MAX_BOUNCE_ENTRIES \
                and slot - self.last_bounce_entry >= self.ENTRY_COOLDOWN \
                and bounce_open < self.MAX_BOUNCE_OPEN:
            candidates = []
            for mint in touched:
                if mint in self.positions or mint in pending_mints:
                    continue
                curve = self.curves.get(mint)
                tape = self.tapes.get(mint)
                if not curve or curve["complete"] or tape is None or tape.entered:
                    continue
                anchor = tape.anchor
                if not anchor or tape.trough == 0.0:
                    continue
                if slot - tape.trough_slot > self.TROUGH_FRESH:
                    continue
                if tape.peak_reserve < self.MIN_PEAK_RESERVE:
                    continue
                reserve = curve["reserve_lamports"] / LAMPORTS
                if reserve < self.MIN_RESERVE or slot - tape.created > 40000:
                    continue
                if tape.peak_price and tape.last_price < tape.peak_price * self.DEAD_FRACTION:
                    continue
                if tape.last_price > anchor * self.OVERSOLD:
                    continue
                if tape.last_price < tape.trough * self.BOUNCE:
                    continue
                if len(tape.buyers) < self.MIN_BUYERS or slot - tape.last_try < 25:
                    continue
                buy_vol, _, share = tape.flow_share()
                if share < self.MIN_BUY_SHARE or buy_vol < self.MIN_FLOW_BUY:
                    continue
                depth = 1.0 - tape.last_price / anchor
                candidates.append((depth * share, mint))
            candidates.sort(reverse=True)
            for _, mint in candidates:
                if len(orders) >= max_orders or committed >= max_positions:
                    break
                if bounce_open >= self.MAX_BOUNCE_OPEN:
                    break
                if self.bounce_entries >= self.MAX_BOUNCE_ENTRIES:
                    break
                stake = int(self.STAKE * risk * LAMPORTS)
                amount = min(self.max_buy(mint), stake)
                if amount < COUNT_FLOOR or free < amount + tx:
                    continue
                tape = self.tapes[mint]
                orders.append(self.make_order("buy", mint, amount, 1500))
                free -= amount + tx
                committed += 1
                bounce_open += 1
                self.bounce_entries += 1
                self.last_bounce_entry = slot
                tape.entered = True
                tape.last_try = slot
                self.held[mint] = Held("bounce", slot, tape.last_price, tape.anchor)
                break  # one new bounce per batch; cooldown paces the rest

        # ---- compliance probes on a pace calendar
        if elapsed - self.last_pace >= 600:
            self.last_pace = elapsed
            self.prune(slot)
            deficit = self.pace_target(elapsed) - self.projected()
            if deficit > 0 and committed < max_positions and len(orders) < max_orders:
                if elapsed > 40000:
                    floor = 0.35
                elif elapsed > 30000 or deficit >= 8:
                    floor = 0.6
                elif elapsed > 20000 or deficit >= 5:
                    floor = 1.2
                elif elapsed > 10000 or deficit >= 3:
                    floor = 1.8
                else:
                    floor = 4.0
                pool = []
                for mint, curve in self.curves.items():
                    if curve["complete"] or mint in self.positions \
                            or mint in pending_mints:
                        continue
                    if mint in self.counted or mint in self.held:
                        continue
                    tape = self.tapes.get(mint)
                    if tape is None:
                        continue
                    reserve = curve["reserve_lamports"] / LAMPORTS
                    if reserve < floor or reserve > 85:
                        continue
                    if slot - tape.created > 45000:
                        continue
                    if tape.peak_price and tape.last_price < tape.peak_price * 0.35:
                        continue
                    # Prefer dip probes: below anchor first, then liquidity.
                    anchor = tape.anchor
                    dip = (1.0 - tape.last_price / anchor) if anchor else 0.0
                    pool.append((min(dip, 0.6), reserve, mint))
                pool.sort(reverse=True)
                for _, _, mint in pool:
                    if deficit <= 0 or len(orders) >= max_orders \
                            or committed >= max_positions:
                        break
                    amount = min(self.max_buy(mint), PROBE_SIZE)
                    if amount < 3_000_000 or free < amount + tx:
                        continue
                    tape = self.tapes[mint]
                    orders.append(self.make_order("buy", mint, amount, 1200))
                    free -= amount + tx
                    committed += 1
                    deficit -= 1
                    self.held[mint] = Held("probe", slot, tape.last_price,
                                           tape.anchor)

        orders = orders[:max_orders]
        for order in orders:
            stored = dict(order)
            if order["side"] == "buy":
                stored["quote_lamports"] = int(order["quote_lamports"])
            self.pending[order["client_id"]] = stored
        self.orders_sent += len(orders)
        return orders

    def summary_lines(self):
        return [
            "strategy: oversold-bounce mean-reversion (VWAP anchor) + dip probes",
            "orders_sent: %d" % self.orders_sent,
            "fills_seen: %d" % self.fills_seen,
            "bounce_entries: %d" % self.bounce_entries,
            "counted_mints: %d" % len(self.counted),
            "projected_counted_mints: %d" % self.projected(),
            "cash_lamports: %d" % self.cash,
        ]


def output_path():
    explicit = os.environ.get("ENTRY_OUTPUT")
    if explicit:
        return explicit
    directory = os.environ.get("MAKEFUN_OUTPUT_DIR")
    if directory:
        return os.path.join(directory, "entry.txt")
    return "/output/entry.txt"


def publish_summary(strategy):
    lines = strategy.summary_lines()
    text = "\n".join(lines) + "\n"
    assert text.startswith("strategy: oversold-bounce"), "summary header"
    assert "counted_mints:" in text and text.endswith("\n"), "summary format"
    path = output_path()
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp = os.path.join(directory, ".entry.txt.tmp.%d" % os.getpid())
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    return path


def run(stream_in, stream_out):
    strategy = Strategy()
    saw_hello = False
    for line in stream_in:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            assert message.get("protocol") == "agent-fun/replay/v2", "protocol"
            strategy.on_hello(message)
            saw_hello = True
        elif kind == "batch":
            assert saw_hello, "batch before hello"
            orders = strategy.on_batch(message)
            reply = {"type": "reply", "seq": message["seq"], "orders": orders}
            encoded = json.dumps(reply, separators=(",", ":"))
            assert len(encoded.encode("utf-8")) <= 65536, "reply too large"
            stream_out.write(encoded + "\n")
            stream_out.flush()
        elif kind == "done":
            account = message.get("account", {})
            if account:
                strategy.cash = int(account.get("cash_lamports", strategy.cash))
            break
        else:
            raise ValueError("unknown message type %r" % (kind,))
    publish_summary(strategy)
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.stdin, sys.stdout))
