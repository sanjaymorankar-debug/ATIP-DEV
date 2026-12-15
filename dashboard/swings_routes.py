"""
/swings: missed swings, the exit rules in force and the rotation advice (15 Dec 2026, swing-capture study). Both mobile
apps load these pages through the web views (More -> Reports -> Missed swings, and a card on Home). Times are IST.

    GET  /swings?setting=B&stage=&side=UP     the page
    GET  /api/missed-swings?setting=B         the stored funnel and the largest missed swings
    POST /api/missed-swings/run               {"setting": "B"} build and store it now          trading server only
    GET  /api/exit-status                     each open position's stop, trailing state and sell level
    GET  /api/rotation-advice                 which open position a stronger candidate would replace (advice only)

Nothing here places, changes or cancels an order.
"""                                     # no `from __future__ import annotations`: FastAPI must see `Req` itself
from dashboard import ux_kit as K

e = K.e

SETTING_WORDS = {"A": "8 % or 2×ATR", "B": "8 % and 2×ATR", "C": "15 % and 3×ATR"}


def positions(conn) -> list:
    """Every open pool position with its exit levels, and its session's arm in words."""
    from orders import arms, sessions
    words = {a["id"]: a.get("describe") or "Session's own target and stop" for a in arms.board(conn)}
    out = []
    for s in sessions.list_sessions(conn)["sessions"]:
        for h in (s.get("pool") or {}).get("open") or []:
            entry, mark, stop = h.get("entry"), h.get("mark"), h.get("stop")
            out.append({"session": s["id"], "symbol": h["symbol"], "qty": h.get("qty"), "since": h.get("since"),
                        "entry": entry, "mark": mark, "stop": stop,
                        "stop_pct": round((float(stop) / entry - 1) * 100, 2) if stop and entry else None,
                        "trailing": "Trailing" if h.get("trailing") else "Fixed",
                        "sell_at": h.get("sell_at"), "sell_from": h.get("sell_from"), "rule": words.get(s["id"], "—"),
                        "pnl_pct": round((mark / entry - 1) * 100, 2) if mark and entry else None,
                        "unrealised": h.get("unrealised")})
    return out


def card_html(conn) -> str:
    """The Home card: the newest stored run in one line."""
    from research.swing_capture.live import latest
    d = latest(conn, "B", limit=1)
    if not d["run"]:
        text = 'No run stored yet. <a href="/swings">Run it →</a>'
    else:
        s = d["summary"]
        text = (f'{s["captured"]} of {s["swings_up"]} upward swings captured, {e(d["since"])} to {e(d["upto"])}. '
                f'<a href="/swings">Where the rest were lost →</a>')
    return f'<div class="ax-card" data-widget="swings"><h2>Missed swings</h2><p class="ax-small">{text}</p></div>'


