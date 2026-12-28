"""
W7 enterprise API and pages. Authentication / authorization is done once, by
enterprise/authz.py (middleware); these handlers read request.state.principal.
While enterprise.enabled is false every route below except /api/enterprise/status
answers 503 -- ATIP stays single-user.

  public   GET  /api/enterprise/status
           POST /api/auth/login        {username, password, tenant_id?} -> token + HttpOnly cookie
           GET/POST /api/auth/hub      ?ticket=  signed by bkesari.com (enterprise/hub_login.py); POST adds an MFA code
           POST /api/auth/register     {username, password, email, tenant_name}  (allow_self_registration)
           POST /api/auth/reset        {reset_token, new_password}
  self     GET  /api/auth/me     POST /api/auth/logout     POST /api/auth/password {old_password, new_password}
  account  GET/PUT /api/account/profile          GET /api/account/risk-profile
           GET /api/account/notifications        POST /api/account/notifications/read {ids?}
           GET/POST /api/account/api-keys        DELETE /api/account/api-keys/{key_id}
           GET/POST /api/account/watchlists      DELETE /api/account/watchlists/{id}
           GET/POST /api/account/alerts          DELETE /api/account/alerts/{id}
           GET/POST /api/account/reports         DELETE /api/account/reports/{id}
  admin    GET/POST /api/admin/users   PUT /api/admin/users/{id} {status}   PUT /api/admin/users/{id}/roles
           POST /api/admin/users/{id}/password-reset
           GET/POST /api/admin/tenants   PUT /api/admin/tenants/{id}   POST /api/admin/tenants/{id}/status
           GET /api/admin/roles   PUT /api/admin/roles/{role}   GET /api/admin/permissions
           GET/PUT /api/admin/risk-profiles/{TENANT|USER}/{id}
           GET /api/admin/plans   PUT /api/admin/plans/{id}   GET/PUT /api/admin/subscriptions/{tenant}
           GET /api/admin/usage   POST /api/admin/invoices   GET /api/admin/audit
  pages    GET /login   /account   /admin

Tenant administrators (SUPER_ADMIN of a non-default tenant) act on their own tenant
only; creating tenants, changing tenant status, plans and prices is reserved to
the platform administrator (SUPER_ADMIN of the default tenant).
"""

# No `from __future__ import annotations` (FastAPI must see the real Request class).
from fastapi.responses import HTMLResponse, JSONResponse


