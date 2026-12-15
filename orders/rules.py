"""
ATIP — Buy/Sell Target & Stoploss Rules Engine
=================================================
Lets you set a per-stock Buy/Sell target (price or %) with an optional
stoploss (% or ₹ move), and a quantity (shares or ₹ amount). When the
live/last price crosses the target or stoploss, the rule is flagged for
your confirmation — it does NOT place an order by itself.

DESIGN — WHY THIS DOESN'T AUTO-EXECUTE (read orders/broker.py's
docstring first if you haven't):
    orders/broker.py already documents, from your own atip.log, that
    this process has gone silent for 2+ hours (machine sleep/network drop)
    and hit unhandled tracebacks on catch-up. That's exactly the failure
    profile where an unattended auto-trigger-and-execute loop can fire a
    stale or duplicate order. So this module keeps the same split that
    orders.py already established: automatic MONITORING (safe, read-only —
    just flags a rule as PENDING_CONFIRMATION), manual EXECUTION (you tap
    confirm, which calls place_buy_order/place_sell_order with confirm=True,
    funds-checked, logged to order_log same as any other order from this
    system). A rule can be set to require_confirmation=False to skip the
    tap, but that's an explicit per-rule opt-out of the safety default —
    not something to flip without having watched it behave correctly in
    dry-run/confirmed mode first.

Monitoring itself runs from a background thread started by the dashboard
process (see server.py) — separate from pipeline/scheduler.py, so it
doesn't inherit the scheduler's documented catch-up-burst risk, and it
naturally stops if the dashboard isn't running.
"""
from __future__ import annotations

import logging
import math
import uuid
from datetime import datetime, timedelta

from db.schema import get_connection
from data.dhan import get_security_id, fetch_live_quotes
from orders.broker import place_buy_order, place_sell_order

log = logging.getLogger(__name__)

ACTIVE = "ACTIVE"
PENDING_CONFIRMATION = "PENDING_CONFIRMATION"
EXECUTED = "EXECUTED"
FAILED = "FAILED"
EXPIRED = "EXPIRED"
CANCELLED = "CANCELLED"

# Roles within a bracket. A plain standalone rule is an ENTRY with no siblings.
ROLE_ENTRY = "ENTRY"
ROLE_TARGET = "TARGET"      # take-profit leg of a bracket
ROLE_STOP = "STOP"          # protective stop leg of a bracket

# Trigger direction — which way the price has to cross the trigger to fire.
# This is what makes a protective stop expressible at all: before this column
# existed, direction was implied by side (BUY => BELOW, SELL => ABOVE), so
# "sell if it FALLS to X" — the definition of a stoploss — could not be
# represented, and the old stoploss_* fields were unreachable dead weight.
DIR_BELOW = "BELOW"         # fires when price <= trigger
DIR_ABOVE = "ABOVE"         # fires when price >= trigger

# Was 120s, which meant a trigger you didn't happen to be watching in the
# browser expired ~2 minutes later, silently. Long window + a re-validation
# on confirm (MAX_CONFIRM_SLIPPAGE_PCT) is safer than a short one: you get
# the chance to act, and a confirmation that arrives after the price has run
# away is refused rather than filled at a price you never agreed to.
CONFIRMATION_WINDOW_SECONDS = 1800          # 30 minutes

# On confirming a pending rule, refuse if the live price has moved further
# than this against you versus the price that triggered it.
MAX_CONFIRM_SLIPPAGE_PCT = 1.0

# Auto-execution (require_confirmation=False, incl. bracket exit legs) refuses
# to act on a quote older than this. Directly targets the failure mode
# orders/broker.py documents from atip.log — this process going silent for
# 2+ hours and then acting on stale state the moment it wakes up.
MAX_QUOTE_AGE_SECONDS = 180


# ═════════════════════════════════════════════════════════════════════════
#  SCHEMA (self-migrating, same pattern as db/schema.py)
# ═════════════════════════════════════════════════════════════════════════