def page_html(conn, setting: str = "B", stage: str = "", side: str = "UP", root: str = "", app: bool = False) -> str:
    from dashboard.shell import page
    from orders import rotation
    from research.swing_capture.funnel import STAGES
    from research.swing_capture.live import latest
    setting = setting if setting in SETTING_WORDS else "B"
    side = side if side in ("UP", "DOWN") else "UP"
    stage = stage if stage in STAGES else ""
    d = latest(conn, setting, stage or None, side)
    opt = lambda pairs, cur: "".join(f'<option value="{e(v)}"{" selected" if v == cur else ""}>{e(l)}</option>'
                                     for v, l in pairs)
    pick = ('<form class="ax-card" method="get" action="/swings" style="display:flex;gap:8px;align-items:end;flex-wrap:wrap">'
            f'<div><label for="sw-set">Swing size</label><select class="ax-select" id="sw-set" name="setting">'
            f'{opt(SETTING_WORDS.items(), setting)}</select></div>'
            f'<div><label for="sw-stage">Lost at</label><select class="ax-select" id="sw-stage" name="stage">'
            f'{opt([("", "Any stage")] + [(k, v) for k, v in STAGES.items() if k != "h"], stage)}</select></div>'
            f'<div><label for="sw-side">Direction</label><select class="ax-select" id="sw-side" name="side">'
            f'{opt([("UP", "Up"), ("DOWN", "Down (not traded)")], side)}</select></div>'
            '<button class="ax-btn sm" type="submit">Show</button></form>')
    actions = (f'<button class="ax-btn sm" type="button" id="sw-run" data-setting="{setting}" '
               'style="align-self:flex-end">Run now</button>')
    if not d["run"]:
        body = ('<div class="ax-card"><div class="ax-empty">No missed-swing run stored for this size yet. "Run now" '
                'builds it from the stored prices, scores and session trades.</div></div>')
    else:
        s = d["summary"]
        kpi = lambda lbl, val, sub: (f'<div class="ax-kpi" role="group" aria-label="{e(lbl)}"><div class="ax-lbl">{e(lbl)}'
                                     f'</div><div class="ax-val">{val}</div><div class="ax-sub2">{sub}</div></div>')
        top = max((r for r in s["funnel"] if not r["stage"].startswith(("h.", "Captured"))),
                  key=lambda r: r["swings"], default=None)
        strip = ('<div class="ax-kpis">' +
                 kpi("Upward swings", s["swings_up"], f'{e(d["since"])} to {e(d["upto"])}') +
                 kpi("Traded", s["traded"], "a session bought during the swing") +
                 kpi("Captured", s["captured"], "40 % of the move or more") +
                 kpi("Biggest loss stage", e(top["stage"][:1].upper()) if top and top["swings"] else "—",
                     e(top["stage"][3:]) if top and top["swings"] else "") + '</div>')
        funnel = K.table("sw-funnel", [("stage", "Where it was lost", "text"), ("swings", "Swings", "int"),
                                       ("share_pct", "Share", "rate"), ("median_move_pct", "Median move", "rate"),
                                       ("move_left_rs", "Move not captured, ₹", "money"),
                                       ("mechanical_rs", "Rule trade, ₹", "money")],
                         s["funnel"], name=f"swing-funnel-{setting}", tools=False,
                         caption=f'Swing: {s["rule"]}. Sessions counted: {d["top_n"]}. ₹ are per ₹25,000 a swing and are '
                                 'not additive: the sessions cannot hold every swing at once. "Rule trade" buys after a '
                                 '1×ATR confirmation and trails 2×ATR, net of charges, on swings picked with hindsight.')
        rows = [dict(r, when=f'{r["start_date"]} → {r["end_date"]}', score=r["weakest"] or "—",
                     rank=r["best_rank"] if r["best_rank"] is not None else "—") for r in d["rows"]]
        missed = K.table("sw-missed", [("symbol", "Stock", "text"), ("when", "Swing", "text"), ("move_pct", "Move", "pct"),
                                       ("days", "Days", "int"), ("atr_pct", "ATR", "rate"), ("stage_label", "Lost at", "text"),
                                       ("rank", "Best rank", "text"), ("score", "Weakest score", "text"),
                                       ("captured_pct", "Captured", "pct"), ("mech_rs", "Rule trade, ₹", "pnl")],
                         rows, name=f"missed-swings-{setting}", empty="No swing at this stage.",
                         drawer=lambda r: {"title": f'{r["symbol"]} {r["when"]}', "rows": [
                             ["Move", f'{r["move_pct"]:+.1f}% in {r["days"]} days'], ["ATR (14)", f'{r["atr_pct"]:.1f}%'],
                             ["Lost at", r["stage_label"]], ["Best rank while it ran", str(r["rank"])],
                             ["Weakest score", r["score"]]], "link": f'/stock/{r["symbol"]}'})
        body = (strip + f'<section class="ax-card"><h2>Funnel</h2>{funnel}</section>'
                f'<section class="ax-card"><h2>Largest missed swings</h2>{missed}<p class="ax-small ax-muted">Built '
                f'{e(d["created_at_ist"])} IST from stored data ({s["price_repairs"]} price rows repaired while reading; '
                'nothing stored was changed).</p></section>')
    pos = positions(conn)
    held = K.table("sw-pos", [("session", "Session", "text"), ("symbol", "Stock", "text"), ("since", "Bought", "text"),
                              ("entry", "Entry", "money"), ("mark", "Last", "money"), ("pnl_pct", "Now", "pct"),
                              ("stop", "Stop", "money"), ("stop_pct", "Stop vs entry", "pct"), ("trailing", "Stop state", "text"),
                              ("sell_at", "Sell at", "money"), ("rule", "Rules of the arm", "text")], pos,
                   name="exit-status", empty="No open position.")
    adv = rotation.advice(conn)
    rot = K.table("sw-rot", [("session", "Session", "text"), ("out", "Weakest held", "text"), ("out_score", "Score", "text"),
                             ("out_days", "Days", "int"), ("out_pnl_pct", "Now", "pct"), ("in", "Stronger candidate", "text"),
                             ("in_score", "Score", "text")], adv["suggestions"], name="rotation", tools=False,
                  empty=f'No rotation suggested: no position held {adv["settings"]["min_days"]}+ days and under water has a '
                        f'candidate {adv["settings"]["margin"]:g}+ points stronger.')
    body += (f'<section class="ax-card"><h2>Open positions: stop, trailing, sale</h2>{held}</section>'
             f'<section class="ax-card"><h2>Slot rotation (advice only)</h2>{rot}<p class="ax-small ax-muted">Nothing is '
             'sold automatically: in the 15 Dec back-test rotation did not add a reliable gain.</p></section>')
    js = """<script>(function(){var b=document.getElementById('sw-run');if(!b)return;b.addEventListener('click',function(){
b.disabled=true;b.textContent='Running…';AX.api('/api/missed-swings/run',{body:{setting:b.getAttribute('data-setting')}})
.then(function(){location.reload();}).catch(function(x){alert(x.message);b.disabled=false;b.textContent='Run now';});});})();</script>"""
    return page("Missed swings", pick + body + js, "/swings", root=root, app=app, actions=actions,
                job="Which strong moves the sessions missed, at which step, and what protects the open trades (IST)")


