#!/usr/bin/env python3
"""Session lifecycle review.

Covers the session that a successful launch creates: cookie attributes and
scope, fixation, concurrent-session behaviour, heartbeat authentication and
payload, and whether the session can be revoked. Both outcomes matter: a
clean result is positive assurance that the same checks were performed.
"""

import json
import re
import sys
import time

import apicommon as A

MODULE = "api-session-lifecycle-check"

SESSIONISH = re.compile(r"(sess|sid|auth|token|jwt|login)", re.I)
SENSITIVE_KEYS = ("name", "email", "phone", "pan", "account", "balance",
                  "amount", "address", "dob", "customer", "token",
                  "secret", "salary", "spend")


def run(opts):
    started_ts = time.time()
    started_utc = A.utc_now()
    target = A.norm_base(opts.get("target", ""))
    if not target:
        return {"status": "error", "error": "Missing target"}

    budget = A.Budget(A.as_int(opts.get("max_requests"), 30, 8, 60))
    client = A.client_from(opts, budget, delay=float(opts.get("delay") or 0.15))
    checks = A.Checks()
    flow = A.Flow(client, dict(opts))

    identifier = opts.get("identifier") or "test-user-0001"

    if not flow.issuer_path or not flow.launch_path:
        checks.info("flow-config", "Flow configuration",
                    "Both --issuer-path and --launch-path are required.")
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)

    token, launch, session = flow.authenticated_launch(identifier)
    if not session or launch is None or launch.status >= 400:
        checks.info("baseline", "Session issued",
                    "No session cookie was issued by a valid launch (HTTP "
                    f"{getattr(launch, 'status', 'n/a')}); session checks "
                    "cannot run.",
                    evidence={"http_status": getattr(launch, "status", None),
                              "set_cookie": A.cookie_report(launch)
                              if launch is not None else []})
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)

    cookies = A.cookie_report(launch)
    checks.info("baseline", "Session issued",
                f"Launch returned HTTP {launch.status} and issued "
                f"{len(cookies)} cookie(s).",
                evidence={"http_status": launch.status, "cookies": cookies})

    # ---------------------------------------------------------- cookie flags
    relevant = [c for c in cookies if SESSIONISH.search(c["name"])] or cookies
    missing_https = [c["name"] for c in relevant if not (c["secure"] and c["httponly"])]
    if missing_https:
        detail = []
        for c in relevant:
            flags = []
            if not c["secure"]:
                flags.append("Secure")
            if not c["httponly"]:
                flags.append("HttpOnly")
            if flags:
                detail.append(f"{c['name']} missing {', '.join(flags)}")
        checks.fail("cookie-flags", "Session cookie flags",
                    "Cookie attributes are incomplete: " + "; ".join(detail),
                    severity="Medium",
                    evidence={"cookies": relevant})
    else:
        checks.pass_("cookie-flags", "Session cookie flags",
                     "Every session cookie sets Secure and HttpOnly.",
                     evidence={"cookies": relevant})

    weak_samesite = [c for c in relevant
                     if str(c["samesite"]).lower() in ("none", "absent")]
    if weak_samesite:
        checks.fail("cookie-samesite", "Session cookie SameSite",
                    "SameSite is None or absent, so the browser will attach "
                    "the session to cross-site requests.",
                    severity="Low",
                    evidence={"cookies": [{"name": c["name"],
                                           "samesite": c["samesite"]}
                                          for c in weak_samesite]})
    else:
        checks.pass_("cookie-samesite", "Session cookie SameSite",
                     "SameSite is Lax or Strict on every session cookie.")

    by_name = {}
    for c in cookies:
        by_name.setdefault(c["name"], []).append(c)
    shared = {n: v for n, v in by_name.items() if len(v) > 1}
    if shared:
        checks.fail("cookie-scope", "Cookie name uniqueness",
                    "The same cookie name is issued more than once (different "
                    "Path values); the first value wins and a planted cookie "
                    "can shadow the real one.",
                    severity="Low",
                    evidence={"duplicates": {n: [c["path"] for c in v]
                                             for n, v in shared.items()}})
    else:
        checks.pass_("cookie-scope", "Cookie name uniqueness",
                     "Each cookie name is issued once.")

    unprefixed = [c["name"] for c in relevant if not c["host_prefix"]]
    if unprefixed:
        checks.info("cookie-prefix", "Cookie name prefix",
                    "No __Host- prefix; the cookie can be set from a parent "
                    "domain if one ever hosts untrusted content.",
                    evidence={"cookies": unprefixed})
    else:
        checks.pass_("cookie-prefix", "Cookie name prefix",
                     "Session cookies use the __Host- prefix.")

    # ------------------------------------------------------ heartbeat checks
    if flow.heartbeat_path:
        try:
            r = flow.heartbeat(None)
            if r.status in (401, 403, 400, 419):
                checks.pass_("heartbeat-auth", "Heartbeat requires a session",
                             f"A heartbeat without a session cookie returned "
                             f"HTTP {r.status}.",
                             evidence={"http_status": r.status})
            elif r.status < 400:
                checks.fail("heartbeat-auth", "Heartbeat requires a session",
                            f"A heartbeat without a session cookie returned "
                            f"HTTP {r.status}; the endpoint is unauthenticated.",
                            severity="High",
                            evidence={"http_status": r.status,
                                      "body": A.redact_text(r.text, 160)})
        except A.ProbeError as e:
            checks.info("heartbeat-auth", "Heartbeat requires a session",
                        f"Probe failed: {e}")

        try:
            r = flow.heartbeat(session)
            ev = {"http_status": r.status,
                  "body": A.redact_text(r.text, 200),
                  "keys": sorted(r.json.keys()) if isinstance(r.json, dict) else None}
            if r.status >= 400:
                checks.info("heartbeat-schema", "Heartbeat payload",
                            f"Heartbeat with a valid session returned HTTP "
                            f"{r.status}.")
            else:
                keys = [k for k in (r.json or {}) if isinstance(k, str)] \
                    if isinstance(r.json, dict) else []
                leaks = [k for k in keys
                         if any(s in k.lower() for s in SENSITIVE_KEYS)]
                if leaks:
                    checks.fail("heartbeat-schema", "Heartbeat payload",
                                "Heartbeat returns identity or financial "
                                f"fields: {', '.join(leaks)}.",
                                severity="Low", evidence=ev)
                else:
                    checks.pass_("heartbeat-schema", "Heartbeat payload",
                                 "Heartbeat returns only session timing "
                                 "fields.", evidence=ev)
        except A.ProbeError as e:
            checks.info("heartbeat-schema", "Heartbeat payload",
                        f"Probe failed: {e}")
    else:
        checks.info("heartbeat", "Heartbeat endpoints",
                    "No --heartbeat-path configured; heartbeat checks skipped.")

    # ------------------------------------------------------------- fixation
    session2 = None
    try:
        token2, launch2, session2 = flow.authenticated_launch(identifier)
        if session2:
            ev = {"first": A.mask(session), "second": A.mask(session2)}
            if session2 != session:
                checks.pass_("fixation", "Session value is rotated",
                             "A second launch issued a different session value.",
                             evidence=ev)
            else:
                checks.fail("fixation", "Session value is rotated",
                            "A second launch reused the same session value; a "
                            "value known before authentication stays valid.",
                            severity="High", evidence=ev)
        else:
            checks.info("fixation", "Session value is rotated",
                        "The second launch did not issue a session cookie.")
    except A.ProbeError as e:
        checks.info("fixation", "Session value is rotated", f"Probe failed: {e}")

    # --------------------------------------------------------- displacement
    if flow.heartbeat_path and session2:
        try:
            r = flow.heartbeat(session)
            single = A.as_bool(opts.get("single_session_expected"))
            if r.status < 400:
                checks.info("displacement", "Session displacement",
                            "Both sessions stay alive; the design allows more "
                            "than one active session per principal.",
                            evidence={"http_status": r.status})
            elif single:
                checks.pass_("displacement", "Session displacement",
                             "Only one session is active per principal; the "
                             "newer launch terminated the older one.",
                             evidence={"http_status": r.status})
            else:
                checks.fail("displacement", "Session displacement",
                            "A new launch silently terminated the previous "
                            "session for the same principal.",
                            severity="Low",
                            evidence={"http_status": r.status})
        except A.ProbeError as e:
            checks.info("displacement", "Session displacement",
                        f"Probe failed: {e}")

    # --------------------------------------------------------------- logout
    paths = [p.strip() for p in
             (opts.get("logout_paths") or "logout,session/logout,api/logout").split(",")
             if p.strip()]
    active = session2 or session
    found = None
    for p in paths:
        try:
            r = client.post(p, data={}, cookies={flow.cookie: active})
        except A.ProbeError:
            continue
        if r.status < 400:
            found = (p, r)
            break
    if not found:
        checks.fail("logout", "Session revocation",
                    f"None of the {len(paths)} revocation paths responded "
                    "successfully; a session cannot be ended by the user "
                    "before it expires.",
                    severity="Low", evidence={"probed": paths})
    else:
        path, r = found
        if flow.heartbeat_path:
            try:
                hb = flow.heartbeat(active)
                if hb.status >= 400:
                    checks.pass_("logout", "Session revocation",
                                 f"POST /{path} ended the session; the next "
                                 f"heartbeat returned HTTP {hb.status}.",
                                 evidence={"path": path,
                                           "logout_status": r.status,
                                           "heartbeat_status": hb.status})
                else:
                    checks.fail("logout", "Session revocation",
                                f"POST /{path} returned HTTP {r.status} but the "
                                "session stayed valid.",
                                severity="Medium",
                                evidence={"path": path,
                                          "heartbeat_status": hb.status})
            except A.ProbeError as e:
                checks.info("logout", "Session revocation", f"Probe failed: {e}")
        else:
            checks.info("logout", "Session revocation",
                        f"POST /{path} responded HTTP {r.status}; configure "
                        "--heartbeat-path to confirm revocation.",
                        evidence={"path": path})

    return A.build_result(MODULE, target, checks, started_utc, started_ts,
                          budget)


def main(argv):
    if len(argv) < 2:
        print(json.dumps({"status": "error", "error": "Missing target"}))
        return 1
    try:
        print(json.dumps(run(A.parse_args(argv[1:])), indent=2))
        return 0
    except A.BudgetExceeded as e:
        print(json.dumps({"status": "error", "error": str(e)}, indent=2))
        return 1
    except Exception as e:  # noqa: BLE001 - module boundary
        print(json.dumps({"status": "error",
                          "error": f"{type(e).__name__}: {e}"}, indent=2))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))

