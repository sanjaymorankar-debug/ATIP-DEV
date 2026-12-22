"""
ATIP — Manual Order Execution (Buy / Sell via Dhan)
=====================================================

⚠️  THIS MODULE CAN PLACE REAL ORDERS WITH REAL MONEY, if used with a live
    Dhan account and confirm=True. Read this whole docstring before using it.

WHY THIS IS SEPARATE FROM THE SCHEDULER (intentional design decision):
    This module is NOT imported or called anywhere in pipeline/scheduler.py,
    and it should stay that way unless you deliberately decide otherwise. Your
    own atip.log shows this process going silent for 2+ hours (machine
    sleep/network drop) and hitting an unhandled traceback after a catch-up
    burst. An unattended process with that failure profile auto-firing trades
    is a real way to lose money — e.g. a stale/duplicate signal firing twice,
    or a crash mid-order leaving state inconsistent. Wiring buy/sell into the
    scheduler would need a lot more hardening first (idempotency keys so a
    retry can't double-order, a kill switch, position reconciliation on
    startup, alerting on every fill). None of that exists yet — so for now
    this is a manual, explicitly-confirmed tool only: you call it yourself,
    for one order at a time.

SAFETY MODEL:
    1. Every BUY checks available funds via get_fund_limits() FIRST and
       refuses to place an order that would exceed your available balance.
    2. DRY RUN BY DEFAULT. Every function/CLI call only prints/logs what it
       WOULD do and returns without touching the order API, unless you pass
       confirm=True (Python) or --confirm (CLI). There is no way to place a
       real order by accident with default arguments.
    3. Every attempted order — dry-run or real, successful or blocked — is
       logged to the order_log table for audit.

VERIFY BEFORE FIRST LIVE USE:
    dhan.place_order()'s exact keyword arguments and dhan.get_fund_limits()'s
    exact response field names vary across dhanhq SDK versions and are NOT
    something that could be tested from here. Before ever passing --confirm:
      1. Run `python -m orders.broker --funds` and check the printed
         dict's keys actually contain a balance field — the code below tries
         a few known field-name variants, but confirm one of them matched.
      2. Run a dry-run buy/sell (no --confirm) and read the printed
         "estimated value" and funds-check line — make sure they look right
         for a symbol/quantity you know the numbers for.
      3. Only then try --confirm, ideally with quantity=1 on a cheap, liquid
         stock first.

Run standalone:
    python -m orders.broker --funds
    python -m orders.broker --buy RELIANCE --qty 1                # dry run
    python -m orders.broker --buy RELIANCE --qty 1 --confirm      # REAL
    python -m orders.broker --sell RELIANCE --qty 1 --confirm     # REAL
    python -m orders.broker --buy RELIANCE --qty 5 --order-type LIMIT --price 2500 --confirm
"""
import logging, argparse
import contextvars
from datetime import datetime
from db.schema import get_connection, log_job
from data.dhan import get_dhan_client, get_security_id, fetch_live_quotes
from orders.environment import broker_env, get_execution_client, describe, PAPER, LIVE
from orders.risk import halted, pretrade_check, risk_alert

log = logging.getLogger(__name__)

# Session engine (owner, 18 Nov 2026): every order_log row carries the session that sent it -- the session of the
# order's ATIP-S<n> tag, MANUAL for an order placed outside any session. _place_order sets it for the rows it writes.
_ORDER_SESSION = contextvars.ContextVar("atip_order_session", default=None)
MANUAL_SESSION = "MANUAL"
UNTAGGED = "UNTAGGED"           # a row written before 18 Nov 2026 that no paper order's tag identifies