def register(app, guard, Req, get_connection, json_safe):
    from enterprise import apikeys, audit, billing, notifications, profiles, rbac, service, tenants, users, workspace
    from enterprise.config import COOKIE, REFRESH_COOKIE, enabled, settings
    from enterprise.users import AuthError

    BAD = (ValueError, KeyError, TypeError)

    def err(e, code=400):
        return JSONResponse({"error": str(e)}, status_code=code)

    def off():
        return err("enterprise features are disabled (config.json enterprise.enabled = false)", 503)

    async def body(request):
        try:
            b = await request.json()
        except Exception:
            return {}
        return b if isinstance(b, dict) else {}

    def me(request):
        return getattr(request.state, "principal", None) or {}

    def conn_ready():
        c = get_connection()
        service.ensure_seeded(c)
        return c

    def scope_tenant(p, tenant_id):
        """Tenant admins may only act on their own tenant."""
        if not p.get("platform_admin") and tenant_id != p.get("tenant_id"):
            raise ValueError("you can only administer your own tenant")

    def run(fn, code=400):
        """Wrap a handler body: disabled -> 503; errors -> 4xx; connection closed."""
        async def _h(request, *a, **k):
            if not enabled():
                return off()
            c = conn_ready()
            try:
                return JSONResponse(json_safe(await fn(request, c, *a, **k)))
            except AuthError as e:
                return err(e, 401)
            except BAD as e:
                return err(e, 404 if str(e).startswith("no ") else code)
            finally:
                c.close()
        return _h

    # -- public ------------------------------------------------------------------------
    @app.get("/api/enterprise/status")
    async def ent_status():
        s = settings()
        return JSONResponse({"enabled": s["enabled"], "self_registration": s["allow_self_registration"],
                             "network": "bound per dashboard_host (127.0.0.1 by default); W7 does not change it"})

    @app.post("/api/auth/login")
    async def ent_login(request: Req):
        if not enabled():
            return off()
        b = await body(request)
        c = conn_ready()
        try:
            out = users.login(c, b.get("username"), b.get("password"), b.get("tenant_id"),
                              request.client.host if request.client else None, request.headers.get("user-agent"),
                              otp=b.get("otp"))
        except AuthError as e:
            return err(e, 401)
        finally:
            c.close()
        return _session_response(out)

    def _session_response(out):
        resp = JSONResponse(out)
        from enterprise.config import cookie_secure
        resp.set_cookie(COOKIE, out["token"], httponly=True, samesite="strict", secure=cookie_secure(),
                        max_age=int(float(settings()["session_hours"]) * 3600))
        # W8: the refresh token rides in its own HttpOnly cookie, sent only to the refresh route
        resp.set_cookie(REFRESH_COOKIE, out["refresh_token"], httponly=True, samesite="strict",
                        secure=cookie_secure(), path="/api/auth/refresh",
                        max_age=int(float(settings().get("refresh_days", 14)) * 86400))
        return resp

    def _hub_login(request, ticket, otp=None):
        """(session, claims) for the hub's ticket. TicketError / AuthError say why not."""
        from enterprise import hub_login as H
        ip = request.client.host if request.client else None
        c = conn_ready()
        try:
            claims = H.read_ticket(ticket)
            username = H.username_for(claims["email"])
            if not username:
                audit.record(c, "auth.login_refused", actor=claims["email"][:40], ip=ip,
                             details={"reason": "no ATIP login for this bkesari.com sign-in"})
                raise AuthError("Your bkesari.com sign-in has no ATIP account. Ask ATIP's owner to add it.")
            return users.hub_login(c, username, claims["email"], ip, request.headers.get("user-agent"), otp=otp,
                                   before_open=lambda: H.spend(claims)), claims
        finally:
            c.close()

    def _hub_signed_in(resp, out):
        from enterprise.config import cookie_secure
        resp.headers["Cache-Control"] = "no-store"
        # No refresh cookie: when this session ends, bkesari.com is asked again whether the person may still come in.
        resp.set_cookie(COOKIE, out["token"], httponly=True, samesite="strict", secure=cookie_secure(),
                        max_age=int(float(settings()["session_hours"]) * 3600))
        return resp

    def _hub_next(out, claims):
        from dashboard.security import dashboard_root_path
        from enterprise.hub_login import safe_next
        root = dashboard_root_path()
        return root + "/account" if out["must_change_password"] else safe_next(claims["next"], root)

    @app.get("/api/auth/hub")
    async def ent_hub(request: Req, ticket: str = None, next: str = None):
        from enterprise import hub_login as H
        if not enabled() or not H.configured():
            return err("not found", 404)
        from dashboard.security import dashboard_root_path
        if ticket:
            root, headers = dashboard_root_path(), {"Cache-Control": "no-store"}
            try:
                out, claims = _hub_login(request, ticket)
            except (H.TicketError, AuthError) as e:
                html = H.mfa_page(ticket, root) if str(e) == "mfa_required" else H.error_page(str(e), root)
                return HTMLResponse(html, status_code=401, headers=headers)
            return _hub_signed_in(HTMLResponse(H.done_page(_hub_next(out, claims))), out)
        from urllib.parse import urlencode

        from fastapi.responses import RedirectResponse
        return RedirectResponse(H.hub_url() + "?" + urlencode({"next": H.safe_next(next, dashboard_root_path())}),
                                status_code=302, headers={"Cache-Control": "no-store"})

    @app.post("/api/auth/hub")
    async def ent_hub_mfa(request: Req):
        from enterprise import hub_login as H
        if not enabled() or not H.configured():
            return err("not found", 404)
        b = await body(request)
        try:
            out, claims = _hub_login(request, b.get("ticket"), str(b.get("otp") or ""))
        except (H.TicketError, AuthError) as e:
            return err("Enter your MFA code." if str(e) == "mfa_required" else e, 401)
        return _hub_signed_in(JSONResponse({"url": _hub_next(out, claims)}), out)

    @app.post("/api/auth/refresh")
    async def ent_refresh(request: Req):
        """W8: exchange a refresh token (body refresh_token or the atip_refresh cookie) for a
        new session + a new refresh token. Reuse of a used token revokes everything."""
        if not enabled():
            return off()
        b = await body(request)
        c = conn_ready()
        try:
            out = users.refresh(c, b.get("refresh_token") or request.cookies.get(REFRESH_COOKIE),
                                request.client.host if request.client else None, request.headers.get("user-agent"))
        except AuthError as e:
            resp = err(e, 401)
            resp.delete_cookie(REFRESH_COOKIE, path="/api/auth/refresh")
            return resp
        finally:
            c.close()
        return _session_response(out)

    @app.post("/api/auth/register")
    async def ent_register(request: Req):
        if not enabled():
            return off()
        if not settings()["allow_self_registration"]:
            return err("self-registration is disabled", 403)
        b = await body(request)
        c = conn_ready()
        try:
            name = (b.get("tenant_name") or "").strip()
            tid = "t-" + "".join(ch for ch in name.lower() if ch.isalnum())[:30]
            if len(tid) < 4:
                raise ValueError("tenant_name required")
            tenants.create(c, tid, name, actor="self-registration")
            billing.subscribe(c, tid, "FREE", "TRIAL", days=30, actor="self-registration")
            u = users.create_user(c, b.get("username"), b.get("password"), tid, ["SUPER_ADMIN"], email=b.get("email"),
                                  status="PENDING", actor="self-registration")
            return JSONResponse({"user_id": u["user_id"], "tenant_id": tid, "status": "PENDING",
                                 "note": "a platform administrator must activate the account"})
        except BAD as e:
            return err(e)
        finally:
            c.close()

    @app.post("/api/auth/reset")
    async def ent_reset(request: Req):
        async def f(req, c):
            b = await body(req)
            users.reset_password(c, b.get("reset_token"), b.get("new_password"))
            return {"status": "password reset; sign in again"}
        return await run(f)(request)

    # -- self --------------------------------------------------------------------------
    @app.get("/api/auth/me")
    async def ent_me(request: Req):
        async def f(req, c):
            p = me(req)
            if not p.get("user_id"):
                return {**p, "note": "legacy token principal"}
            return {"principal": p, "user": users.get(c, p["user_id"]),
                    "permissions": sorted(rbac.permissions_for(c, p.get("roles", []))),
                    "trading_profile": profiles.effective(c, p["tenant_id"], p["user_id"])}
        return await run(f)(request)

    @app.post("/api/auth/logout")
    async def ent_logout(request: Req):
        if not enabled():
            return off()
        c = conn_ready()
        try:
            tok = request.cookies.get(COOKIE) or (request.headers.get("authorization") or "")[7:].strip()
            if tok:
                p = users.session_principal(c, tok)
                users.logout(c, tok)
                if p:                                  # W8: sign-out also ends the refresh-token families
                    c.execute("UPDATE enterprise_refresh_token SET revoked_at=CURRENT_TIMESTAMP WHERE user_id=? AND "
                              "tenant_id=? AND revoked_at IS NULL", (p["user_id"], p["tenant_id"]))
                    c.commit()
        finally:
            c.close()
        resp = JSONResponse({"status": "signed out"})
        resp.delete_cookie(COOKIE)
        resp.delete_cookie(REFRESH_COOKIE, path="/api/auth/refresh")
        return resp

    # -- W8 MFA (TOTP) ------------------------------------------------------------------
    @app.get("/api/account/mfa")
    async def acc_mfa_status(request: Req):
        async def f(req, c):
            from enterprise import mfa
            return {"mfa_enabled": mfa.enabled(c, me(req)["user_id"])}
        return await run(f)(request)

    @app.post("/api/account/mfa/enroll")
    async def acc_mfa_enroll(request: Req):
        async def f(req, c):
            from enterprise import mfa
            return mfa.enroll(c, me(req)["user_id"])
        return await run(f)(request)

    @app.post("/api/account/mfa/confirm")
    async def acc_mfa_confirm(request: Req):
        async def f(req, c):
            from enterprise import mfa
            return mfa.confirm(c, me(req)["user_id"], (await body(req)).get("code"))
        return await run(f)(request)

    @app.post("/api/account/mfa/disable")
    async def acc_mfa_disable(request: Req):
        async def f(req, c):
            from enterprise import mfa
            return mfa.disable(c, me(req)["user_id"], (await body(req)).get("code"))
        return await run(f)(request)

    @app.get("/api/account/mfa/recovery")
    async def acc_mfa_recovery_status(request: Req):
        async def f(req, c):
            from enterprise.w32 import recovery_status
            return recovery_status(c, me(req)["user_id"])
        return await run(f)(request)

    @app.post("/api/account/mfa/recovery")
    async def acc_mfa_recovery_generate(request: Req):
        async def f(req, c):
            from enterprise.w32 import generate_recovery_codes
            return generate_recovery_codes(c, me(req)["user_id"], (await body(req)).get("code"))
        return await run(f)(request)

    @app.post("/api/auth/password")
    async def ent_password(request: Req):
        async def f(req, c):
            b = await body(req)
            users.change_password(c, me(req)["user_id"], b.get("old_password"), b.get("new_password"))
            return {"status": "password changed; all sessions signed out"}
        return await run(f)(request)

    # -- account -------------------------------------------------------------------------
    @app.get("/api/account/profile")
    async def acc_profile(request: Req):
        return await run(lambda req, c: _a(users.get(c, me(req)["user_id"])))(request)

    @app.put("/api/account/profile")
    async def acc_profile_put(request: Req):
        async def f(req, c):
            b = await body(req)
            return users.update_profile(c, me(req)["user_id"], b.get("email"), b.get("display_name"),
                                        b.get("preferences"))
        return await run(f)(request)

    @app.get("/api/account/risk-profile")
    async def acc_risk(request: Req):
        return await run(lambda req, c: _a(profiles.effective(c, me(req)["tenant_id"], me(req)["user_id"])))(request)

    @app.get("/api/account/notifications")
    async def acc_notes(request: Req, unread: bool = False):
        return await run(lambda req, c: _a(notifications.inbox(c, me(req)["user_id"], unread)))(request)

    @app.post("/api/account/notifications/read")
    async def acc_notes_read(request: Req):
        async def f(req, c):
            b = await body(req)
            return {"marked": notifications.mark_read(c, me(req)["user_id"], b.get("ids"))}
        return await run(f)(request)

    @app.get("/api/account/api-keys")
    async def acc_keys(request: Req):
        return await run(lambda req, c: _a(apikeys.list_keys(c, me(req)["user_id"])))(request)

    @app.post("/api/account/api-keys")
    async def acc_keys_new(request: Req):
        async def f(req, c):
            b = await body(req)
            p = me(req)
            return apikeys.create(c, p["user_id"], p["tenant_id"], b.get("name") or "key", b.get("scopes") or [],
                                  int(b.get("days", 90)))
        return await run(f)(request)

    @app.delete("/api/account/api-keys/{key_id}")
    async def acc_keys_del(key_id: str, request: Req):
        async def f(req, c):
            apikeys.revoke(c, me(req)["user_id"], key_id, me(req)["user_id"])
            return {"revoked": key_id}
        return await run(f)(request)

    for kind, table, key in (("watchlists", "enterprise_watchlist", "watchlist_id"),
                             ("alerts", "enterprise_alert_rule", "rule_id"),
                             ("reports", "enterprise_report", "report_id")):
        _workspace_routes(app, Req, run, body, me, kind, table, key, workspace)

    # -- admin ---------------------------------------------------------------------------
    @app.get("/api/admin/users")
    async def adm_users(request: Req, tenant_id: str = None):
        async def f(req, c):
            p = me(req)
            t = tenant_id or (None if p.get("platform_admin") else p["tenant_id"])
            if t:
                scope_tenant(p, t)
            return users.list_users(c, t)
        return await run(f)(request)

    @app.post("/api/admin/users")
    async def adm_user_new(request: Req):
        async def f(req, c):
            b = await body(req)
            p = me(req)
            t = b.get("tenant_id") or p["tenant_id"]
            scope_tenant(p, t)
            if "SUPER_ADMIN" in (b.get("roles") or []) and not p.get("platform_admin") and t != p["tenant_id"]:
                raise ValueError("only the platform administrator can create administrators of other tenants")
            return users.create_user(c, b.get("username"), b.get("password"), t, b.get("roles") or ["VIEWER"],
                                     b.get("email"), b.get("display_name"), b.get("status", "ACTIVE"),
                                     actor=p.get("username"), must_change_password=bool(b.get("must_change_password",
                                                                                                True)))
        return await run(f)(request)

    def _member_check(c, p, uid):
        if p.get("platform_admin"):
            return
        if p["tenant_id"] not in users.memberships(c, uid):
            raise ValueError(f"no user {uid}")

    @app.put("/api/admin/users/{uid}")
    async def adm_user_status(uid: str, request: Req):
        async def f(req, c):
            b = await body(req)
            _member_check(c, me(req), uid)
            return users.set_status(c, uid, b.get("status"), actor=me(req).get("username"))
        return await run(f)(request)

    @app.put("/api/admin/users/{uid}/roles")
    async def adm_user_roles(uid: str, request: Req):
        async def f(req, c):
            b = await body(req)
            p = me(req)
            t = b.get("tenant_id") or p["tenant_id"]
            scope_tenant(p, t)
            return users.set_roles(c, uid, t, b.get("roles") or [], actor=p.get("username"))
        return await run(f)(request)

    @app.post("/api/admin/users/{uid}/mfa-reset")
    async def adm_user_mfa_reset(uid: str, request: Req):
        async def f(req, c):
            from enterprise import mfa
            _member_check(c, me(req), uid)
            return mfa.admin_reset(c, uid, me(req).get("username"))
        return await run(f)(request)

    @app.post("/api/admin/users/{uid}/password-reset")
    async def adm_user_reset(uid: str, request: Req):
        async def f(req, c):
            _member_check(c, me(req), uid)
            return users.issue_reset(c, uid, me(req).get("username"))
        return await run(f)(request)

    @app.get("/api/admin/tenants")
    async def adm_tenants(request: Req):
        async def f(req, c):
            p = me(req)
            rows = tenants.list_all(c) if p.get("platform_admin") else [tenants.get(c, p["tenant_id"])]
            for t in rows:
                t["usage"] = tenants.usage(c, t["tenant_id"])
                t["effective_limits"] = tenants.effective_limits(c, t["tenant_id"])
                t["subscription"] = billing.subscription(c, t["tenant_id"])
            return rows
        return await run(f)(request)

    def _platform(req):
        if not me(req).get("platform_admin"):
            raise ValueError("platform administrator only")

    @app.post("/api/admin/tenants")
    async def adm_tenant_new(request: Req):
        async def f(req, c):
            _platform(req)
            b = await body(req)
            t = tenants.create(c, b.get("tenant_id"), b.get("name"), b.get("settings"), b.get("limits"),
                               actor=me(req).get("username"))
            if b.get("plan"):
                billing.subscribe(c, t["tenant_id"], b["plan"], actor=me(req).get("username"))
            return t
        return await run(f)(request)

    @app.put("/api/admin/tenants/{tid}")
    async def adm_tenant_put(tid: str, request: Req):
        async def f(req, c):
            scope_tenant(me(req), tid)
            b = await body(req)
            if b.get("limits") and not me(req).get("platform_admin"):
                raise ValueError("tenant limits are set by the platform administrator")
            return tenants.update(c, tid, b.get("name"), b.get("settings"), b.get("limits"),
                                  actor=me(req).get("username"))
        return await run(f)(request)

    @app.post("/api/admin/tenants/{tid}/status")
    async def adm_tenant_status(tid: str, request: Req):
        async def f(req, c):
            _platform(req)
            b = await body(req)
            return tenants.set_status(c, tid, b.get("status"), b.get("reason", ""), actor=me(req).get("username"))
        return await run(f)(request)

    @app.get("/api/admin/roles")
    async def adm_roles(request: Req):
        return await run(lambda req, c: _a({r[0]: {"description": r[1], "permissions": sorted(
            rbac.role_permissions(c, r[0]))} for r in c.execute("SELECT role, description FROM enterprise_role")}))(request)

    @app.put("/api/admin/roles/{role}")
    async def adm_role_put(role: str, request: Req):
        async def f(req, c):
            _platform(req)
            b = await body(req)
            perms = sorted(rbac.set_role_permissions(c, role, b.get("permissions") or []))
            audit.record(c, "role.permissions", actor=me(req).get("username"), resource=role,
                         details={"permissions": perms})
            return {"role": role, "permissions": perms}
        return await run(f)(request)

    @app.get("/api/admin/permissions")
    async def adm_perms(request: Req):
        return await run(lambda req, c: _a(rbac.PERMISSIONS))(request)

    @app.get("/api/admin/risk-profiles/{scope}/{sid}")
    async def adm_prof(scope: str, sid: str, request: Req):
        async def f(req, c):
            t = sid if scope.upper() == "TENANT" else me(req)["tenant_id"]
            scope_tenant(me(req), t)
            if scope.upper() == "USER":
                _member_check(c, me(req), sid)
            return profiles.get(c, scope.upper(), sid)
        return await run(f)(request)

    @app.put("/api/admin/risk-profiles/{scope}/{sid}")
    async def adm_prof_put(scope: str, sid: str, request: Req):
        async def f(req, c):
            t = sid if scope.upper() == "TENANT" else me(req)["tenant_id"]
            scope_tenant(me(req), t)
            if scope.upper() == "USER":
                _member_check(c, me(req), sid)
            return profiles.set_profile(c, scope.upper(), sid, await body(req), actor=me(req).get("username"))
        return await run(f)(request)

    @app.get("/api/admin/plans")
    async def adm_plans(request: Req):
        return await run(lambda req, c: _a(billing.plans(c)))(request)

    @app.put("/api/admin/plans/{pid}")
    async def adm_plan_put(pid: str, request: Req):
        async def f(req, c):
            _platform(req)
            return billing.set_price(c, pid, (await body(req)).get("price_month"), me(req).get("username"))
        return await run(f)(request)

    @app.get("/api/admin/subscriptions/{tid}")
    async def adm_sub(tid: str, request: Req):
        async def f(req, c):
            scope_tenant(me(req), tid)
            return billing.subscription(c, tid)
        return await run(f)(request)

    @app.put("/api/admin/subscriptions/{tid}")
    async def adm_sub_put(tid: str, request: Req):
        async def f(req, c):
            _platform(req)
            b = await body(req)
            return billing.subscribe(c, tid, b.get("plan_id"), b.get("status", "ACTIVE"), int(b.get("days", 30)),
                                     actor=me(req).get("username"))
        return await run(f)(request)

    @app.get("/api/admin/usage")
    async def adm_usage(request: Req, tenant_id: str = None, days: int = 30):
        async def f(req, c):
            t = tenant_id or me(req)["tenant_id"]
            scope_tenant(me(req), t)
            return [dict(r) for r in c.execute("SELECT * FROM enterprise_usage WHERE tenant_id=? ORDER BY date DESC, "
                                               "metric LIMIT ?", (t, int(days) * 10))]
        return await run(f)(request)

    @app.post("/api/admin/invoices")
    async def adm_invoice(request: Req):
        async def f(req, c):
            _platform(req)
            b = await body(req)
            return billing.draft_invoice(c, b.get("tenant_id"), b.get("period_start"), b.get("period_end"),
                                         me(req).get("username"))
        return await run(f)(request)

    @app.get("/api/admin/audit")
    async def adm_audit(request: Req, tenant_id: str = None, user_id: str = None, action: str = None,
                        limit: int = 200):
        async def f(req, c):
            p = me(req)
            t = tenant_id or (None if p.get("platform_admin") else p["tenant_id"])
            if t:
                scope_tenant(p, t)
            return audit.query(c, t, user_id, action, limit)
        return await run(f)(request)

    # -- pages -----------------------------------------------------------------------------
    @app.get("/login", response_class=HTMLResponse)
    async def login_page():
        from dashboard.enterprise_page import render_login
        return HTMLResponse(render_login())

    @app.get("/account", response_class=HTMLResponse)
    async def account_page():
        from dashboard.enterprise_page import render_account
        return HTMLResponse(render_account())

    @app.get("/admin", response_class=HTMLResponse)
    async def admin_page():
        from dashboard.enterprise_page import render_admin
        return HTMLResponse(render_admin())


