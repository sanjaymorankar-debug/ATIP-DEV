"""
One-off repair (SWG-H12; applied live 01:44 IST 19 Dec 2026, plan f13f983620a2): stored price rows that sit on another adjustment basis than the rows around them.

prices_daily holds one basis per stock: prices adjusted for every split / bonus up to today, share volume adjusted with
them (data/corporate_actions.py). The swing study of 15 Dec found stocks where some rows are not. Each row is judged
against NSE's own Bhavcopy (raw, as traded), never by the size of the move: CHOLAFIN, MFSL (March 2020), GLENMARK
(June 2020) and IDEA (September 2020) were flagged by the study's 25 % rule and may simply have moved that much.

EVENTS   rows before an ex-date that were left raw.
    CUPID     bonus 4:1, 9 Mar 2026     archive rows from 14 Nov 2025 stored raw (5 x); the event was closed as
                                        "no_data" before those rows were filled in
    JSWDULUX  split 10 -> 1, 22 Oct 2026   whole history raw (10 x); the stock left the tracked list, so the event
                                        stayed "pending"
    OLAELEC   rights, 13 Oct 2026       3 Mar to 5 Sep 2025 (Dhan) lacks the 0.982063 the rest carries
  A row before the ex-date is scaled only when stored / NSE shows it raw (JSWDULUX before its rename: under the old
  name). For a split / bonus, a day NSE does not have here, or one before an older
  split, takes the basis of the settled day beside it, and --apply
  refuses while any row of the stock is unsettled. A rights row NSE cannot confirm is reported and left alone. Volume of a share event is
  scaled for the whole history before the ex-date when NSE shows it raw, as reconcile() does.
LEVELS   MOTHERSON: all prices before 30 Apr 2024 miss the bonus of 18 Jul 2025, except 28 scattered days that have it --
  those days looked like the odd ones to the study, but they are the correct ones: the false step is -33 % on 30 Apr
  2024, where NSE shows none. Every earlier row is put on the level of those days, from NSE's price.
ODD_DAYS   single days off the level of the days around them (SHRIPISTON and the four above). The level is
  found by data.bhavcopy_history._levels; a day more than 5 % off it is rewritten as NSE's price x that level. A real
  move is on the level, so it is not touched.

    python -m tools.repair_price_basis                                 # dry run: prints the plan and its code
    python -m tools.repair_price_basis --csv plan.csv                  # ... and every row, before and after
    python -m tools.repair_price_basis --apply --plan CODE --undo-file F   # after a backup; refuses another plan
    python -m tools.repair_price_basis --undo F                        # put every changed value back

Nothing is re-scored: stored past scores keep their values, the next evening run reads the repaired rows.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import statistics
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

EVENTS = {          # symbol: (ex_date, price factor, share event, earlier NSE symbol)
    "CUPID": ("2026-03-09", 0.2, True, None),
    "JSWDULUX": ("2026-10-22", 0.1, True, "AKZOINDIA"),
    "OLAELEC": ("2026-10-13", 0.982063, False, None),
}
LEVELS = {          # symbol: (earlier NSE symbol, [(rows before this date, stored / NSE they must have)], oldest first)
    "MOTHERSON": ("MOTHERSUMI", [("2022-01-14", 4 / 9 * 194.95 / 234.8),    # demerger: NSE open on the day / close before
                                 ("2022-10-03", 4 / 9),                     # bonus 1:2 of 2022 and of 2025
                                 ("2024-04-30", 2 / 3)]),                   # bonus 1:2, 18 Jul 2025
}
ODD_DAYS = {"SHRIPISTON": None, "CHOLAFIN": None, "MFSL": None, "GLENMARK": None, "IDEA": None}
TOL = 0.004         # Dhan rounds to 2 decimals; OLAELEC's factor is only 1.8 % from 1
ODD_MIN = 0.05
FIELDS = ("open", "high", "low", "close", "volume", "delivery_qty", "source")
PX = FIELDS[:4]


def _num(v):
    return None if v is None or v != v else float(v)


def nse_rows(conn, symbols) -> dict:
    """{(symbol, date): {open, high, low, close, volume}} from the local Bhavcopy store."""
    from data.bhavcopy_history import _official
    df = _official(conn, "2019-01-01", "2999-12-31", set(symbols))
    return {(r.symbol, r.date): {f: _num(getattr(r, f)) for f in (*PX, "volume")} for r in df.itertuples(index=False)}


def _bars(conn, sym) -> list:
    rows = conn.execute("SELECT id, date, open, high, low, close, volume, delivery_qty, source FROM prices_daily "
                        "WHERE symbol=? AND series IN ('EQ','BE') ORDER BY date", (sym,)).fetchall()
    return [dict(zip(("id", "date", *FIELDS), (r[0], str(r[1])[:10], *(r[i] for i in range(2, 9))))) for r in rows]


def _near(a, b, tol=TOL):
    return bool(a and b) and abs(a / b - 1) <= tol


def _basis(hist, ref, f, share) -> list:
    """[(raw?, stored / NSE)] per bar; raw is None when it cannot be told. A day NSE does not have, or one before an older
    split (CUPID before April 2024: stored / NSE is 0.2 x 0.05), takes the basis of
    the nearest settled day when its close is within a third of it -- only for a split / bonus, where the other basis is
    5 or 10 times away. (OLAELEC's 1.8 % is inside a normal day, so there NSE must have the day.)"""
    out = []
    for b in hist:
        n = ref[b["date"]]
        r = round(float(b["close"]) / n["close"], 5) if n and n["close"] and b["close"] else None
        out.append([True if r and _near(r, 1.0) else False if r and _near(r, f) else None, r])
    if share:
        for order in (range(1, len(hist)), range(len(hist) - 2, -1, -1)):
            step = 1 if order.step > 0 else -1
            for i in order:
                a, b = out[i - step], out[i]
                if b[0] is None and a[0] is not None and hist[i]["close"] and \
                        2 / 3 < float(hist[i]["close"]) / float(hist[i - step]["close"]) < 1.5:
                    b[0] = a[0]
    return [tuple(x) for x in out]


def _fits(bar, seg, want):
    """The factor for a day NSE does not have: 1 (already right) or the one its segment needs, whichever puts the close
    within 12 % of the right close on both sides while the other is more than 20 % off one of them; else None."""
    f = want / statistics.median(float(b["close"]) / n["close"] for b, n in seg if n and n["close"])
    i = next(k for k, (b, _) in enumerate(seg) if b["id"] == bar["id"])
    side = [next((n["close"] * want for _, n in part if n and n["close"]), None) for part in (seg[:i][::-1], seg[i + 1:])]
    if None in side:
        return None
    off = {x: max(abs(float(bar["close"]) * x / s - 1) for s in side) for x in (1.0, f)}
    best = min(off, key=off.get)
    return best if off[best] <= 0.12 and max(off.values()) > 0.2 else None


def _change(sym, bar, new, why, ratio):
    new = {k: v for k, v in new.items() if v != bar[k]}
    return {"symbol": sym, "id": bar["id"], "date": bar["date"], "why": why, "stored_vs_nse": ratio,
            "old": {k: bar[k] for k in new}, "new": new} if new else None


def plan(conn, nse=None) -> dict:
    """{"changes": [...], "events": [...], "unconfirmed": [...]} -- reads only."""
    names = [*EVENTS, *ODD_DAYS, *(e[3] for e in EVENTS.values() if e[3]), *LEVELS, *(v[0] for v in LEVELS.values())]
    nse = nse_rows(conn, names) if nse is None else nse
    out, events, unsure = [], [], []
    for sym, (ex, f, share, old_name) in EVENTS.items():
        hist = [b for b in _bars(conn, sym) if b["date"] < ex]
        ref = {b["date"]: nse.get((sym, b["date"])) or (nse.get((old_name, b["date"])) if old_name else None)
               for b in hist}
        # is the history's volume raw? only asked where NSE has the day; mixed answers leave every volume alone
        vr = [float(b["volume"]) / ref[b["date"]]["volume"] for b in hist
              if ref[b["date"]] and ref[b["date"]]["volume"] and b["volume"]]
        raw_volume = share and bool(vr) and sum(_near(x, 1.0, 0.01) for x in vr) >= 0.98 * len(vr)
        raw = _basis(hist, ref, f, share)
        for b, (is_raw, ratio) in zip(hist, raw):
            new, why = {}, []
            if is_raw is not None:
                if is_raw:
                    new = {k: round(float(b[k]) * f, 2) for k in PX if b[k] is not None}
                    why.append(f"price stored raw, x{f:g}" + ("" if ratio else " (from the days beside it)"))
                    if b["source"] == "bhavcopy_archive":
                        new["source"] = "bhavcopy_archive_adj"          # data/ema_gap.ADJ_SOURCE
            else:
                unsure.append({"symbol": sym, "date": b["date"], "blocks": share, "note":
                               f"stored / NSE {ratio}, expected 1 or {f:g}" if ratio else "NSE has no row for this day here"})
            if raw_volume:
                for k in ("volume", "delivery_qty"):
                    if b[k]:
                        new[k] = int(round(float(b[k]) / f))
                why.append(f"volume stored raw, /{f:g}")
            c = _change(sym, b, new, "; ".join(why), ratio)
            if c:
                out.append(c)
        if share:
            for r in conn.execute("SELECT id, status, price_factor, price_rows, volume_rows, note, reconciled_at FROM "
                                  "corporate_actions WHERE symbol=? AND ex_date=?", (sym, ex)).fetchall():
                if r[1] not in ("adjusted", "already_adjusted"):
                    keys = ("status", "price_factor", "price_rows", "volume_rows", "note", "reconciled_at")
                    events.append({"symbol": sym, "id": r[0], "old": dict(zip(keys, [r[1], r[2], r[3], r[4], r[5],
                                   None if r[6] is None else str(r[6])])),
                                   "new": {"status": "adjusted", "price_factor": f,
                                           "price_rows": sum(c["symbol"] == sym and "close" in c["new"] for c in out),
                                           "volume_rows": sum(c["symbol"] == sym and "volume" in c["new"] for c in out),
                                           "note": "tools/repair_price_basis"}})
    from data.bhavcopy_history import _levels
    for sym, (old_name, spans) in LEVELS.items():
        lo = ""
        for hi, want in spans:
            seg = [(b, nse.get((sym, b["date"])) or nse.get((old_name, b["date"]))) for b in _bars(conn, sym) if lo <= b["date"] < hi]
            lo = hi
            vr = [float(b["volume"]) / n["volume"] for b, n in seg if n and n["volume"] and b["volume"]]
            for b, n in seg:
                if not n or not n["close"]:
                    f = _fits(b, seg, want)
                    if f is None:
                        unsure.append({"symbol": sym, "date": b["date"], "blocks": True, "note": "NSE has no row for this day here"})
                    elif f != 1.0:
                        out.append(_change(sym, b, {k: round(float(b[k]) * f, 2) for k in PX if b[k]},
                                           f"not in NSE's store; x{f:.4f} fits the days on both sides", None))
                    continue
                ratio, new, why = float(b["close"]) / n["close"], {}, []
                if not _near(ratio, want):
                    new = {k: round(n[k] * want, 2) for k in PX if n[k]}
                    why.append(f"stored / NSE {ratio:.4f}, must be {want:.4f}")
                if b["volume"] and n["volume"] and not _near(float(b["volume"]), n["volume"] * statistics.median(vr), 0.05):
                    new["volume"] = int(round(n["volume"] * statistics.median(vr)))
                    why.append("volume off the level around it")
                c = _change(sym, b, new, "; ".join(why), round(ratio, 5))
                if c:
                    out.append(c)
    for sym, old_name in ODD_DAYS.items():
        pairs = [(b, nse.get((sym, b["date"])) or nse.get((old_name, b["date"]))) for b in _bars(conn, sym) if b["close"]]
        pairs = [(b, n) for b, n in pairs if n and n["close"]]
        if not pairs:
            unsure.append({"symbol": sym, "date": None, "note": "no day of this stock is in the NSE store here"})
            continue
        ex = {str(r[0])[:10] for r in conn.execute("SELECT ex_date FROM corporate_actions WHERE symbol=?", (sym,)).fetchall()}
        level, odd, _ = _levels([float(b["close"]) / n["close"] for b, n in pairs], 0.005, ex, [b["date"] for b, _ in pairs])
        for i in sorted(odd):
            b, n = pairs[i]
            ratio = float(b["close"]) / n["close"]
            if level[i] is None or abs(ratio / level[i] - 1) < ODD_MIN:
                continue
            near = [float(pairs[j][0]["volume"]) / pairs[j][1]["volume"] for j in range(max(0, i - 10), min(len(pairs), i + 11))
                    if j not in odd and level[j] == level[i] and pairs[j][0]["volume"] and pairs[j][1]["volume"]]
            new = {k: round(n[k] * level[i], 2) for k in PX if n[k]}
            if near and n["volume"]:
                v = int(round(n["volume"] * statistics.median(near)))
                if not _near(float(b["volume"] or 0), v, 0.01):
                    new["volume"] = v
            c = _change(sym, b, new, f"day off its level ({ratio / level[i]:.3f} x)", round(ratio, 5))
            if c:
                out.append(c)
    first: dict = {}
    for s, d in nse:
        first[s] = min(d, first.get(s, d))
    return {"changes": out, "events": events, "unconfirmed": unsure, "nse_from": first}


def code(p) -> str:
    """Names exactly this plan, so --apply writes what was reviewed and nothing else."""
    body = [[c["id"], c["old"], c["new"]] for c in p["changes"]] + [[e["id"], e["old"], e["new"]] for e in p["events"]]
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()[:12]


def _write(conn, table, rid, values):
    cols = list(values)
    n = conn.execute(f"UPDATE {table} SET {', '.join(c + '=?' for c in cols)} WHERE id=?",
                     (*(values[c] for c in cols), rid)).rowcount
    if n != 1:
        raise RuntimeError(f"{table} id {rid}: {n} rows changed, expected 1")


def apply(conn, expect: str, undo_file: Path, nse=None) -> dict:
    p = plan(conn, nse)
    if not p["changes"]:
        return {"rows": 0, "events": 0}
    if code(p) != expect:
        raise SystemExit(f"The plan is now {code(p)}, not {expect}: the data changed since the dry run. Nothing written.")
    stuck = [u for u in p["unconfirmed"] if u.get("blocks")]
    if stuck:                                   # half a stock rescaled is worse than none
        raise SystemExit(f"{len(stuck)} row(s) of a split / bonus cannot be settled, first {stuck[0]}. Nothing written.")
    with open(undo_file, "x", encoding="utf-8") as fh:              # never over an earlier undo file
        json.dump(p, fh, default=str)
    try:
        for c in p["changes"]:
            _write(conn, "prices_daily", c["id"], c["new"])
        now = datetime.now().isoformat(timespec="seconds")
        for e in p["events"]:
            _write(conn, "corporate_actions", e["id"], {**e["new"], "reconciled_at": now})
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return {"rows": len(p["changes"]), "events": len(p["events"])}


def undo(conn, undo_file: Path) -> dict:
    p = json.loads(Path(undo_file).read_text(encoding="utf-8"))
    try:
        for c in p["changes"]:
            _write(conn, "prices_daily", c["id"], c["old"])
        for e in p["events"]:
            _write(conn, "corporate_actions", e["id"], e["old"])
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return {"rows": len(p["changes"]), "events": len(p["events"])}


def summary(p) -> list:
    out = []
    for sym in (*EVENTS, *LEVELS, *ODD_DAYS):
        cs = [c for c in p["changes"] if c["symbol"] == sym]
        px = [c["date"] for c in cs if "close" in c["new"]]
        un = [u for u in p["unconfirmed"] if u["symbol"] == sym]
        out.append({"symbol": sym, "price_rows": len(px), "first": min(px, default=None), "last": max(px, default=None),
                    "volume_rows": sum("volume" in c["new"] for c in cs), "unconfirmed": len(un), "nse_from": p["nse_from"].get(sym),
                    "note": un[0]["note"] if un else ""})
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Put mixed-basis price rows back on one basis (dry run by default)")
    ap.add_argument("--csv", help="write every changed row, before and after")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--plan", help="the code the dry run printed")
    ap.add_argument("--undo-file", help="where --apply saves the old values")
    ap.add_argument("--undo", metavar="FILE", help="restore the values saved in FILE")
    a = ap.parse_args(argv)
    if a.apply and not (a.plan and a.undo_file):
        ap.error("--apply needs --plan CODE and --undo-file FILE")
    from db.schema import get_connection
    conn = get_connection()
    try:
        if a.undo:
            print("restored", undo(conn, Path(a.undo)))
            return 0
        if a.apply:
            print("written", apply(conn, a.plan, Path(a.undo_file)))
            return 0
        p = plan(conn)
        for s in summary(p):
            print(s)
        for e in p["events"]:
            print("event", e["symbol"], e["old"]["status"], "->", e["new"]["status"], e["new"]["price_factor"])
        print(f"{len(p['changes'])} rows would change. Plan code: {code(p)}. Nothing written.")
        if a.csv:
            write_csv(p, a.csv)
        return 0
    finally:
        conn.close()


def write_csv(p, path):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["symbol", "date", "reason", "stored_vs_nse", *(f"{k}_{s}" for k in FIELDS for s in ("old", "new"))])
        for c in p["changes"]:
            w.writerow([c["symbol"], c["date"], c["why"], c["stored_vs_nse"],
                        *(c[s].get(k, "") for k in FIELDS for s in ("old", "new"))])


if __name__ == "__main__":
    sys.exit(main())