def _ensure_order_log_table(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS order_log (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp        TEXT,
            symbol           TEXT,
            transaction_type TEXT,
            quantity         INTEGER,
            order_type       TEXT,
            product_type     TEXT,
            price            REAL,
            estimated_value  REAL,
            available_funds  REAL,
            mode             TEXT,
            status           TEXT,
            dhan_order_id    TEXT,
            error            TEXT
        )
    """)
    try:
        have = {r[1] for r in conn.execute("PRAGMA table_info(order_log)").fetchall()}
        if "session_id" not in have:
            conn.execute("ALTER TABLE order_log ADD COLUMN session_id TEXT")
            # the rows before it: the session from the paper order's tag (ATIP-S3 -> S3), MANUAL for an untagged
            # paper order, UNTAGGED where no paper order matches (a refused or failed send has none)
            try:
                conn.execute("UPDATE order_log SET session_id = (SELECT CASE WHEN p.tag LIKE 'ATIP-%' "
                             "THEN SUBSTR(p.tag, 6) ELSE 'MANUAL' END FROM paper_order p "
                             "WHERE p.order_id = order_log.dhan_order_id) WHERE session_id IS NULL "
                             "AND dhan_order_id IS NOT NULL")
            except Exception as e:              # no paper_order table: nothing to match
                log.debug(f"  order_log session backfill from paper orders skipped: {e}")
            conn.execute("UPDATE order_log SET session_id = ? WHERE session_id IS NULL", (UNTAGGED,))
            conn.commit()
    except Exception as e:
        log.warning(f"  order_log.session_id migration skipped: {e}")


def _log_order(conn, symbol, ttype, qty, order_type, product_type, price,
               est_value, avail, mode, status, order_id=None, error=None, session_id=None):
    session_id = session_id or _ORDER_SESSION.get() or MANUAL_SESSION
    conn.execute("""
        INSERT INTO order_log
            (timestamp,symbol,transaction_type,quantity,order_type,product_type,
             price,estimated_value,available_funds,mode,status,dhan_order_id,error,session_id)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), symbol, ttype, qty,
          order_type, product_type, price, est_value, avail, mode, status,
          order_id, error, session_id))
    conn.commit()


# ═════════════════════════════════════════════════════════════════════════
#  FUNDS
# ═════════════════════════════════════════════════════════════════════════

def get_fund_limits(account: bool = False) -> dict:
    """Raw fund-limit payload from Dhan. Returns {} on any failure. account=True asks the real
    Dhan account whatever broker_env says (the LIVE book's cash, portfolio/pnl.py)."""
    try:
        # Ask the broker that would actually receive the order. Checking live
        # funds before a PAPER order would block on the real account's balance,
        # which is both wrong and, at Rs.0.18 available, permanently blocking.
        # Profit audit 5 Nov 2026 (PA-01): the LIVE book's cash is the opposite case -- it read
        # this too, so under PAPER the real account's equity carried the paper balance.
        dhan, _ = get_dhan_client() if account else get_execution_client()
    except RuntimeError as e:
        log.error(str(e)); return {}
    try:
        resp = dhan.get_fund_limits()
        if not resp or resp.get("status") == "failure":
            log.error(f"  Fund limits failed: {resp}"); return {}
        return resp.get("data", {}) or {}
    except Exception as e:
        log.error(f"  Fund limits failed: {e}"); return {}


def available_balance(account: bool = False) -> float:
    """
    Best-effort extraction of a usable balance figure. Dhan's fund-limit
    response field names have varied across SDK versions/docs
    (availabelBalance — yes, with that typo, in some versions —
    availableBalance, withdrawableBalance, sodLimit). Tries each in order
    and returns the first that parses as a number; 0.0 if none do.
    account=True: the real Dhan account's, not the execution broker's (get_fund_limits).
    """
    data = get_fund_limits(account)
    for key in ("availabelBalance", "availableBalance", "withdrawableBalance", "sodLimit"):
        if key in data and data[key] is not None:
            try:
                return float(data[key])
            except (TypeError, ValueError):
                continue
    if data:
        log.warning(f"  Could not find a known balance field in fund limits response: {list(data.keys())}")
    return 0.0


def check_funds(estimated_amount: float) -> dict:
    bal = available_balance()
    ok = bal >= estimated_amount
    msg = (f"OK — Rs.{bal:,.2f} available, Rs.{estimated_amount:,.2f} required" if ok else
           f"INSUFFICIENT — Rs.{bal:,.2f} available, Rs.{estimated_amount:,.2f} required "
           f"(short by Rs.{estimated_amount - bal:,.2f})")
    log.info(f"  Funds check: {msg}")
    return {"ok": ok, "available": bal, "required": estimated_amount, "message": msg}