async def _a(v):
    return v


def _workspace_routes(app, Req, run, body, me, kind, table, key, workspace):
    save = {"watchlists": lambda c, p, b: workspace.save_watchlist(c, p["tenant_id"], p["user_id"], b.get("name"),
                                                                   b.get("symbols"), b.get("shared", False),
                                                                   b.get("watchlist_id")),
            "alerts": lambda c, p, b: workspace.save_alert(c, p["tenant_id"], p["user_id"], b.get("name"),
                                                           b.get("symbol", ""), b.get("feature"), b.get("op"),
                                                           b.get("value"), b.get("rule_id")),
            "reports": lambda c, p, b: workspace.save_report(c, p["tenant_id"], p["user_id"], b.get("name"),
                                                             b.get("kind"), b.get("params"), b.get("shared", False),
                                                             b.get("report_id"))}[kind]

    async def lst(request: Req):
        return await run(lambda req, c: _a(workspace.list_owned(c, table, me(req)["tenant_id"],
                                                                me(req)["user_id"])))(request)

    async def new(request: Req):
        async def f(req, c):
            return save(c, me(req), await body(req))
        return await run(f)(request)

    async def rm(item_id: str, request: Req):
        async def f(req, c):
            workspace.delete_owned(c, table, key, item_id, me(req)["tenant_id"], me(req)["user_id"])
            return {"deleted": item_id}
        return await run(f)(request)

    lst.__name__, new.__name__, rm.__name__ = f"acc_{kind}", f"acc_{kind}_new", f"acc_{kind}_del"
    app.get(f"/api/account/{kind}")(lst)
    app.post(f"/api/account/{kind}")(new)
    app.delete(f"/api/account/{kind}/{{item_id}}")(rm)
