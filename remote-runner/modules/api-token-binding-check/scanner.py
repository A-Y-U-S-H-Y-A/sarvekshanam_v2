#!/usr/bin/env python3
"""Token binding review.

A one-time token is only as strong as the claims it is bound to. This
module exercises the launch endpoint with: the same token twice, a token
minted for another principal, a mutated channel, a mutated token, case
and whitespace variants, and a small concurrent burst on one token.
A control that holds is reported as PASS; the same code therefore shows
positive assurance on a hardened flow and the failure on a weak one.
"""

import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import apicommon as A

MODULE = "api-token-binding-check"


def new_flow(target, opts, budget, delay=0.0):
    client = A.client_from(opts, budget, delay=delay)
    return client, A.Flow(client, dict(opts))


def run(opts):
    started_ts = time.time()
    started_utc = A.utc_now()
    target = A.norm_base(opts.get("target", ""))
    if not target:
        return {"status": "error", "error": "Missing target"}

    budget = A.Budget(A.as_int(opts.get("max_requests"), 30, 8, 60))
    client, flow = new_flow(target, opts, budget, delay=float(opts.get("delay") or 0.1))
    checks = A.Checks()

    identifier = opts.get("identifier") or "test-user-0001"
    other = opts.get("identifier_other") or (identifier + "-other")
    parallel = A.as_int(opts.get("parallel"), 4, 2, 6)

    if not flow.issuer_path or not flow.launch_path:
        checks.info("flow-config", "Flow configuration",
                    "Both --issuer-path and --launch-path are required.")
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)

    # ------------------------------------------------------------- baseline
    token, baseline, session = flow.authenticated_launch(identifier)
    if not token:
        checks.info("baseline", "Baseline launch",
                    "The issuer did not return a token; binding cannot be "
                    "tested. Check --issuer-path, --id-param, --token-field.")
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)
    if baseline is None or baseline.status >= 400 or not session:
        checks.info("baseline", "Baseline launch",
                    f"A valid token did not produce a session (HTTP "
                    f"{getattr(baseline, 'status', 'n/a')}); later checks "
                    "would be meaningless.",
                    evidence={"http_status": getattr(baseline, "status", None)})
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)
    checks.info("baseline", "Baseline launch",
                f"A fresh token launched successfully (HTTP {baseline.status}) "
                "and issued a session cookie.",
                evidence={"http_status": baseline.status,
                          "set_cookie": A.cookie_report(baseline)})

    # ---------------------------------------------------------------- replay
    try:
        _c, f2 = new_flow(target, opts, budget)
        r = f2.launch(identifier, token)
        if r.status >= 400:
            checks.pass_("replay", "Token is single-use",
                         f"Replaying the token returned HTTP {r.status}.",
                         evidence={"http_status": r.status,
                                   "body": A.redact_text(r.text, 160)})
        else:
            checks.fail("replay", "Token is single-use",
                        f"The same token launched twice (second HTTP "
                        f"{r.status}); the credential is reusable.",
                        severity="High",
                        evidence={"http_status": r.status,
                                  "set_cookie": A.cookie_report(r)})
    except A.ProbeError as e:
        checks.info("replay", "Token is single-use", f"Probe failed: {e}")

    # ------------------------------------------------------ cross-principal
    try:
        _c, f3 = new_flow(target, opts, budget)
        t_other, _r = f3.mint(identifier)
        if t_other:
            r = f3.launch(other, t_other)
            if r.status >= 400:
                checks.pass_("cross-principal", "Token is bound to the principal",
                             f"A token minted for '{identifier}' was refused "
                             f"for '{other}' (HTTP {r.status}).",
                             evidence={"http_status": r.status,
                                       "body": A.redact_text(r.text, 160)})
            else:
                checks.fail("cross-principal", "Token is bound to the principal",
                            f"A token minted for '{identifier}' launched as "
                            f"'{other}' (HTTP {r.status}); the token is not "
                            "bound to the identity it was issued for.",
                            severity="High",
                            evidence={"http_status": r.status})
    except A.ProbeError as e:
        checks.info("cross-principal", "Token is bound to the principal",
                    f"Probe failed: {e}")

    # --------------------------------------------------------- channel binding
    if flow.channel:
        try:
            t_ch, _r = flow.mint(identifier)
            if t_ch:
                _c, f4 = new_flow(target, opts, budget)
                r = f4.c.post(flow.launch_path, data={
                    flow.id_param: identifier,
                    flow.token_param: t_ch,
                    flow.channel_param: flow.channel + "-mutated",
                }, headers={"Content-Type": "application/x-www-form-urlencoded"})
                if r.status >= 400:
                    checks.pass_("channel-binding", "Token is bound to the channel",
                                 f"A mutated channel was refused (HTTP {r.status}).",
                                 evidence={"http_status": r.status})
                else:
                    checks.fail("channel-binding", "Token is bound to the channel",
                                f"A token minted for channel '{flow.channel}' "
                                f"was accepted with a mutated channel (HTTP "
                                f"{r.status}).",
                                severity="Medium",
                                evidence={"http_status": r.status})
        except A.ProbeError as e:
            checks.info("channel-binding", "Token is bound to the channel",
                        f"Probe failed: {e}")
    else:
        checks.info("channel-binding", "Token is bound to the channel",
                    "No --channel configured; channel binding not tested.")

    # ----------------------------------------------------------- tampered token
    try:
        t_t, _r = flow.mint(identifier)
        if t_t:
            mutated = (t_t[:-1] + ("0" if t_t[-1] != "0" else "1"))
            _c, f5 = new_flow(target, opts, budget)
            r = f5.launch(identifier, mutated)
            if r.status >= 400:
                checks.pass_("token-tamper", "Tampered tokens are refused",
                             f"A token with the last character changed was "
                             f"refused (HTTP {r.status}).",
                             evidence={"http_status": r.status})
            else:
                checks.fail("token-tamper", "Tampered tokens are refused",
                            f"A token with the last character changed was "
                            f"accepted (HTTP {r.status}).",
                            severity="High",
                            evidence={"http_status": r.status})
    except A.ProbeError as e:
        checks.info("token-tamper", "Tampered tokens are refused",
                    f"Probe failed: {e}")

    # ------------------------------------------------------ case / whitespace
    variants = [
        ("uppercase", lambda t: t.upper()),
        ("trailing-space", lambda t: t + " "),
    ]
    accepted = []
    for label, fn in variants:
        try:
            t_v, _r = flow.mint(identifier)
            if not t_v:
                continue
            _c, f6 = new_flow(target, opts, budget)
            r = f6.launch(identifier, fn(t_v))
            if r.status < 400 and A.cookie_values(r):
                accepted.append({"variant": label, "http_status": r.status})
        except A.ProbeError:
            continue
    if accepted:
        checks.fail("token-normalisation", "Token normalisation",
                    "Case or whitespace variants of a token were accepted, so "
                    "the value is normalised before comparison.",
                    severity="Low", evidence={"accepted": accepted})
    else:
        checks.pass_("token-normalisation", "Token normalisation",
                     "Uppercase and trailing-space variants were refused.")

    # ------------------------------------------------------------------ race
    try:
        t_race, _r = flow.mint(identifier)
        if t_race:
            barrier = threading.Barrier(parallel)
            results = []

            def worker():
                _c, f7 = new_flow(target, opts, budget, delay=0.0)
                try:
                    barrier.wait(timeout=10)
                    rr = f7.launch(identifier, t_race)
                    return rr.status, bool(A.cookie_values(rr))
                except Exception as e:  # noqa: BLE001 - collected per thread
                    return None, str(e)[:80]

            with ThreadPoolExecutor(max_workers=parallel) as ex:
                futures = [ex.submit(worker) for _ in range(parallel)]
                for f in futures:
                    results.append(f.result(timeout=30))
            ok = [r for r in results if isinstance(r[0], int) and r[0] < 400]
            statuses = [r[0] for r in results]
            valid = [r for r in results if isinstance(r[0], int)]
            if len(valid) < 2:
                checks.info("race-single-use", "Single use is atomic",
                            "Fewer than two concurrent probes completed; the "
                            "race result is not conclusive.",
                            evidence={"results": statuses})
            elif len(ok) <= 1:
                checks.pass_("race-single-use", "Single use is atomic",
                             f"{parallel} simultaneous launches on one token "
                             f"produced {len(ok)} success(es).",
                             evidence={"statuses": statuses})
            else:
                checks.fail("race-single-use", "Single use is atomic",
                            f"{parallel} simultaneous launches on one token "
                            f"produced {len(ok)} successes; the token can be "
                            "redeemed more than once under concurrency.",
                            severity="High",
                            evidence={"statuses": statuses})
    except A.ProbeError as e:
        checks.info("race-single-use", "Single use is atomic",
                    f"Probe failed: {e}")
    except threading.BrokenBarrierError:
        checks.info("race-single-use", "Single use is atomic",
                    "Concurrent workers did not start together; result not "
                    "conclusive.")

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