# ═════════════════════════════════════════════════════════════════════════
#  ORDER PLACEMENT
# ═════════════════════════════════════════════════════════════════════════

def _estimate_order_value(symbol, quantity, order_type, price):
    """LTP-based estimate for MARKET orders; declared price for LIMIT orders."""
    if order_type == "LIMIT" and price:
        return float(price) * quantity
    try:
        dhan, _ = get_dhan_client()
        q = fetch_live_quotes([symbol], dhan)
        if not q.empty and q.iloc[0].get("ltp"):
            return float(q.iloc[0]["ltp"]) * quantity
    except Exception as e:
        log.warning(f"  Could not fetch LTP for value estimate: {e}")
    if not price:
        # Review 3 Nov 2026 (orders M7): with no live quote a MARKET order used to be valued at Rs 0, so the funds check,
        # max_order_value and the exposure limits all passed it. Fall back to the price the risk band uses (a fresh
        # stored quote, else the last close); _place_order refuses a confirmed BUY that still has no value.
        try:
            from orders.risk import reference_price
            c = get_connection()
            try:
                price = reference_price(c, symbol)[0]
            finally:
                c.close()
        except Exception as e:
            log.warning(f"  Could not read a reference price for {symbol}: {e}")
    return float(price or 0) * quantity


def check_session_funds(conn, sid: str, estimated_amount: float, account: dict | None = None) -> dict:
    """Session engine (owner, 18 Nov 2026): a cash-pool session's BUY is checked against that session's own free cash
    (orders/sessions.py ledger, tax reserve left out), never another session's or the account's spare money. The
    account must still have the money (`account`, check_funds) -- the stricter of the two decides."""
    from orders import sessions as S
    L = S.ledger(conn, sid) or {}
    free = float(L.get("investable_cash", L.get("cash", 0.0)) or 0.0)
    ok = estimated_amount <= free + 0.01
    msg = (f"OK — session {sid} has Rs.{free:,.2f}, Rs.{estimated_amount:,.2f} required" if ok else
           f"INSUFFICIENT — session {sid} has Rs.{free:,.2f}, Rs.{estimated_amount:,.2f} required "
           f"(short by Rs.{estimated_amount - free:,.2f}; sessions never borrow from each other)")
    if ok and account is not None and not account["ok"]:
        ok, msg = False, account["message"]
    log.info(f"  Session funds check: {msg}")
    return {"ok": ok, "available": free, "required": estimated_amount, "message": msg, "session": sid,
            "account": account}


def _place_order(symbol, transaction_type, quantity, order_type="MARKET",
                 product_type="CNC", price=0, confirm=False, tag=None,
                 reference_price=None):
    """Session engine (18 Nov 2026): the order's session (its ATIP-S<n> tag; MANUAL without one) goes on every
    order_log row the placement writes. The placement itself is _place_order_inner."""
    t = str(tag or "")
    token = _ORDER_SESSION.set(t[len("ATIP-"):] if t.startswith("ATIP-") and len(t) > 5 else MANUAL_SESSION)
    try:
        return _place_order_inner(symbol, transaction_type, quantity, order_type, product_type, price, confirm, tag,
                                  reference_price)
    finally:
        _ORDER_SESSION.reset(token)