def register(app, guard, Req, get_connection, json_safe):
    from starlette.concurrency import run_in_threadpool
    from starlette.responses import HTMLResponse, JSONResponse

    def with_conn(fn):
        conn = get_connection()
        try:
            return fn(conn)
        finally:
            conn.close()

    @app.get("/swings", response_class=HTMLResponse)
    async def swings_page(request: Req, setting: str = "B", stage: str = "", side: str = "UP"):
        ua = request.headers.get("user-agent", "")
        root = request.scope.get("root_path") or ""
        in_app = "ATIPApp/" in ua or request.query_params.get("app") == "1"
        return HTMLResponse(await run_in_threadpool(with_conn, lambda conn: page_html(conn, setting, stage, side,
                                                                                      root=root, app=in_app)))

    @app.get("/api/missed-swings")
    async def missed(setting: str = "B", stage: str = "", side: str = "UP", limit: int = 100):
        from research.swing_capture.live import latest
        return JSONResponse(json_safe(await run_in_threadpool(
            with_conn, lambda conn: latest(conn, setting, stage or None, side, limit))))

    @app.post("/api/missed-swings/run", dependencies=guard)
    async def missed_run(request: Req):
        from ops.role import is_viewer
        if is_viewer():
            return JSONResponse({"error": "the view-only server does not build reports"}, status_code=403)
        try:
            b = await request.json()
        except Exception:
            b = {}
        setting = str(b.get("setting") or "B") if isinstance(b, dict) else "B"
        if setting not in SETTING_WORDS:
            return JSONResponse({"error": "setting must be A, B or C"}, status_code=400)

        def go(conn):
            from research.swing_capture import live
            res = live.build(conn, setting)
            return {"run": live.store(conn, res), "summary": res["summary"]}
        return JSONResponse(json_safe(await run_in_threadpool(with_conn, go)))

    @app.get("/api/exit-status")
    async def exit_status():
        return JSONResponse(json_safe({"positions": await run_in_threadpool(with_conn, positions)}))

    @app.get("/api/rotation-advice")
    async def rotation_advice():
        from orders.rotation import advice
        return JSONResponse(json_safe(await run_in_threadpool(with_conn, advice)))