def _ensure_table(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS order_rules (
            id                    TEXT PRIMARY KEY,
            symbol                TEXT NOT NULL,
            side                  TEXT NOT NULL,
            trigger_type          TEXT NOT NULL,
            trigger_value         REAL,
            trigger_percent       REAL,
            reference_price       REAL NOT NULL,
            resolved_trigger_price REAL NOT NULL,
            quantity_type         TEXT NOT NULL,
            quantity_value        REAL NOT NULL,
            stoploss_type         TEXT,
            stoploss_value        REAL,
            resolved_stoploss_price REAL,
            product_type          TEXT NOT NULL DEFAULT 'CNC',
            order_type            TEXT NOT NULL DEFAULT 'MARKET',
            limit_price           REAL,
            require_confirmation  INTEGER NOT NULL DEFAULT 1,
            status                TEXT NOT NULL DEFAULT 'ACTIVE',
            notes                 TEXT DEFAULT '',
            created_at            TEXT NOT NULL,
            updated_at            TEXT NOT NULL,
            triggered_at          TEXT,
            trigger_hit_price     REAL,
            confirmation_expires_at TEXT,
            dhan_order_id         TEXT,
            execution_price       REAL,
            execution_quantity    REAL,
            execution_error       TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_order_rules_symbol ON order_rules(symbol)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_order_rules_status ON order_rules(status)")
    _migrate_bracket_columns(conn)
    conn.commit()


def _migrate_bracket_columns(conn):
    """
    Self-healing, additive migration — same non-destructive ALTER TABLE ADD
    COLUMN pattern as db/schema.py. Adds bracket/OCO/direction support to
    order_rules created before it existed. Never drops or rewrites a row.
    """
    try:
        existing = {r[1] for r in conn.execute("PRAGMA table_info(order_rules)").fetchall()}
    except Exception:
        return
    additions = {
        "trigger_direction": "TEXT",       # BELOW | ABOVE
        "role": "TEXT",                    # ENTRY | TARGET | STOP
        "parent_rule_id": "TEXT",          # entry rule this leg protects
        "oco_group_id": "TEXT",            # legs sharing this are mutually exclusive
        "bracket_target_pct": "REAL",      # on an ENTRY: build a TARGET leg at +x%
        "bracket_target2_pct": "REAL",     # optional second target
        "bracket_stop_pct": "REAL",        # on an ENTRY: build a STOP leg at -x%
        "bracket_auto_exit": "INTEGER",    # exit legs execute without a tap
        "bracket_target_split": "REAL",    # fraction of qty exiting at target 1 (0.5 = half)
        "bracket_partial": "INTEGER",      # 1: target 1 sells only the split share and no second target follows
        # ── trailing stop ──
        "trail_enabled": "INTEGER",
        "trail_type": "TEXT",              # PERCENT | AMOUNT
        "trail_value": "REAL",             # distance kept below the high-water mark
        "trail_jump": "REAL",              # only move the stop in steps this big (0 = continuous)
        "trail_high_water": "REAL",        # best price seen since the leg opened
        "trail_moves": "INTEGER",          # how many times the stop has ratcheted
        "trail_after_pct": "REAL",         # on an ENTRY: the stop starts trailing only x% past the fill
        "trail_activate_price": "REAL",    # on a STOP leg: the price where its trailing starts
        # ── time-bound exit ──
        "bracket_target_after_days": "REAL",  # on an ENTRY: its TARGET leg may fire only x days after the fill
        "not_before": "TEXT",              # on a leg: not tested before this time
        # ── broker-side placement (Dhan GTT / bracket / super order) ──
        "broker_leg_type": "TEXT",         # which broker mechanism holds this leg, if any
        "broker_leg_id": "TEXT",           # Dhan's id for it
        # ── KGF-02 / KGF-13 (16 Nov 2026): what an auto-pick was priced on, and the arm's time exit ──
        "signal_close": "REAL",            # the signal day's close the pick was ranked on
        "pick_ltp": "REAL",                # the live LTP (<= 60 s old) the pick was priced on
        "pick_ltp_ts": "TEXT",             # that LTP's timestamp
        "max_hold_days": "REAL",           # on an ENTRY: sell what is held at the close of the Nth trading day
        "algo_ref": "TEXT",                # the DUMMY- record (orders/algo_gtt.py) this entry mirrors
    }
    added = []
    for col, typ in additions.items():
        if col not in existing:
            try:
                conn.execute(f"ALTER TABLE order_rules ADD COLUMN {col} {typ}")
                added.append(col)
            except Exception as e:
                log.warning(f"  order_rules migration skipped {col}: {e}")
    if added:
        # Backfill semantics for pre-existing rules so their behaviour is
        # unchanged: direction implied by side, and they're standalone entries.
        conn.execute("UPDATE order_rules SET trigger_direction=CASE WHEN side='BUY' THEN ? ELSE ? END "
                     "WHERE trigger_direction IS NULL", (DIR_BELOW, DIR_ABOVE))
        conn.execute(f"UPDATE order_rules SET role='{ROLE_ENTRY}' WHERE role IS NULL")
        conn.commit()
        log.info(f"  ✓ order_rules migrated — added: {', '.join(added)}")


def init_orders_table():
    conn = get_connection()
    try:
        _ensure_table(conn)
    finally:
        conn.close()


# ═════════════════════════════════════════════════════════════════════════
#  CRUD
# ═════════════════════════════════════════════════════════════════════════

def _resolve_trigger_price(trigger_type, trigger_value, trigger_percent, reference_price):
    if trigger_type == "PRICE":
        return round(float(trigger_value), 2)
    return round(reference_price * (1 + float(trigger_percent) / 100), 2)


def _on_tick(symbol, price, direction):
    """KGF-04 (16 Nov 2026): a trigger or limit on the exchange tick (orders/ticks.py), rounded the way that never
    trades worse than asked: a level the price must FALL to (a BUY limit, a long's stop) rounds down, one it must RISE
    to (a long's target, a buy-stop) rounds up. 892.44 (INDHOTEL, tick 0.05) was accepted by paper and would have been
    rejected by NSE."""
    if price is None:
        return None
    from orders.ticks import to_tick
    try:
        return to_tick(price, "BUY" if direction == DIR_BELOW else "SELL", "ENTRY", symbol=symbol)
    except Exception as e:                 # never lose a rule to the rounding: keep the 2-dp price and say so
        log.warning(f"  {symbol}: tick rounding of {price} failed ({e}); kept as is")
        return round(float(price), 2)


def _resolve_stoploss_price(stoploss_type, stoploss_value, trigger_price):
    if not stoploss_type or stoploss_value is None:
        return None
    if stoploss_type == "PERCENT":
        return round(trigger_price * (1 + float(stoploss_value) / 100), 2)
    return round(trigger_price + float(stoploss_value), 2)


def create_rule(payload: dict) -> dict:
    conn = get_connection()
    try:
        _ensure_table(conn)
        symbol = payload["symbol"].upper().strip()

        sec = get_security_id(symbol)
        if not sec:
            raise ValueError(f"security_id not found for {symbol} — check it's a valid NSE symbol")

        trigger_price = _resolve_trigger_price(
            payload["trigger_type"], payload.get("trigger_value"),
            payload.get("trigger_percent"), payload["reference_price"],
        )
        stoploss = payload.get("stoploss") or {}
        stoploss_price = _resolve_stoploss_price(
            stoploss.get("type"), stoploss.get("value"), trigger_price
        )
        if payload.get("quantity_type") == QTY_RISK:
            # Sized at execution from this rule's own stop (orders.risk.size_position);
            # quantity_value is the % of capital to risk on it.
            if payload["side"] != "BUY":
                raise ValueError("quantity_type RISK sizes an entry — use SHARES or AMOUNT for a SELL")
            if stoploss_price is None or stoploss_price >= trigger_price:
                raise ValueError("quantity_type RISK needs a stoploss below the buy trigger to size against")
            if not payload.get("quantity_value") or float(payload["quantity_value"]) <= 0:
                raise ValueError("quantity_type RISK: quantity_value is the % of capital to risk, e.g. 1.0")
        if payload.get("quantity_type") == QTY_SESSION:
            # Sized at execution from the linked pool session's cash (orders.sessions.pool_quantity).
            if payload["side"] != "BUY":
                raise ValueError("quantity_type SESSION sizes a buy from a session's cash — use SHARES for a SELL")
            if not 0 < float(payload.get("quantity_value") or 0) <= 100:
                raise ValueError("quantity_type SESSION: quantity_value is the % of the session's cash, 1-100")

        now = datetime.now().isoformat()
        rule_id = str(uuid.uuid4())
        side = payload["side"]
        role = payload.get("role", ROLE_ENTRY) or ROLE_ENTRY
        # Direction defaults to the historical side-implied behaviour so
        # existing callers are unchanged; bracket legs pass it explicitly.
        direction = payload.get("trigger_direction") or (DIR_BELOW if side == "BUY" else DIR_ABOVE)
        trigger_price = _on_tick(symbol, trigger_price, direction)
        if stoploss_price is not None:          # an entry's stop sits on the far side: a long's below, rounded down
            stoploss_price = _on_tick(symbol, stoploss_price, DIR_BELOW if side == "BUY" else DIR_ABOVE)
        limit_price = payload.get("limit_price")
        if limit_price:
            limit_price = _on_tick(symbol, float(limit_price), DIR_BELOW if side == "BUY" else DIR_ABOVE)

        conn.execute("""
            INSERT INTO order_rules (
                id, symbol, side, trigger_type, trigger_value, trigger_percent,
                reference_price, resolved_trigger_price, quantity_type, quantity_value,
                stoploss_type, stoploss_value, resolved_stoploss_price,
                product_type, order_type, limit_price, require_confirmation,
                status, notes, created_at, updated_at,
                trigger_direction, role, parent_rule_id, oco_group_id,
                bracket_target_pct, bracket_target2_pct, bracket_stop_pct, bracket_auto_exit,
                bracket_target_split, trail_enabled, trail_type, trail_value, trail_jump,
                trail_high_water, trail_moves, trail_after_pct, trail_activate_price,
                bracket_target_after_days, not_before,
                signal_close, pick_ltp, pick_ltp_ts, max_hold_days, algo_ref
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            rule_id, symbol, side, payload["trigger_type"],
            payload.get("trigger_value"), payload.get("trigger_percent"),
            payload["reference_price"], trigger_price,
            payload["quantity_type"], payload["quantity_value"],
            stoploss.get("type"), stoploss.get("value"), stoploss_price,
            payload.get("product_type", "CNC"), payload.get("order_type", "MARKET"),
            limit_price,
            1 if payload.get("require_confirmation", True) else 0,
            ACTIVE, payload.get("notes", ""), now, now,
            direction, role, payload.get("parent_rule_id"), payload.get("oco_group_id"),
            payload.get("bracket_target_pct"), payload.get("bracket_target2_pct"),
            payload.get("bracket_stop_pct"),
            1 if payload.get("bracket_auto_exit", True) else 0,
            payload.get("bracket_target_split"),
            1 if payload.get("trail_enabled") else 0,
            payload.get("trail_type"), payload.get("trail_value"), payload.get("trail_jump"),
            payload.get("trail_high_water"), 0,
            payload.get("trail_after_pct"), payload.get("trail_activate_price"),
            payload.get("bracket_target_after_days"), payload.get("not_before"),
            payload.get("signal_close"), payload.get("pick_ltp"), payload.get("pick_ltp_ts"),
            payload.get("max_hold_days"), payload.get("algo_ref"),
        ))
        conn.commit()
        return get_rule(rule_id)
    finally:
        conn.close()


def _create_bracket_legs(entry: dict, fill_price: float, quantity: int) -> list[dict]:
    """
    After an ENTRY fills, build its protective exits: a TARGET leg (take profit)
    and a STOP leg (capital protection), sharing an oco_group_id so whichever
    fires first cancels the other.

    Percentages are measured from the ACTUAL fill price, not the trigger price —
    a market order rarely fills exactly at the trigger, and a stop measured from
    the wrong anchor is the wrong distance from real risk.

    Exit legs default to bracket_auto_exit=1 (no confirmation tap). That's a
    deliberate departure from this module's confirm-by-default stance: a stop
    that needs you to be watching is not a stop. It's bounded by the
    MAX_QUOTE_AGE_SECONDS freshness guard in execute_rule(), so it will refuse
    to act on stale quotes rather than fire blind after a sleep/outage.

    Two optional settings on the entry make the exit time-bound and let a winner
    run (the owner's rule of 30 Oct 2026 for the cash pools):
      - trail_after_pct: the trailing stop holds at its first level until price
        is this % past the fill, then trails trail_value % under the best price;
      - bracket_target_after_days: the TARGET leg is not tested until this many
        days after the fill, so before then the trailing stop is the only exit
        above the fill.
    """
    legs = []
    t1 = entry.get("bracket_target_pct")
    t2 = entry.get("bracket_target2_pct")
    sl = entry.get("bracket_stop_pct")
    if not any([t1, t2, sl]):
        return legs

    exit_side = "SELL" if entry["side"] == "BUY" else "BUY"
    group = str(uuid.uuid4())
    auto = bool(entry.get("bracket_auto_exit", 1))
    long_entry = entry["side"] == "BUY"

    def leg(pct, role, qty):
        # For a long: targets are ABOVE, stop is BELOW. Mirrored for a short.
        if role == ROLE_STOP:
            price = fill_price * (1 - pct / 100) if long_entry else fill_price * (1 + pct / 100)
            direction = DIR_BELOW if long_entry else DIR_ABOVE
        else:
            price = fill_price * (1 + pct / 100) if long_entry else fill_price * (1 - pct / 100)
            direction = DIR_ABOVE if long_entry else DIR_BELOW
        payload = {
            "symbol": entry["symbol"], "side": exit_side,
            "trigger_type": "PRICE", "trigger_value": round(price, 2),
            "reference_price": fill_price,
            "trigger_direction": direction, "role": role,
            "quantity_type": "SHARES", "quantity_value": qty,
            "product_type": entry["product_type"], "order_type": "MARKET",
            "require_confirmation": not auto,
            "parent_rule_id": entry["id"], "oco_group_id": group,
            "notes": f"{role} leg of {entry['symbol']} {entry['side']} @ {fill_price}",
        }
        if role == ROLE_STOP and entry.get("trail_enabled"):
            after = entry.get("trail_after_pct")
            payload.update({
                "trail_enabled": True,
                "trail_type": entry.get("trail_type") or "PERCENT",
                "trail_value": entry.get("trail_value") or pct,
                "trail_jump": entry.get("trail_jump") or 0,
                # Seed the high-water mark at the fill so the first ratchet is
                # measured from where the position actually opened.
                "trail_high_water": fill_price,
                "trail_activate_price": round(fill_price * (1 + after / 100) if long_entry
                                              else fill_price * (1 - after / 100), 2) if after else None,
            })
        days = entry.get("bracket_target_after_days")
        if role == ROLE_TARGET and days:
            payload["not_before"] = (datetime.now() + timedelta(days=float(days))).isoformat(timespec="seconds")
            payload["notes"] += f", not before {payload['not_before'][:16].replace('T', ' ')}"
        return payload

    # Split the position across the two targets (default half at T1, rest at
    # T2). Integer share counts, with the remainder going to the LAST target so
    # nothing is left stranded by rounding.
    total = int(quantity)
    split = entry.get("bracket_target_split")
    split = 0.5 if split is None else float(split)
    if t1 and t2:
        q1 = max(1, int(round(total * split)))
        q1 = min(q1, max(1, total - 1))       # always leave at least 1 for T2
        q2 = total - q1
    elif t1 and entry.get("bracket_partial"):
        # 15 Dec 2026: book the split share at target 1; the stop (and its trail) keeps the rest. One share: no partial.
        q1, q2 = min(int(total * split), total - 1), 0
    elif t1:
        q1, q2 = total, 0
    else:
        q1, q2 = 0, total

    if t1 and q1 > 0:
        legs.append(create_rule(leg(t1, ROLE_TARGET, q1)))
    if t2 and q2 > 0:
        legs.append(create_rule(leg(t2, ROLE_TARGET, q2)))
    if sl:
        # The stop covers the WHOLE position; settle_oco_group() shrinks it as
        # targets fill. A stop sized to only part of the position would leave
        # the rest unprotected from the moment it was created.
        legs.append(create_rule(leg(sl, ROLE_STOP, total)))
    return [l for l in legs if l]


def settle_oco_group(rule: dict, filled_qty: float) -> dict:
    """
    Reconcile a bracket after one leg fills.

    A staged exit (50% at +3%, the rest at +6%) means a filled target is a
    PARTIAL close, so blanket-cancelling the group is wrong — that was the v3
    behaviour and it left the remaining shares with no target and no stop. The
    correct reconciliation:

      TARGET filled -> the position shrank. Reduce the STOP leg's quantity by
                       what just sold and leave the other target alone. Only
                       when the stop's quantity reaches zero is the position
                       flat, and then the remaining legs are cancelled.
      STOP filled   -> the stop always covers the whole remaining position, so
                       the position is now flat: cancel every other leg.
    """
    group = rule.get("oco_group_id")
    if not group:
        return {"cancelled": [], "stop_reduced_to": None}
    role = rule.get("role") or ROLE_ENTRY
    now = datetime.now().isoformat()
    conn = get_connection()
    try:
        # Verification 5 Nov 2026 (VF5-06): a leg waiting for its confirmation tap (bracket_auto_exit off) is live too. Only
        # ACTIVE siblings were settled, so after a stop filled a target already PENDING_CONFIRMATION survived, and tapping
        # Confirm sent a second SELL of a position that was already flat (in LIVE, any other demat shares of the symbol).
        siblings = [dict(r) for r in conn.execute(
            "SELECT * FROM order_rules WHERE oco_group_id=? AND id!=? AND status IN (?, ?)",
            (group, rule["id"], ACTIVE, PENDING_CONFIRMATION)).fetchall()]

        if role == ROLE_STOP:
            ids = [s["id"] for s in siblings]
            if ids:
                conn.executemany(
                    "UPDATE order_rules SET status=?, updated_at=?, "
                    "notes=COALESCE(notes,'')||' [stop filled — position flat]' WHERE id=?",
                    [(CANCELLED, now, i) for i in ids])
                conn.commit()
                log.info(f"  {rule['symbol']}: stop filled — cancelled {len(ids)} remaining leg(s)")
            return {"cancelled": ids, "stop_reduced_to": 0}

        # A target filled: shrink the protective stop to what's still held.
        cancelled, new_qty = [], None
        for s in siblings:
            if (s.get("role") or "") != ROLE_STOP:
                continue
            new_qty = max(0.0, float(s["quantity_value"]) - float(filled_qty))
            if new_qty <= 0:
                conn.execute("UPDATE order_rules SET status=?, updated_at=?, "
                             "notes=COALESCE(notes,'')||' [all targets filled — position flat]' WHERE id=?",
                             (CANCELLED, now, s["id"]))
                cancelled.append(s["id"])
                log.info(f"  {rule['symbol']}: position flat — stop leg closed")
            else:
                conn.execute("UPDATE order_rules SET quantity_value=?, updated_at=?, "
                             "notes=COALESCE(notes,'')||? WHERE id=?",
                             (new_qty, now, f" [target filled: stop qty -> {new_qty:g}]", s["id"]))
                log.info(f"  {rule['symbol']}: target filled — stop now covers {new_qty:g} sh")
        conn.commit()
        return {"cancelled": cancelled, "stop_reduced_to": new_qty}
    finally:
        conn.close()


# ═════════════════════════════════════════════════════════════════════════
#  TRAILING STOP
# ═════════════════════════════════════════════════════════════════════════

def update_trailing_stops(price_by_symbol: dict) -> list[dict]:
    """
    Ratchet trailing STOP legs upward as price makes new highs (mirrored for a
    short). Called from check_triggers() on the same quote batch that tests
    triggers, so trailing and firing always see the same price.

    Rules:
      - the high-water mark only ever improves;
      - the stop only ever moves in your favour — never widens, which is the
        whole point of a stop;
      - trail_jump, if set, makes the stop move in discrete steps instead of
        continuously, which is how Dhan's own trailing jump behaves and avoids
        rewriting the level on every tick;
      - trail_activate_price, if set, keeps the stop at its first level until
        the best price reaches it (the high-water mark is still recorded).

    IMPORTANT LIMITATION: this trails only while the process running
    check_triggers() is alive (the dashboard). It is NOT a broker-side stop —
    if this machine sleeps, the trail freezes at its last level. See
    broker_trailing_capability() for placing the stop at Dhan instead, which is
    what actually protects an overnight position.
    """
    moved = []
    conn = get_connection()
    try:
        legs = [dict(r) for r in conn.execute(
            "SELECT * FROM order_rules WHERE status=? AND role=? AND trail_enabled=1",
            (ACTIVE, ROLE_STOP)).fetchall()]
        for leg in legs:
            price = price_by_symbol.get(leg["symbol"])
            if not price:
                continue
            long_pos = leg["side"] == "SELL"      # a SELL stop protects a long
            hw = leg.get("trail_high_water")
            new_hw = max(hw, price) if hw else price
            if not long_pos:
                new_hw = min(hw, price) if hw else price
            act = leg.get("trail_activate_price")
            if act and (new_hw < float(act) if long_pos else new_hw > float(act)):
                if new_hw != hw:                  # not trailing yet: only remember the best price
                    conn.execute("UPDATE order_rules SET trail_high_water=?, updated_at=? WHERE id=?",
                                 (round(new_hw, 2), datetime.now().isoformat(), leg["id"]))
                continue
            dist = (new_hw * float(leg["trail_value"]) / 100.0
                    if (leg.get("trail_type") or "PERCENT") == "PERCENT"
                    else float(leg["trail_value"]))
            candidate = (new_hw - dist) if long_pos else (new_hw + dist)
            candidate = _on_tick(leg["symbol"], candidate, DIR_BELOW if long_pos else DIR_ABOVE)   # KGF-04
            current = float(leg["resolved_trigger_price"])
            jump = float(leg.get("trail_jump") or 0)
            improves = (candidate > current) if long_pos else (candidate < current)
            if jump > 0 and improves and abs(candidate - current) < jump:
                improves = False      # not yet a full step — leave it be
            if improves:
                conn.execute(
                    "UPDATE order_rules SET resolved_trigger_price=?, trail_high_water=?, "
                    "trail_moves=COALESCE(trail_moves,0)+1, updated_at=? WHERE id=?",
                    (round(candidate, 2), round(new_hw, 2), datetime.now().isoformat(), leg["id"]))
                moved.append({"rule_id": leg["id"], "symbol": leg["symbol"],
                              "from": current, "to": round(candidate, 2),
                              "high_water": round(new_hw, 2)})
            elif new_hw != hw:
                conn.execute("UPDATE order_rules SET trail_high_water=?, updated_at=? WHERE id=?",
                             (round(new_hw, 2), datetime.now().isoformat(), leg["id"]))
        conn.commit()
    finally:
        conn.close()
    for m in moved:
        log.info(f"  trail: {m['symbol']} stop ₹{m['from']} -> ₹{m['to']} (high ₹{m['high_water']})")
    return moved


def broker_trailing_capability() -> dict:
    """
    Probe the INSTALLED dhanhq SDK for a broker-side stop/trailing mechanism,
    rather than assuming an API shape.

    This matters because requirements.txt pins only `dhanhq>=1.4.0`, and the
    v1 and v2 SDKs differ substantially in how (and whether) bracket orders,
    super orders and GTT are exposed. Returns what is actually importable and
    callable on THIS machine, so the caller can choose broker-side placement
    when it exists and fall back to ATIP-side trailing when it doesn't.

    Run it directly to see what your install supports:
        python -m orders.rules --probe-broker
    """
    caps = {"sdk_version": None, "methods": [], "place_order_params": [],
            "supports_bracket": False, "supports_super_order": False,
            "supports_gtt": False, "notes": []}
    try:
        import dhanhq
        caps["sdk_version"] = getattr(dhanhq, "__version__", "unknown")
        from dhanhq import dhanhq as DhanClass
        import inspect
        names = [m for m in dir(DhanClass) if not m.startswith("_")]
        caps["methods"] = sorted(names)
        try:
            sig = inspect.signature(DhanClass.place_order)
            caps["place_order_params"] = list(sig.parameters.keys())
        except (TypeError, ValueError):
            pass
        p = " ".join(caps["place_order_params"]).lower()
        caps["supports_bracket"] = ("bo_profit_value" in p) or ("bo_stop_loss" in p)
        caps["supports_super_order"] = any("super" in m.lower() for m in names)
        caps["supports_gtt"] = any(("gtt" in m.lower() or "forever" in m.lower()) for m in names)
        if caps["supports_bracket"]:
            caps["notes"].append("place_order accepts bracket-order params — but Dhan bracket/cover "
                                 "products are INTRADAY-only, so they cannot hold a multi-day CNC position.")
        if caps["supports_gtt"] or caps["supports_super_order"]:
            caps["notes"].append("A GTT/super-order style method exists — that is the mechanism that can "
                                 "hold a stop for a delivery (CNC) position while ATIP is offline. "
                                 "Verify its exact parameters against Dhan's current API docs before use.")
        if not any([caps["supports_bracket"], caps["supports_gtt"], caps["supports_super_order"]]):
            caps["notes"].append("No broker-side stop mechanism detected on this SDK version — "
                                 "ATIP-side trailing (dashboard must stay running) is the only option.")
    except ImportError as e:
        caps["notes"].append(f"dhanhq not importable: {e}")
    return caps


def _row_to_dict(row) -> dict:
    d = dict(row)
    d["require_confirmation"] = bool(d["require_confirmation"])
    return d


def get_rule(rule_id: str) -> dict | None:
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM order_rules WHERE id=?", (rule_id,)).fetchone()
        return _row_to_dict(row) if row else None
    finally:
        conn.close()


def list_rules(symbol: str = None, status: str = None) -> list[dict]:
    conn = get_connection()
    try:
        sql = "SELECT * FROM order_rules WHERE 1=1"
        params = []
        if symbol:
            sql += " AND symbol=?"; params.append(symbol.upper())
        if status:
            sql += " AND status=?"; params.append(status)
        sql += " ORDER BY created_at DESC"
        rows = conn.execute(sql, params).fetchall()
        return [_row_to_dict(r) for r in rows]
    finally:
        conn.close()


def with_estimates(rows: list[dict]) -> list[dict]:
    """Pending rules with est_qty / est_value: the shares and money a confirm would send, sized read-only the way
    execute_rule sizes them (a pool buy's quantity_value 100 is 100 % of the session's cash, not 100 shares). Every
    confirm dialog reads these -- "/" (review 3 Nov 2026, dashboard H1) and Command Center (verification 4 Nov, VF-05)."""
    for r in rows:
        try:
            px = float(r.get("trigger_hit_price") or r.get("resolved_trigger_price") or 0) or None
            qt = r.get("quantity_type")
            n = (int(r["quantity_value"]) if qt == "SHARES" else _session_sized(r, px)["quantity"] if qt == QTY_SESSION
                 else _risk_sized(r, px)["quantity"] if qt == QTY_RISK else _resolve_quantity(r, px)) if px else None
            r["est_qty"] = n or None
            r["est_value"] = round(n * px, 2) if n and px else None
        except Exception as e:
            log.debug(f"  pending sizing {r.get('id')}: {e}")
    return rows


def delete_rule(rule_id: str) -> bool:
    conn = get_connection()
    try:
        cur = conn.execute("DELETE FROM order_rules WHERE id=?", (rule_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def cancel_rule(rule_id: str) -> dict | None:
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE order_rules SET status=?, updated_at=? WHERE id=?",
            (CANCELLED, datetime.now().isoformat(), rule_id),
        )
        conn.commit()
    finally:
        conn.close()
    return get_rule(rule_id)


# ═════════════════════════════════════════════════════════════════════════
#  MONITORING (read-only — flags PENDING_CONFIRMATION, never executes)
# ═════════════════════════════════════════════════════════════════════════

def _condition_met(rule: dict, price: float) -> str | None:
    """
    Fires on the rule's own trigger_direction rather than inferring direction
    from side.

    The old version inferred it (BUY => price<=trigger, SELL => price>=trigger),
    which had two consequences, both verified against the live code:
      - on a BUY rule the stoploss sat below the buy trigger, so `price <=
        trigger` matched first for every price that could reach it — the
        stoploss branch was unreachable;
      - on a SELL rule the stop was below the trigger but the branch tested
        `price >=`, so a falling price matched nothing — a crash triggered no
        protective exit at all.
    Direction as an explicit field makes all four combinations expressible,
    including the one that matters here: SELL when price FALLS (a real stop).
    """
    trigger = rule["resolved_trigger_price"]
    direction = rule.get("trigger_direction") or (DIR_BELOW if rule["side"] == "BUY" else DIR_ABOVE)
    crossed = (price <= trigger) if direction == DIR_BELOW else (price >= trigger)
    if not crossed:
        return None
    return rule.get("role") or ROLE_ENTRY


def _quote_batch_age_seconds(quotes) -> float | None:
    """
    Age of the newest timestamp in a live-quote batch, in seconds. Returns None
    when the feed carries no usable timestamp — callers treat that as "unknown"
    and fall back to their own judgement rather than assuming it's fresh.
    """
    if quotes is None or getattr(quotes, "empty", True) or "timestamp" not in quotes.columns:
        return None
    try:
        newest = max(t for t in quotes["timestamp"] if t is not None)
    except (ValueError, TypeError):
        return None
    if isinstance(newest, str):
        try:
            newest = datetime.fromisoformat(newest)
        except ValueError:
            return None
    try:
        return (datetime.now() - newest).total_seconds()
    except TypeError:
        return None


def confirm_rule(rule_id: str, force: bool = False) -> dict:
    """
    Confirm a PENDING_CONFIRMATION rule and place the order.

    Re-validates against the CURRENT price first. The confirmation window is
    now 30 minutes (was 2), which is what makes a trigger actually reachable
    when you're away — but it also means a confirmation can arrive long after
    the trigger, so a market order could fill somewhere you never agreed to.
    If price has moved more than MAX_CONFIRM_SLIPPAGE_PCT against the rule's
    direction since it triggered, this refuses and reports both prices; pass
    force=True to override deliberately.
    """
    # Review 3 Nov 2026 (orders M4): expiry used to be applied only inside check_triggers (market hours), so a
    # confirmation from 15:20 could still be tapped at 20:00 and sent as a MARKET order. Expire first, then read.
    try:
        expire_stale_confirmations()
    except Exception as e:
        log.warning(f"  confirm: could not expire stale confirmations: {e}")
    rule = get_rule(rule_id)
    if not rule:
        return {"status": "FAILED", "error": "rule not found"}
    if rule["status"] != PENDING_CONFIRMATION:
        return {"status": "FAILED",
                "error": f"rule is not pending confirmation (status: {rule['status']})"}

    hit = rule.get("trigger_hit_price") or rule["resolved_trigger_price"]
    if not force:
        try:
            quotes = fetch_live_quotes([rule["symbol"]])
            now_price = next((r["ltp"] for _, r in quotes.iterrows() if r.get("ltp")), None)
        except Exception as e:
            now_price = None
            log.warning(f"  confirm: could not re-check price for {rule['symbol']}: {e}")
        if now_price and hit:
            # Adverse = paying more on a buy, receiving less on a sell.
            drift = ((now_price - hit) / hit * 100) if rule["side"] == "BUY" \
                else ((hit - now_price) / hit * 100)
            if drift > MAX_CONFIRM_SLIPPAGE_PCT:
                return {"status": "REFUSED_SLIPPAGE",
                        "error": (f"price moved {drift:+.2f}% against you since the trigger "
                                  f"(₹{hit} → ₹{now_price}, limit {MAX_CONFIRM_SLIPPAGE_PCT}%). "
                                  f"Re-confirm with force to place anyway."),
                        "trigger_price": hit, "current_price": now_price,
                        "drift_pct": round(drift, 2)}
    return execute_rule(rule_id, confirm=True)


def expire_stale_confirmations() -> list[str]:
    conn = get_connection()
    try:
        now = datetime.now().isoformat()
        rows = conn.execute(
            "SELECT id FROM order_rules WHERE status=? AND confirmation_expires_at IS NOT NULL AND confirmation_expires_at < ?",
            (PENDING_CONFIRMATION, now),
        ).fetchall()
        ids = [r["id"] for r in rows]
        if ids:
            conn.executemany(
                "UPDATE order_rules SET status=?, updated_at=? WHERE id=?",
                [(EXPIRED, now, i) for i in ids],
            )
            conn.commit()
        return ids
    finally:
        conn.close()


# CAP-05 (16 Nov 2026): the exit monitor going blind. On 16 Nov the Dhan quote API timed out from 09:47 to 10:16 IST
# (60 s read timeouts); every pass here got no prices and returned without a word, so the open stops were not watched
# -- ATHERENERG's trailing stop at 1,997.80 sold at 10:26:08 for 1,983.20. Nothing here changes how a rule fires: after
# EXIT_BLIND_ALERT_S without a price for any open stop / target, one alert is recorded (the dashboard's alert panel, and
# Telegram when it is reachable) and logged; the return of prices is logged with how long the gap was.
EXIT_BLIND_ALERT_S = 120
_blind = {"since": None, "alerted": False}


def _watch_blind(active: list, quotes, now: datetime | None = None) -> str | None:
    """Track passes with no price for an open exit leg; returns "alerted" / "recovered" / None (for tests)."""
    now = now or datetime.now()
    legs = [r for r in active if (r.get("role") or "ENTRY") in ("STOP", "TARGET")]
    priced = set()
    if quotes is not None and not getattr(quotes, "empty", True):
        # LRCA-19 (20 Nov 2026): the same test as check_triggers (LRCA-05) -- a NaN LTP is truthy but is no price
        priced = {row["symbol"] for _, row in quotes.iterrows() if _usable_price(row.get("ltp"))}
    unpriced = sorted({r["symbol"] for r in legs if r["symbol"] not in priced})
    if not unpriced:
        if _blind["since"] is not None:
            gap = (now - _blind["since"]).total_seconds()
            log.warning(f"  order_rules: prices are back for every open stop / target after {gap:.0f}s without them")
            _blind.update(since=None, alerted=False)
            return "recovered"
        return None
    if _blind["since"] is None:
        _blind["since"] = now
        return None
    gap = (now - _blind["since"]).total_seconds()
    if gap >= EXIT_BLIND_ALERT_S and not _blind["alerted"]:
        _blind["alerted"] = True
        what = (f"no price for {len(unpriced)} open stop/target stock(s) ({', '.join(unpriced[:8])}) since "
                f"{_blind['since']:%H:%M:%S} IST: their exits are not being watched")
        log.error(f"  order_rules: {what}")
        try:
            from alerts.telegram import _html, fmt, notify
            notify(fmt("🙈", "Exit monitor has no prices", _html(what)), category="orders", severity="error",
                   key=f"exit_blind:{_blind['since']:%Y-%m-%d %H:%M}")
        except Exception as e:
            log.warning(f"  exit-monitor alert not recorded: {e}")
        return "alerted"
    return None


def check_triggers() -> list[dict]:
    """
    Read-only pass: fetches live quotes for symbols with ACTIVE rules,
    flags any that hit target/stoploss as PENDING_CONFIRMATION (or, for
    rules explicitly marked require_confirmation=False, executes them
    immediately via the confirmed execution path below).

    Safe to call frequently (e.g. every 30-60s) — it places no orders on
    its own for confirmation-gated rules.
    """
    events = []
    expired = expire_stale_confirmations()
    for rid in expired:
        events.append({"type": "EXPIRED", "rule_id": rid})
        r = get_rule(rid)
        if r:
            notify_order_event("EXPIRED", r)

    active = list_rules(status=ACTIVE)
    if not active:
        return events

    symbols = sorted({r["symbol"] for r in active})
    try:
        quotes = fetch_live_quotes(symbols)
    except Exception as e:
        log.warning(f"  order_rules: live quote fetch failed, skipping this check: {e}")
        _watch_blind(active, None)
        return events

    if quotes.empty:
        _watch_blind(active, None)
        return events
    _watch_blind(active, quotes)

    # LRCA-05 (19 Nov 2026): pandas turns a missing LTP into NaN, which is truthy and fails every `<=` test, so a stop
    # was silently never tested. Only a finite, positive LTP is a price.
    price_by_symbol = {row["symbol"]: float(row["ltp"]) for _, row in quotes.iterrows() if _usable_price(row.get("ltp"))}
    # Freshness of this quote batch, for the auto-execution guard below.
    quote_age = _quote_batch_age_seconds(quotes)
    # Owner rule (27 Oct 2026): an entry goes out without the confirmation tap in PAPER only.
    from orders.environment import PAPER, broker_env
    paper_only_ok = broker_env() == PAPER
    try:
        from orders.risk import halted as _halted
        halted_now = bool(_halted()[0])
    except Exception:
        halted_now = False

    # Ratchet trailing stops BEFORE testing triggers, on this same quote batch,
    # so a stop that should have moved up this tick isn't tested at its old,
    # looser level. Order matters: trail first, then fire.
    for mv in update_trailing_stops(price_by_symbol):
        events.append({"type": "TRAIL_MOVED", **mv})
    # Re-read the rules so the trigger test below sees the ratcheted levels.
    # LRCA-01 (19 Nov 2026): exit legs (STOP / TARGET / any non-entry role) are tested before entries, so a new entry
    # can never stand in front of the stops that protect open positions (list_rules is newest first).
    active = sorted(list_rules(status=ACTIVE), key=lambda r: (r.get("role") or ROLE_ENTRY) == ROLE_ENTRY)

    conn = get_connection()
    lock_error = None
    try:
        now_iso = datetime.now().isoformat()
        for rule in active:
            price = price_by_symbol.get(rule["symbol"])
            if not price:
                continue
            # LRCA-01: one rule that raises (sizing, funds check, ledger, a database error) used to abort the whole
            # pass, so every rule after it -- open positions' stops included -- went untested, every 30 s.
            try:
                _check_one(conn, rule, price, now_iso, events, paper_only_ok, quote_age, halted_now)
            except Exception as e:                   # noqa: BLE001 -- logged, counted, and the next rule still runs
                log.error(f"  order_rules: {rule.get('symbol')} rule {rule.get('id')} failed this pass: {e}")
                events.append({"type": "RULE_ERROR", "rule_id": rule.get("id"), "symbol": rule.get("symbol"),
                               "error": str(e)[:300]})
                if "database is locked" in str(e) or "database table is locked" in str(e):
                    lock_error = lock_error or e
                try:
                    conn.rollback()
                except Exception:                    # noqa: BLE001
                    pass
    finally:
        conn.close()
    if lock_error is not None:
        # The monitor's RCA-13 fast retry (dashboard/server.py _is_db_lock) still sees the lock -- after every other
        # rule of this pass has been tested.
        raise lock_error
    return events


def _usable_price(v) -> bool:
    """A finite, positive number (NaN and None are not prices)."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return False
    return math.isfinite(x) and x > 0


def _check_one(conn, rule: dict, price: float, now_iso: str, events: list, paper_only_ok: bool, quote_age,
               halted_now: bool) -> None:
    """One ACTIVE rule against this pass's price (the body of check_triggers' loop, unchanged except that its
    `continue`s are `return`s)."""
    if rule.get("not_before") and rule["not_before"] > now_iso:
        return                          # a time-bound exit leg that is not due yet
    reason = _condition_met(rule, price)
    if not reason:
        return
    # Review 3 Nov 2026 (orders H1): `active` was read once, before this loop. A STOP that fired earlier in
    # this same pass cancels its TARGET (settle_oco_group), so act only on what the database says now.
    cur = get_rule(rule["id"])
    if not cur or cur.get("status") != ACTIVE:
        return
    rule = cur
    # UXR-04: an entry linked to a paused / MANUAL / over-limit session waits (stays ACTIVE).
    # Exit legs are never held -- orders/sessions.py gate().
    try:
        from orders.sessions import gate
        held = gate(conn, rule, est_value=price * _resolve_quantity(rule, price)
                    if rule["quantity_type"] != QTY_RISK else None)
    except Exception as e:
        held = f"session gate unavailable ({e})" if (rule.get("role") or ROLE_ENTRY) == ROLE_ENTRY else None
    if held:
        log.debug(f"  {rule['symbol']}: trigger held -- {held}")   # every 30 s; /command/monitor shows it
        events.append({"type": "HELD_BY_SESSION", "rule_id": rule["id"],
                       "symbol": rule["symbol"], "reason": held})
        return
    # The owner's auto send switch: an entry of a RUNNING AUTO session skips the tap and takes
    # the same stale-quote-guarded path as require_confirmation=False (orders/sessions.py).
    try:
        from orders.sessions import sends_without_asking
        auto = sends_without_asking(conn, rule)
    except Exception as e:
        log.warning(f"  {rule['symbol']}: auto send check failed, asking instead: {e}")
        auto = False

    no_tap = auto or not rule["require_confirmation"]
    if no_tap and not paper_only_ok and (rule.get("role") or ROLE_ENTRY) == ROLE_ENTRY:
        # Real money: this entry asks, whatever its own setting or its session says. Exit
        # legs keep theirs -- a stop protecting a real position must not wait for a tap.
        log.info(f"  {rule['symbol']}: not PAPER -- entry asks for confirmation instead of sending")
        no_tap = False

    if not no_tap:
        now = datetime.now()
        expires = (now + timedelta(seconds=CONFIRMATION_WINDOW_SECONDS)).isoformat()
        conn.execute(
            "UPDATE order_rules SET status=?, triggered_at=?, trigger_hit_price=?, confirmation_expires_at=?, updated_at=? WHERE id=?",
            (PENDING_CONFIRMATION, now.isoformat(), price, expires, now.isoformat(), rule["id"]),
        )
        conn.commit()
        events.append({"type": "PENDING_CONFIRMATION", "rule_id": rule["id"],
                        "symbol": rule["symbol"], "side": rule["side"],
                        "reason": reason, "price": price})
        fresh = get_rule(rule["id"])
        notify_order_event("PENDING_CONFIRMATION", fresh or rule)
    elif quote_age is not None and quote_age > MAX_QUOTE_AGE_SECONDS:
        # Auto-execution on a stale quote is the documented failure mode
        # (process asleep, then acting the instant it wakes). Refuse and
        # say so rather than firing an order at a price from ages ago.
        log.warning(f"  ⚠ {rule['symbol']}: auto-execute SKIPPED — quote is "
                    f"{quote_age:.0f}s old (limit {MAX_QUOTE_AGE_SECONDS}s)")
        events.append({"type": "SKIPPED_STALE_QUOTE", "rule_id": rule["id"],
                       "symbol": rule["symbol"], "quote_age_s": round(quote_age)})
    elif halted_now:
        # The kill switch blocks every order, exits included (orders/broker.py). Leave the rule ACTIVE and do
        # not attempt it every 30 s (each attempt wrote a BLOCKED_HALTED order_log row and, for an exit leg,
        # used to fail it for good -- see execute_rule). It fires on the first pass after the halt lifts.
        events.append({"type": "HELD_HALTED", "rule_id": rule["id"], "symbol": rule["symbol"]})
    else:
        result = execute_rule(rule["id"], price)
        events.append({"type": result["status"], "rule_id": rule["id"], **result})


# ═════════════════════════════════════════════════════════════════════════
#  EXECUTION (delegates to orders.broker — same funds check, order_log,
#  security_id lookup, and dry-run semantics as every other order path)
# ═════════════════════════════════════════════════════════════════════════

# quantity_type: SHARES (a count), AMOUNT (rupees), RISK (% of capital risked
# on the rule's stop -- RK-13; sized by orders.risk.size_for_account when the
# rule executes, so the size follows the account and the price at that moment),
# SESSION (% of the linked pool session's cash -- 100 = all of it, so the
# session's profit or loss carries into its next buy; orders.sessions).
QTY_RISK = "RISK"
QTY_SESSION = "SESSION"

def _resolve_quantity(rule: dict, price: float) -> int:
    if rule["quantity_type"] == "AMOUNT":
        return max(1, math.floor(rule["quantity_value"] / price))
    if rule["quantity_type"] == QTY_RISK:
        return _risk_sized(rule, price)["quantity"]
    if rule["quantity_type"] == QTY_SESSION:
        return _session_sized(rule, price)["quantity"]
    return int(rule["quantity_value"])


def _session_sized(rule: dict, price: float) -> dict:
    """orders.sessions.pool_quantity for a SESSION rule at execution price."""
    from orders.sessions import pool_quantity, session_of_rule
    conn = get_connection()
    try:
        sid = session_of_rule(conn, rule)
        if not sid:
            return {"quantity": 0, "reason": "quantity SESSION needs the rule linked to a session with a cash pool"}
        return {"session": sid, **pool_quantity(conn, sid, price, float(rule["quantity_value"]),
                                                stop_pct=rule.get("bracket_stop_pct"))}
    finally:
        conn.close()


def _order_tag(rule: dict) -> str | None:
    """ATIP-S1 for a rule in session S1 (or a leg of one), so its fills can be traced to the session."""
    try:
        from orders.sessions import order_tag
        conn = get_connection()
        try:
            return order_tag(conn, rule)
        finally:
            conn.close()
    except Exception as e:
        log.debug(f"  order tag for {rule.get('symbol')}: {e}")
        return None


def _risk_sized(rule: dict, price: float) -> dict:
    """orders.risk.size_for_account for a RISK rule at execution price."""
    from orders.risk import size_for_account
    conn = get_connection()
    try:
        return size_for_account(conn, price, stop_price=rule.get("resolved_stoploss_price"),
                                risk_per_trade_pct=float(rule["quantity_value"]))
    finally:
        conn.close()


def _stop_extra_bps() -> float:
    """KGF-17: the slippage a PAPER stop exit takes on top of the broker's own -- paper_stop_slippage_bps (default three
    times paper_slippage_bps: 15 bps at the default 5) less the paper_slippage_bps the broker already applies."""
    try:
        from orders.paper import settings
        cfg = settings()
        base = float(cfg.get("paper_slippage_bps") or 0)
        stop = cfg.get("paper_stop_slippage_bps")
        stop = 3 * base if stop in (None, "") else float(stop)
        return max(0.0, stop - base)
    except Exception:
        return 0.0


def _paper_reference(rule: dict, price: float | None) -> float | None:
    """The price a PAPER fill is made against, when it should not be the broker's own fresh quote (16 Nov 2026):
    a LIMIT entry fills against the quote that fired its trigger (min(LTP, limit), never above the limit -- the Kite
    rule and KGF-02's LIMIT); a STOP leg fills the extra stop slippage under the quote that fired it (KGF-17: stops
    filled 5 bps off while BHEL's real gap cost 0.6 %; _stop_extra_bps). Anything else, or outside PAPER: None."""
    if not price:
        return None
    try:
        from orders.environment import PAPER, broker_env
        if broker_env() != PAPER:
            return None
    except Exception:
        return None
    role = rule.get("role") or ROLE_ENTRY
    if role == ROLE_ENTRY and str(rule.get("order_type") or "").upper() == "LIMIT":
        return float(price)
    if role == ROLE_STOP and rule.get("side") == "SELL":
        extra = _stop_extra_bps()
        return round(float(price) * (1 - extra / 10000), 2) if extra else None
    return None


def run_time_exits(now: datetime | None = None, at: str = "15:15") -> list[dict]:
    """KGF-13 (16 Nov 2026): the arms' time exit. An entry with max_hold_days (the Kite K1/K2 20 days, K4 40) sells what
    is still held on its Nth trading day after the fill, from `at` IST, through its own STOP leg -- the leg covers the
    whole position and settle_oco_group cancels the target with it. Called by the order monitor after check_triggers."""
    now = now or datetime.now()
    if now.strftime("%H:%M") < at:
        return []
    from utils.trading_calendar import sessions_until
    conn = get_connection()
    try:
        _ensure_table(conn)
        due = []
        for e in [dict(r) for r in conn.execute(
                "SELECT * FROM order_rules WHERE status = ? AND COALESCE(role, 'ENTRY') = 'ENTRY' "
                "AND max_hold_days IS NOT NULL", (EXECUTED,)).fetchall()]:
            stop = conn.execute("SELECT * FROM order_rules WHERE parent_rule_id = ? AND role = ? AND status = ?",
                                (e["id"], ROLE_STOP, ACTIVE)).fetchone()
            if not stop:
                continue
            stop = dict(stop)
            filled = str(stop.get("created_at") or e.get("updated_at"))[:10]
            if sessions_until(filled, now.date()) >= float(e["max_hold_days"]):
                due.append((e, stop))
    finally:
        conn.close()
    out = []
    for e, stop in due:
        try:
            q = fetch_live_quotes([e["symbol"]])
            ltp = next((float(r["ltp"]) for _, r in q.iterrows() if r.get("ltp")), None)
        except Exception as ex:
            log.warning(f"  time exit {e['symbol']}: no quote ({ex}); tried again on the next pass")
            continue
        if not ltp:
            continue
        log.info(f"  time exit: {e['symbol']} held {int(e['max_hold_days'])} trading days -- selling at ~{ltp}")
        res = execute_rule(stop["id"], ltp)
        c2 = get_connection()
        try:
            c2.execute("UPDATE order_rules SET notes = COALESCE(notes,'') || ? WHERE id = ?",
                       (f" [time exit after {int(e['max_hold_days'])} trading days]", stop["id"]))
            c2.commit()
        finally:
            c2.close()
        out.append({"type": "TIME_EXIT", "rule_id": stop["id"], "symbol": e["symbol"], "status": res.get("status")})
    return out


def execute_rule(rule_id: str, price: float = None, confirm: bool = True) -> dict:
    """
    Places the order for a rule via orders.broker.place_buy_order /
    place_sell_order — reusing its funds check and order_log audit trail.
    confirm=True means a REAL order (same semantics as orders.py's own
    --confirm flag); pass confirm=False to dry-run this specific call.
    """
    rule = get_rule(rule_id)
    if not rule:
        return {"status": "FAILED", "error": "rule not found"}
    if rule.get("status") not in (ACTIVE, PENDING_CONFIRMATION):
        # Review 3 Nov 2026 (orders H1): never send for a rule that already EXECUTED or was CANCELLED (an OCO sibling
        # cancelled by the leg that just filled) -- that was a second SELL of the whole position.
        return {"status": "SKIPPED", "error": f"rule is {rule.get('status')}, not sent"}

    exec_price = price or rule.get("trigger_hit_price") or rule["resolved_trigger_price"]
    if rule["quantity_type"] == QTY_RISK:
        sizing = _risk_sized(rule, exec_price)
        quantity = sizing["quantity"]
        if quantity < 1:
            err = f"risk sizing gave no position: {sizing['reason']} (capital: {sizing.get('capital_source')})"
            log.error(f"  {rule['symbol']}: {err}")
            if confirm:
                conn = get_connection()
                try:
                    conn.execute("UPDATE order_rules SET status=?, execution_error=?, updated_at=? WHERE id=?",
                                 (FAILED, err, datetime.now().isoformat(), rule_id))
                    conn.commit()
                finally:
                    conn.close()
            return {"status": "FAILED", "error": err, "sizing": sizing}
        log.info(f"  {rule['symbol']}: risk-sized {quantity} sh — risking Rs.{sizing['risk_amount']:,.0f} "
                 f"of {sizing['capital']:,.0f} ({sizing['capital_source']}), capped by {sizing['capped_by']}")
    elif rule["quantity_type"] == QTY_SESSION:
        sizing = _session_sized(rule, exec_price)
        quantity = sizing["quantity"]
        if quantity < 1:
            err = f"session sizing gave no position: {sizing['reason']}"
            log.error(f"  {rule['symbol']}: {err}")
            if confirm:
                conn = get_connection()
                try:
                    conn.execute("UPDATE order_rules SET status=?, execution_error=?, updated_at=? WHERE id=?",
                                 (FAILED, err, datetime.now().isoformat(), rule_id))
                    conn.commit()
                finally:
                    conn.close()
            return {"status": "FAILED", "error": err, "sizing": sizing}
        log.info(f"  {rule['symbol']}: {quantity} sh from session {sizing['session']}'s "
                 f"Rs.{sizing['budget']:,.0f} (cash Rs.{sizing['cash']:,.0f})")
    else:
        quantity = _resolve_quantity(rule, exec_price)

    retry = False
    placer = place_buy_order if rule["side"] == "BUY" else place_sell_order
    tag = _order_tag(rule)
    ref = _paper_reference(rule, price)
    result = placer(
        rule["symbol"], quantity,
        order_type=rule["order_type"], product_type=rule["product_type"],
        price=rule.get("limit_price") or 0, confirm=confirm, **({"tag": tag} if tag else {}),
        **({"reference_price": ref} if ref else {}),
    )
    if result.get("status") == "PLACED":
        # The bracket legs below are measured from the ACTUAL fill (see _create_bracket_legs).
        # Use the broker's average traded price when it reports one -- the paper broker does;
        # Dhan's place_order response does not, and then the trigger price stays the anchor.
        data = (result.get("response") or {}).get("data") or {}
        filled_at = data.get("averageTradedPrice")
        if filled_at:
            exec_price = float(filled_at)
        # Profit audit 5 Nov 2026 (PA-02): a partial fill books, and protects, only what filled. The paper broker
        # reports filledQty; the rule recorded the quantity asked for, so the session P&L counted shares never
        # bought and the exit legs were sized to sell them (refused: "cannot sell", leaving the fill without a stop).
        filled_q = data.get("filledQty")
        if filled_q is not None and 0 < int(filled_q) < quantity:
            quantity = int(filled_q)

    conn = get_connection()
    try:
        now = datetime.now().isoformat()
        if result.get("status") == "PLACED":
            conn.execute(
                "UPDATE order_rules SET status=?, dhan_order_id=?, execution_price=?, execution_quantity=?, updated_at=? WHERE id=?",
                (EXECUTED, result.get("order_id"), exec_price, quantity, now, rule_id),
            )
        elif result.get("status") == "DRY_RUN_OK":
            # Dry run — leave rule state as-is for the caller to decide next steps.
            pass
        else:
            err = str(result.get("error") or result.get("message") or result.get("reason") or result)
            # Review 3 Nov 2026 (orders H2): an exit leg that FAILED was never tried again (check_triggers reads ACTIVE
            # rules only), so one refused attempt -- a halt, a missing quote, a risk check -- left the position with no
            # stop. A STOP / TARGET stays ACTIVE and retries on the next pass, unless the shares are simply gone.
            gone = any(w in err.lower() for w in ("holds 0", "no longer holds", "cannot sell", "no position"))
            if (rule.get("role") or ROLE_ENTRY) != ROLE_ENTRY and not gone:
                retry = True
                conn.execute("UPDATE order_rules SET execution_error=?, updated_at=? WHERE id=?",
                             (f"retrying: {err}", now, rule_id))
            else:
                conn.execute(
                    "UPDATE order_rules SET status=?, execution_error=?, updated_at=? WHERE id=?",
                    (FAILED, err, now, rule_id),
                )
        conn.commit()
    finally:
        conn.close()

    if result.get("status") == "PLACED":
        fresh = get_rule(rule_id) or rule
        # An exit leg that filled reconciles the bracket — a target is a PARTIAL
        # close (shrink the stop), a stop is a full close (cancel the rest). An
        # entry that filled spawns the exits that protect it.
        if (fresh.get("role") or ROLE_ENTRY) != ROLE_ENTRY:
            result["oco"] = settle_oco_group(fresh, quantity)
        legs = []
        if (fresh.get("role") or ROLE_ENTRY) == ROLE_ENTRY:
            try:
                legs = _create_bracket_legs(fresh, exec_price, quantity)
            except Exception as e:
                # A missing bracket is a real risk to flag loudly — the position
                # is open and unprotected — but the entry itself did fill, so
                # don't report the whole execution as failed.
                log.error(f"  ⚠ bracket legs NOT created for {fresh['symbol']}: {e}")
                notify_order_event("BRACKET_FAILED", fresh, extra=str(e))
            result["bracket_legs"] = [
                {"id": l["id"], "role": l["role"], "trigger": l["resolved_trigger_price"],
                 "qty": l["quantity_value"]} for l in legs
            ]
        notify_order_event("EXECUTED", fresh, extra=f"{quantity} @ ~{exec_price}",
                           legs=result.get("bracket_legs"))
    elif result.get("status") not in ("DRY_RUN_OK",):
        why = str(result.get("error") or result.get("message") or result.get("reason") or "")
        if retry:
            result["retrying"] = True
            if not str(rule.get("execution_error") or "").startswith("retrying:"):     # say it once, not every 30 s
                notify_order_event("FAILED", rule, extra=f"{why} -- the exit stays active and is tried again")
        else:
            notify_order_event("FAILED", rule, extra=why)

    return result


# ═════════════════════════════════════════════════════════════════════════
#  NOTIFICATIONS
#  Before this, a trigger surfaced ONLY in the dashboard's pending box, polled
#  every 5s by an open browser tab. If you weren't looking at that tab the rule
#  expired unnoticed. Telegram makes a trigger reach you when you're away,
#  which is the entire point of having rules.
# ═════════════════════════════════════════════════════════════════════════

def notify_order_event(event: str, rule: dict, extra: str = "", legs=None) -> bool:
    try:
        from alerts.telegram import send_telegram, fmt
    except Exception as e:
        log.debug(f"  telegram unavailable: {e}")
        return False

    sym = rule.get("symbol", "?")
    side = rule.get("side", "?")
    role = rule.get("role") or ROLE_ENTRY
    hit = rule.get("trigger_hit_price") or rule.get("resolved_trigger_price")
    body = (f"<b>{sym}</b> — {side} ({role})\n"
            f"<b>Trigger:</b> ₹{rule.get('resolved_trigger_price')}\n"
            f"<b>Price now:</b> ₹{hit}\n"
            f"<b>Qty:</b> {rule.get('quantity_value')} "
            f"{'shares' if rule.get('quantity_type') == 'SHARES' else '₹ worth'}")
    if extra:
        body += f"\n<b>Detail:</b> {extra}"
    if legs:
        body += "\n<b>Protective legs:</b> " + ", ".join(
            f"{l['role']} @ ₹{l['trigger']}" for l in legs)

    spec = {
        "PENDING_CONFIRMATION": ("⏳", "Order awaiting your confirmation",
                                 f"Confirm in the dashboard within "
                                 f"{CONFIRMATION_WINDOW_SECONDS // 60} minutes, or it expires."),
        "EXECUTED": ("✅", "Order placed", "Placed via Dhan — verify in your broker account."),
        "FAILED": ("❌", "Order FAILED", "No order was placed. Check credentials/funds."),
        "BRACKET_FAILED": ("🚨", "POSITION UNPROTECTED",
                           "Entry filled but the stop/target legs could NOT be created. "
                           "Set an exit manually now."),
        "EXPIRED": ("⌛", "Trigger expired unconfirmed", "No order was placed."),
    }.get(event, ("ℹ️", f"Order {event}", ""))

    return send_telegram(fmt(spec[0], spec[1], body, spec[2]))


def reject_rule(rule_id: str) -> dict | None:
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE order_rules SET status=?, updated_at=? WHERE id=?",
            (CANCELLED, datetime.now().isoformat(), rule_id),
        )
        conn.commit()
    finally:
        conn.close()
    return get_rule(rule_id)


if __name__ == "__main__":
    import argparse, json as _json
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    ap = argparse.ArgumentParser(description="ATIP order-rule engine utilities")
    ap.add_argument("--probe-broker", action="store_true",
                    help="report what stop/trailing mechanisms the installed dhanhq SDK exposes")
    ap.add_argument("--list", action="store_true", help="list order rules")
    ap.add_argument("--status", help="filter --list by status")
    args = ap.parse_args()
    if args.probe_broker:
        caps = broker_trailing_capability()
        print(f"\ndhanhq version      : {caps['sdk_version']}")
        print(f"place_order params  : {', '.join(caps['place_order_params']) or '(could not introspect)'}")
        print(f"bracket params      : {caps['supports_bracket']}")
        print(f"super-order method  : {caps['supports_super_order']}")
        print(f"GTT / forever order : {caps['supports_gtt']}")
        gtt = [m for m in caps["methods"] if any(k in m.lower() for k in ("gtt", "forever", "super", "bracket", "bo_"))]
        if gtt:
            print(f"relevant methods    : {', '.join(gtt)}")
        print("\nNotes:")
        for n in caps["notes"]:
            print(f"  - {n}")
        print()
    elif args.list:
        for r in list_rules(status=args.status):
            print(f"  {r['symbol']:12} {r['side']:4} {(r.get('role') or 'ENTRY'):6} "
                  f"{(r.get('trigger_direction') or ''):5} @ {r['resolved_trigger_price']:<10} "
                  f"qty={r['quantity_value']:<6g} {r['status']:12} "
                  f"{'TRAIL' if r.get('trail_enabled') else ''}")
    else:
        ap.print_help()