def _place_order_inner(symbol, transaction_type, quantity, order_type="MARKET",
                       product_type="CNC", price=0, confirm=False, tag=None,
                       reference_price=None):
    """
    transaction_type : "BUY" or "SELL"
    order_type        : "MARKET" or "LIMIT"
    product_type      : "CNC" (delivery) or "INTRADAY"
    price              : required for LIMIT, ignored for MARKET
    confirm            : False (default) = dry run only. True = places a
                          real order — real money, real trade.
    """
    conn = get_connection(); _ensure_order_log_table(conn)
    env = broker_env()
    # Two independent gates. `confirm` is the caller saying "do it"; `env` is
    # where "it" goes. Only LIVE + confirm spends real money; LIVE without
    # confirm is still a dry run, and confirm in PAPER is still simulated.
    mode = ("REAL" if env == LIVE else env) if confirm else "DRY_RUN"

    # The kill switch, ahead of every other step: halted means nothing is sent,
    # in any environment. A dry run still prices and previews below, and says so.
    is_halted, halt_reason = halted()
    if is_halted and confirm:
        log.error(f"  ⛔ Order refused — trading is halted ({halt_reason})")
        _log_order(conn, symbol, transaction_type, quantity, order_type, product_type,
                   price, None, None, mode, "BLOCKED_HALTED", error=halt_reason)
        conn.close()
        risk_alert("Order Refused — Trading Halted",
                   f"{transaction_type} {quantity} x {symbol} ({mode}) not sent: {halt_reason}",
                   key=f"blocked_halted:{symbol}:{transaction_type}")
        return {"status": "BLOCKED_HALTED", "reason": halt_reason}

    # W9 master switch: a REAL order (broker_env LIVE + confirm) also needs
    # LIVE_TRADING_ENABLED (execution.live_trading_enabled true in the production
    # environment). Without it the order is refused -- never downgraded silently.
    if mode == "REAL":
        from ops.trading_safety import live_trading_enabled
        allowed, why = live_trading_enabled()
        if not allowed:
            log.error(f"  ⛔ Real order refused — LIVE_TRADING_ENABLED is false ({why})")
            _log_order(conn, symbol, transaction_type, quantity, order_type, product_type,
                       price, None, None, mode, "BLOCKED_LIVE_DISABLED", error=why)
            conn.close()
            risk_alert("Real Order Refused — Live Trading Disabled",
                       f"{transaction_type} {quantity} x {symbol}: broker_env is LIVE but {why}",
                       key=f"blocked_live_disabled:{symbol}:{transaction_type}")
            return {"status": "BLOCKED_LIVE_DISABLED", "reason": why}

    sec = get_security_id(symbol)
    if not sec:
        msg = f"security_id not found for {symbol} — cannot place order (check security_id_list.csv is current)"
        log.error(f"  X {msg}")
        _log_order(conn, symbol, transaction_type, quantity, order_type, product_type,
                   price, None, None, mode, "FAILED", error=msg)
        conn.close()
        return {"status": "FAILED", "error": msg}

    est_value = _estimate_order_value(symbol, quantity, order_type, price)
    if transaction_type == "BUY" and confirm and not est_value and env == LIVE:
        # Real money only: PAPER prices the fill from its own quote feed and refuses without one (orders/paper.py)
        msg = f"no price for {symbol}: a BUY cannot be valued, so the funds and risk limits cannot be checked"
        log.error(f"  X Order refused — {msg}")
        _log_order(conn, symbol, transaction_type, quantity, order_type, product_type,
                   price, None, None, mode, "FAILED", error=msg)
        conn.close()
        return {"status": "FAILED", "error": msg}
    from orders.sessions import pool_of_tag
    pool = pool_of_tag(conn, tag)
    # 22 Dec 2026 (cash parking Phase 2, orders/cash_parking.py): idle cash parked in a liquid ETF is cash to every
    # session; when the cash in hand is short of this buy, just enough of it is sold first. Nothing happens when nothing
    # is parked or the cash suffices; a failure leaves the funds check below to refuse the buy, as before. The buy's
    # value: the estimate, else the price the trigger fired at (a rule's entry with no quote to estimate from), else
    # its limit.
    park_need = float(est_value or 0) or (float(reference_price) * float(quantity) if reference_price else 0.0) or \
        (float(price) * float(quantity) if price else 0.0)
    if transaction_type == "BUY" and confirm and env == PAPER and park_need > 0:
        try:
            conn.commit()                    # no open transaction on this connection while the sale writes
            from orders.cash_parking import ensure_cash
            raised = ensure_cash(symbol, park_need)
            if raised:
                log.info(f"  cash parking: sold {sum(o.get('filled') or 0 for o in raised['orders'])} "
                         f"{raised['symbol']} for this buy; cash in hand Rs.{raised['cash_after']:,.2f}")
        except Exception as e:
            log.warning(f"  cash parking: could not raise cash for this buy ({e})")
    if transaction_type == "BUY":
        funds = check_funds(est_value)
        if pool and est_value:              # session engine (18 Nov 2026): the session's own balance decides
            # A SESSION buy is sized at the quote that fired it, and an auto-pick sends it as a LIMIT up to 0.5 % above
            # (KGF-02); the paper broker fills a marketable LIMIT at that quote (min of the two), so in PAPER the session
            # is checked at that price. LIVE stays at the limit: a real broker blocks the money at the limit price.
            need = float(est_value)
            if env != LIVE and order_type == "LIMIT" and price and reference_price:
                need = min(float(price), float(reference_price)) * float(quantity)
            funds = check_session_funds(conn, pool, need, funds)
    else:
        funds = {"ok": True, "available": available_balance(), "message": "SELL — funds check not required"}

    risk = pretrade_check(conn, symbol, transaction_type, quantity, est_value, env, order_type=order_type,
                          price=price if order_type == "LIMIT" else None,   # W39 (RK-21): the price band
                          pool_session=pool)                                # a pool's cash sizes its orders
    if not risk["ok"] and confirm:
        log.error(f"  ⛔ Order refused — {risk['message']}")
        _log_order(conn, symbol, transaction_type, quantity, order_type, product_type,
                   price, est_value, funds["available"], mode, "BLOCKED_RISK_LIMIT",
                   error=risk["message"])
        conn.close()
        risk_alert("Order Refused — Risk Limit",
                   f"{transaction_type} {quantity} x {symbol} ({mode}) not sent: {risk['message']}",
                   key=f"blocked_limit:{symbol}:{transaction_type}:{risk['blocked_by']}")
        return {"status": "BLOCKED_RISK_LIMIT", **risk}

    log.info(f"  [{describe()}]")
    log.info(f"  {('ORDER: ' + env) if confirm else 'DRY RUN'}: {transaction_type} {quantity} x {symbol} "
             f"({order_type}{f' @ Rs.{price}' if order_type == 'LIMIT' else ' @ market'}, {product_type}) "
             f"— est. value Rs.{est_value:,.2f}")

    if transaction_type == "BUY" and not funds["ok"]:
        log.error(f"  X Order blocked — {funds['message']}")
        _log_order(conn, symbol, transaction_type, quantity, order_type, product_type,
                   price, est_value, funds["available"], mode,
                   "BLOCKED_INSUFFICIENT_FUNDS", error=funds["message"])
        conn.close()
        return {"status": "BLOCKED_INSUFFICIENT_FUNDS", **funds}

    if not confirm:
        log.info(f"  Dry run only — pass confirm=True (Python) or --confirm (CLI) to send "
                 f"this to {env}." + ("" if env == LIVE else
                 "  Note: broker_env is not LIVE, so even confirmed orders are simulated."))
        if is_halted:
            log.warning(f"  ⛔ Trading is halted ({halt_reason}) — a confirmed order "
                        f"would be refused")
        if not risk["ok"]:
            log.warning(f"  ⛔ {risk['message']} — a confirmed order would be refused")
        _log_order(conn, symbol, transaction_type, quantity, order_type, product_type,
                   price, est_value, funds["available"], mode, "DRY_RUN_OK")
        conn.close()
        return {"status": "DRY_RUN_OK", "estimated_value": est_value, "funds": funds,
                "halted": is_halted, "halt_reason": halt_reason, "risk": risk}

    try:
        quotes = None
        try:
            quotes, _ = get_dhan_client()      # market data stays real in every env
        except Exception:
            pass
        dhan, _ = get_execution_client(quote_source=quotes)
        kwargs = dict(
            security_id=sec["security_id"],
            exchange_segment=sec["exchange"],
            transaction_type=transaction_type,
            quantity=int(quantity),
            order_type=order_type,
            product_type=product_type,
            price=float(price) if order_type == "LIMIT" else 0,
        )
        # The paper broker wants the ticker so it can price the fill from a live
        # quote. dhanhq's place_order takes no `symbol` and no **kwargs, so
        # passing it unconditionally raises TypeError on LIVE — the one
        # environment where an unexpected failure matters most. Send it only
        # where it is accepted.
        if getattr(dhan, "accepts_symbol", False):
            kwargs["symbol"] = symbol
        # dhanhq's place_order takes `tag`, and so does the paper broker, so an
        # order can always be traced back to the position and event that caused
        # it. That trace is what makes a crash between "order placed" and "state
        # recorded" recoverable instead of a mystery.
        if tag:
            kwargs["tag"] = tag
        # Only the simulator can be told what price to fill at; a real broker
        # fills at the market and must never be handed this.
        if reference_price and getattr(dhan, "accepts_symbol", False):
            kwargs["reference_price"] = reference_price
        resp = dhan.place_order(**kwargs)
        if not resp or resp.get("status") == "failure":
            log.error(f"  X Order failed: {resp}")
            _log_order(conn, symbol, transaction_type, quantity, order_type, product_type,
                       price, est_value, funds["available"], mode, "FAILED", error=str(resp))
            conn.close()
            log_job(f"order_{transaction_type.lower()}", "FAILED", 0, error=str(resp))
            return {"status": "FAILED", "response": resp}

        data = resp.get("data") or {}
        order_id = data.get("orderId") or data.get("order_id")
        log.info(f"  Order placed — id {order_id}")
        _log_order(conn, symbol, transaction_type, quantity, order_type, product_type,
                   price, est_value, funds["available"], mode, "PLACED", order_id=order_id)
        conn.close()
        log_job(f"order_{transaction_type.lower()}", "SUCCESS", 1)
        return {"status": "PLACED", "order_id": order_id, "response": resp}

    except Exception as e:
        log.error(f"  X Order exception: {e}")
        _log_order(conn, symbol, transaction_type, quantity, order_type, product_type,
                   price, est_value, funds["available"], mode, "FAILED", error=str(e))
        conn.close()
        log_job(f"order_{transaction_type.lower()}", "FAILED", 0, error=e)
        return {"status": "FAILED", "error": str(e)}


