#!/usr/bin/env python3
"""Single-URL screen state review.

The same URL can render a data screen, a loading screen, an error screen or a
session-ended screen. A one-shot request only sees one of them. This module
requests the URL in each reachable state and asserts that customer data is
never rendered outside the authenticated state, and that the state response
is not cacheable.
"""

import json
import sys
import time

import apicommon as A

MODULE = "api-screen-state-check"


def has(body, marker):
    return bool(marker) and marker.lower() in (body or "").lower()


def state_of(body, opts):
    auth = opts.get("marker_authenticated") or "authenticated"
    ended = opts.get("marker_session_ended") or "session-ended"
    error = opts.get("marker_error") or "error"
    if has(body, auth):
        return "authenticated"
    if has(body, ended):
        return "session-ended"
    if has(body, error):
        return "error"
    return "unknown"


def run(opts):
    started_ts = time.time()
    started_utc = A.utc_now()
    target = A.norm_base(opts.get("target", ""))
    if not target:
        return {"status": "error", "error": "Missing target"}

    budget = A.Budget(A.as_int(opts.get("max_requests"), 20, 8, 40))
    client = A.client_from(opts, budget,
                           delay=float(opts.get("delay") or 0.1))
    checks = A.Checks()
    flow = A.Flow(client, dict(opts))
    identifier = opts.get("identifier") or "test-user-0001"

    if not flow.launch_path:
        checks.info("flow-config", "Flow configuration",
                    "--launch-path is required.")
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)

    # ------------------------------------------------------- anonymous state
    try:
        r = client.get(flow.launch_path)
        state = state_of(r.text, opts)
        if state == "authenticated":
            checks.fail("anonymous-state", "Anonymous request is not authenticated",
                        "An unauthenticated GET rendered the authenticated "
                        "screen.",
                        severity="High",
                        evidence={"http_status": r.status,
                                  "state": state,
                                  "body": A.redact_text(r.text, 180)})
        elif state in ("session-ended", "error"):
            checks.pass_("anonymous-state", "Anonymous request is not authenticated",
                         f"An unauthenticated GET rendered the {state} screen.",
                         evidence={"http_status": r.status, "state": state})
        else:
            checks.info("anonymous-state", "Anonymous request is not authenticated",
                        "The unauthenticated response carried no configured "
                        "state marker.",
                        evidence={"http_status": r.status,
                                  "body": A.redact_text(r.text, 160)})
    except A.ProbeError as e:
        checks.info("anonymous-state", "Anonymous request is not authenticated",
                    f"Probe failed: {e}")

    # --------------------------------------------------- invalid token state
    invalid = "invalid-" + "0" * 24
    try:
        r = flow.launch(identifier, invalid)
        state = state_of(r.text, opts)
        if state == "authenticated":
            checks.fail("invalid-token-state", "Invalid token is not authenticated",
                        "A launch with an invalid token rendered the "
                        "authenticated screen.",
                        severity="High",
                        evidence={"http_status": r.status,
                                  "state": state,
                                  "body": A.redact_text(r.text, 180)})
        elif state in ("session-ended", "error"):
            checks.pass_("invalid-token-state", "Invalid token is not authenticated",
                         f"An invalid token rendered the {state} screen.",
                         evidence={"http_status": r.status, "state": state})
        else:
            checks.info("invalid-token-state", "Invalid token is not authenticated",
                        "The invalid-token response carried no configured state "
                        "marker.",
                        evidence={"http_status": r.status,
                                  "body": A.redact_text(r.text, 160)})
    except A.ProbeError as e:
        checks.info("invalid-token-state", "Invalid token is not authenticated",
                    f"Probe failed: {e}")

    # -------------------------------------------------- authenticated state
    token = None
    launch = None
    session = None
    if flow.issuer_path:
        try:
            token, launch, session = flow.authenticated_launch(identifier)
        except A.ProbeError as e:
            checks.info("authenticated-state", "Valid launch renders data",
                        f"Probe failed: {e}")
    if launch is not None and session:
        state = state_of(launch.text, opts)
        if state == "authenticated":
            checks.pass_("authenticated-state", "Valid launch renders data",
                         f"A valid launch rendered the authenticated screen "
                         f"(HTTP {launch.status}).",
                         evidence={"http_status": launch.status, "state": state})
        elif state in ("session-ended", "error"):
            checks.fail("authenticated-state", "Valid launch renders data",
                        f"A valid launch rendered the {state} screen instead of "
                        "the authenticated one.",
                        severity="Low",
                        evidence={"http_status": launch.status, "state": state})
        else:
            checks.info("authenticated-state", "Valid launch renders data",
                        "The valid launch response carried no configured state "
                        "marker.",
                        evidence={"http_status": launch.status,
                                  "body": A.redact_text(launch.text, 160)})
    else:
        checks.info("authenticated-state", "Valid launch renders data",
                    "No session was issued; the authenticated state was not "
                    "observed.")

    # -------------------------------------------------------- revoked state
    revoke = opts.get("revoke_path")
    if revoke and session:
        try:
            rr = client.post(revoke, data={}, cookies={flow.cookie: session})
            if rr.status >= 400:
                checks.info("revoked-state", "Revoked session is not authenticated",
                            f"The revocation endpoint returned HTTP {rr.status}; "
                            "revocation was not confirmed.",
                            evidence={"http_status": rr.status})
            else:
                r = client.get(flow.launch_path,
                               cookies={flow.cookie: session})
                state = state_of(r.text, opts)
                if state == "authenticated":
                    checks.fail("revoked-state", "Revoked session is not authenticated",
                                "A revoked session still rendered the "
                                "authenticated screen.",
                                severity="High",
                                evidence={"http_status": r.status,
                                          "state": state,
                                          "revoke_status": rr.status,
                                          "body": A.redact_text(r.text, 180)})
                elif state in ("session-ended", "error"):
                    checks.pass_("revoked-state", "Revoked session is not authenticated",
                                 f"A revoked session rendered the {state} screen.",
                                 evidence={"http_status": r.status,
                                           "state": state,
                                           "revoke_status": rr.status})
                else:
                    checks.info("revoked-state", "Revoked session is not authenticated",
                                "The revoked-session response carried no "
                                "configured state marker.",
                                evidence={"http_status": r.status})
        except A.ProbeError as e:
            checks.info("revoked-state", "Revoked session is not authenticated",
                        f"Probe failed: {e}")
    else:
        checks.info("revoked-state", "Revoked session is not authenticated",
                    "No --revoke-path configured or no session available; "
                    "revocation was not tested.")

    # ---------------------------------------------------------- state cache
    if launch is not None and session:
        cache = launch.cache_control()
        if "no-store" in cache or "private" in cache:
            checks.pass_("state-cache", "Authenticated state is not cacheable",
                         "The authenticated launch is marked private or "
                         "no-store.",
                         evidence={"cache_control": cache,
                                   "http_status": launch.status})
        elif "public" in cache or "max-age" in cache:
            checks.fail("state-cache", "Authenticated state is not cacheable",
                        "The authenticated launch is publicly cacheable.",
                        severity="Medium",
                        evidence={"cache_control": cache,
                                  "http_status": launch.status})
        else:
            checks.info("state-cache", "Authenticated state is not cacheable",
                        "No cache directive was observed on the "
                        "authenticated launch.",
                        evidence={"cache_control": cache or "absent"})
    else:
        checks.info("state-cache", "Authenticated state is not cacheable",
                    "No session was issued; cacheability was not tested.")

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
