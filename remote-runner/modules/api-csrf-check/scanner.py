#!/usr/bin/env python3
"""Cross-site request forgery review for state-changing POST endpoints.

The module establishes a real session through the configured launch flow,
then repeats a launch and the session heartbeat with a foreign Origin and
Referer. It also inspects the session cookie's SameSite scope and the CORS
preflight answer. A target that enforces the browser origin is reported as
PASS; a target that accepts the cross-site request is reported as FAIL.
"""

import json
import sys
import time

import apicommon as A

MODULE = "api-csrf-check"


def accepted(status):
    return isinstance(status, int) and status < 400


def rejected(status):
    return isinstance(status, int) and 400 <= status < 500


def run(opts):
    started_ts = time.time()
    started_utc = A.utc_now()
    target = A.norm_base(opts.get("target", ""))
    if not target:
        return {"status": "error", "error": "Missing target"}

    budget = A.Budget(A.as_int(opts.get("max_requests"), 30, 8, 50))
    client = A.client_from(opts, budget,
                           delay=float(opts.get("delay") or 0.1))
    checks = A.Checks()
    flow = A.Flow(client, dict(opts))
    identifier = opts.get("identifier") or "test-user-0001"
    foreign = opts.get("foreign_origin") or "https://origin.invalid"

    if not flow.issuer_path or not flow.launch_path:
        checks.info("flow-config", "Flow configuration",
                    "Both --issuer-path and --launch-path are required to "
                    "obtain a session for the CSRF probes.")
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)

    token, launch, session = flow.authenticated_launch(identifier)
    if not session or launch is None or launch.status >= 400:
        checks.info("baseline", "Session baseline",
                    "A valid launch did not issue a session cookie (HTTP "
                    f"{getattr(launch, 'status', 'n/a')}); cross-site probes "
                    "cannot be authenticated.",
                    evidence={"http_status": getattr(launch, "status", None)})
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)

    checks.info("baseline", "Session baseline",
                f"Launch returned HTTP {launch.status} and issued a session.",
                evidence={"http_status": launch.status,
                          "set_cookie": A.cookie_report(launch)})

    # ---------------------------------------------------------- SameSite
    cookies = A.cookie_report(launch)
    weak = [c for c in cookies
            if str(c.get("samesite", "")).lower() in ("none", "absent")]
    if weak:
        checks.fail("cookie-samesite", "Session cookie SameSite",
                    "SameSite is None or absent, so the browser attaches the "
                    "session to cross-site POSTs.",
                    severity="Medium",
                    evidence={"cookies": [{"name": c["name"],
                                           "samesite": c["samesite"]}
                                          for c in weak]})
    elif cookies:
        checks.pass_("cookie-samesite", "Session cookie SameSite",
                     "Every session cookie is SameSite Lax or Strict.",
                     evidence={"cookies": [{"name": c["name"],
                                            "samesite": c["samesite"]}
                                           for c in cookies]})
    else:
        checks.info("cookie-samesite", "Session cookie SameSite",
                    "No Set-Cookie header was observed; SameSite is unknown.")

    # ------------------------------------------------------ foreign Origin
    try:
        token2, _r = flow.mint(identifier)
        if token2:
            r = flow.launch(identifier, token2,
                            headers={"Origin": foreign})
            if accepted(r.status):
                checks.fail("origin-launch", "Launch rejects a foreign Origin",
                            f"A launch with Origin '{foreign}' was accepted "
                            f"(HTTP {r.status}).",
                            severity="High",
                            evidence={"http_status": r.status,
                                      "origin": foreign,
                                      "set_cookie": A.cookie_report(r)})
            elif rejected(r.status):
                checks.pass_("origin-launch", "Launch rejects a foreign Origin",
                             f"A launch with Origin '{foreign}' was refused "
                             f"(HTTP {r.status}).",
                             evidence={"http_status": r.status,
                                       "origin": foreign})
            else:
                checks.info("origin-launch", "Launch rejects a foreign Origin",
                            f"Launch returned HTTP {r.status}; the result is "
                            "not conclusive.")
        else:
            checks.info("origin-launch", "Launch rejects a foreign Origin",
                        "A second token could not be minted.")
    except A.ProbeError as e:
        checks.info("origin-launch", "Launch rejects a foreign Origin",
                    f"Probe failed: {e}")

    # --------------------------------------------------- heartbeat probes
    if not flow.heartbeat_path:
        checks.info("origin-heartbeat", "Heartbeat rejects a foreign Origin",
                    "No --heartbeat-path configured; heartbeat CSRF not tested.")
        checks.info("referer-heartbeat", "Heartbeat rejects a foreign Referer",
                    "No --heartbeat-path configured; heartbeat CSRF not tested.")
    else:
        try:
            r = flow.heartbeat(session, headers={"Origin": foreign})
            if accepted(r.status):
                checks.fail("origin-heartbeat", "Heartbeat rejects a foreign Origin",
                            f"A heartbeat with Origin '{foreign}' was accepted "
                            f"(HTTP {r.status}).",
                            severity="High",
                            evidence={"http_status": r.status,
                                      "origin": foreign,
                                      "body": A.redact_text(r.text, 160)})
            elif rejected(r.status):
                checks.pass_("origin-heartbeat", "Heartbeat rejects a foreign Origin",
                             f"A heartbeat with Origin '{foreign}' was refused "
                             f"(HTTP {r.status}).",
                             evidence={"http_status": r.status,
                                       "origin": foreign})
            else:
                checks.info("origin-heartbeat", "Heartbeat rejects a foreign Origin",
                            f"Heartbeat returned HTTP {r.status}; not conclusive.")
        except A.ProbeError as e:
            checks.info("origin-heartbeat", "Heartbeat rejects a foreign Origin",
                        f"Probe failed: {e}")

        try:
            r = flow.heartbeat(session, headers={
                "Referer": foreign.rstrip("/") + "/page"})
            if accepted(r.status):
                checks.fail("referer-heartbeat", "Heartbeat rejects a foreign Referer",
                            "A heartbeat with a foreign Referer was accepted "
                            f"(HTTP {r.status}).",
                            severity="High",
                            evidence={"http_status": r.status,
                                      "body": A.redact_text(r.text, 160)})
            elif rejected(r.status):
                checks.pass_("referer-heartbeat", "Heartbeat rejects a foreign Referer",
                             f"A heartbeat with a foreign Referer was refused "
                             f"(HTTP {r.status}).",
                             evidence={"http_status": r.status})
            else:
                checks.info("referer-heartbeat", "Heartbeat rejects a foreign Referer",
                            f"Heartbeat returned HTTP {r.status}; not conclusive.")
        except A.ProbeError as e:
            checks.info("referer-heartbeat", "Heartbeat rejects a foreign Referer",
                        f"Probe failed: {e}")

        csrf_param = opts.get("csrf_param")
        if csrf_param:
            try:
                r = flow.heartbeat(session, payload={})
                if accepted(r.status):
                    checks.fail("csrf-field", "Anti-CSRF field is required",
                                f"A heartbeat without '{csrf_param}' was "
                                f"accepted (HTTP {r.status}).",
                                severity="Medium",
                                evidence={"http_status": r.status,
                                          "csrf_param": csrf_param})
                elif rejected(r.status):
                    checks.pass_("csrf-field", "Anti-CSRF field is required",
                                 f"A heartbeat without '{csrf_param}' was "
                                 f"refused (HTTP {r.status}).",
                                 evidence={"http_status": r.status,
                                           "csrf_param": csrf_param})
                else:
                    checks.info("csrf-field", "Anti-CSRF field is required",
                                f"Heartbeat returned HTTP {r.status}; not "
                                "conclusive.")
            except A.ProbeError as e:
                checks.info("csrf-field", "Anti-CSRF field is required",
                            f"Probe failed: {e}")
        else:
            checks.info("csrf-field", "Anti-CSRF field is required",
                        "No --csrf-param configured; token-field enforcement "
                        "was not asserted.")

    # --------------------------------------------------------- preflight
    if flow.heartbeat_path:
        try:
            r = client.request("OPTIONS", flow.heartbeat_path, headers={
                "Origin": foreign,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            })
            allow_origin = r.header("access-control-allow-origin")
            allow_creds = r.header("access-control-allow-credentials").lower()
            reflected = allow_origin in (foreign, "*")
            if reflected and allow_creds == "true":
                checks.fail("cors-preflight", "CORS preflight is restricted",
                            "Preflight reflects an arbitrary origin and allows "
                            "credentials.",
                            severity="Medium",
                            evidence={"http_status": r.status,
                                      "allow_origin": allow_origin,
                                      "allow_credentials": allow_creds})
            elif reflected:
                checks.fail("cors-preflight", "CORS preflight is restricted",
                            "Preflight reflects an arbitrary origin.",
                            severity="Low",
                            evidence={"http_status": r.status,
                                      "allow_origin": allow_origin})
            else:
                checks.pass_("cors-preflight", "CORS preflight is restricted",
                             "Preflight does not reflect the foreign origin.",
                             evidence={"http_status": r.status,
                                       "allow_origin": allow_origin or "absent"})
        except A.ProbeError as e:
            checks.info("cors-preflight", "CORS preflight is restricted",
                        f"Probe failed: {e}")
    else:
        checks.info("cors-preflight", "CORS preflight is restricted",
                    "No --heartbeat-path configured; preflight not tested.")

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