def place_buy_order(symbol, quantity, order_type="MARKET", product_type="CNC", price=0, confirm=False, tag=None,
                    reference_price=None):
    # KGF-02 (16 Nov 2026): reference_price, as place_sell_order has it -- the quote a LIMIT entry fired on, so the paper
    # broker fills against the price the trigger saw (only a broker that accepts_symbol, i.e. paper, takes it)
    return _place_order(symbol, "BUY", quantity, order_type, product_type, price, confirm, tag, reference_price)


def place_sell_order(symbol, quantity, order_type="MARKET", product_type="CNC", price=0, confirm=False, tag=None, reference_price=None):
    return _place_order(symbol, "SELL", quantity, order_type, product_type, price, confirm, tag, reference_price)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    ap = argparse.ArgumentParser(description="ATIP manual order execution — DRY RUN unless --confirm is passed")
    ap.add_argument("--funds", action="store_true", help="show available funds and exit")
    ap.add_argument("--buy", metavar="SYMBOL")
    ap.add_argument("--sell", metavar="SYMBOL")
    ap.add_argument("--qty", type=int, default=1)
    ap.add_argument("--order-type", choices=["MARKET", "LIMIT"], default="MARKET")
    ap.add_argument("--product", choices=["CNC", "INTRADAY"], default="CNC")
    ap.add_argument("--price", type=float, default=0, help="required for --order-type LIMIT")
    ap.add_argument("--confirm", action="store_true", help="place the order for real — omit for a dry run")
    args = ap.parse_args()

    if args.funds:
        data = get_fund_limits()
        print(data if data else "Could not fetch fund limits — check Dhan credentials in atip_data/config.json.")
    elif args.buy:
        print(place_buy_order(args.buy, args.qty, args.order_type, args.product, args.price, confirm=args.confirm))
    elif args.sell:
        print(place_sell_order(args.sell, args.qty, args.order_type, args.product, args.price, confirm=args.confirm))
    else:
        ap.print_help()
