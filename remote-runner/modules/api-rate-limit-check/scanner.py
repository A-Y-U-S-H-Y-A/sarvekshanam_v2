#!/usr/bin/env python3
"""Anti-automation review for a single endpoint.

Sends a short, bounded burst at one endpoint and looks for a throttle:
HTTP 429, a Retry-After, or a rate-limit header family. The default
budget is deliberately small, and the burst only runs when the caller
passes --acknowledge-rate-test, so the module is safe to include in a
shared module library without surprising anyone.
"""

import json
import sys
import time

import apicommon as A

MODULE = "api-rate-limit-check"

RATE_HEADERS = ("ratelimit-limit", "ratelimit-remaining", "ratelimit-reset",
                "x-ratelimit-limit", "x-ratelimit-remaining",
                "x-ratelimit-reset", "retry-after", "x-retry-after")


def run(opts):
    started_ts = time.time()
    started_utc = A.utc_now()
    target = A.norm_base(opts.get("target", ""))
    if not target:
        return {"status": "error", "error": "Missing target"}

    path = (opts.get("path") or "").strip()
    budget = A.Budget(A.as_int(opts.get("max_requests"), 25, 4, 60))
    client = A.client_from(opts, budget, delay=float(opts.get("delay") or 0.0))
    checks = A.Checks()

    if not path:
        checks.info("config", "Endpoint",
                    "No --path configured; the module needs one endpoint to "
                    "burst.")
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)

    if not A.as_bool(opts.get("acknowledge_rate_test")):
        checks.info("consent", "Rate-limit test is acknowledged",
                    "Pass --acknowledge-rate-test to send the bounded burst. "
                    "Nothing was sent.")
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)

    method = (opts.get("method") or "POST").upper()
    body = opts.get("body") or "{}"
    form = A.as_bool(opts.get("form"))
    count = A.as_int(opts.get("requests"), 12, 3, 30)
    gap = max(0.0, float(opts.get("burst_delay") or 0.05))
    auth_sensitive = A.as_bool(opts.get("auth_sensitive"), True)
    cookie_name = opts.get("session_cookie") or "session"
    cookie_value = opts.get("session_value") or ""

    statuses = []
    throttled_at = None
    headers_seen = {}
    error = None
    for i in range(count):
        try:
            kwargs = {}
            if form:
                kwargs["data"] = body
                kwargs["headers"] = {
                    "Content-Type": "application/x-www-form-urlencoded"}
            else:
                kwargs["data"] = body
                kwargs["headers"] = {"Content-Type": "application/json"}
            if cookie_value:
                kwargs["cookies"] = {cookie_name: cookie_value}
            r = client.request(method, path, **kwargs)
        except A.ProbeError as e:
            error = str(e)[:140]
            break
        statuses.append(r.status)
        for name in RATE_HEADERS:
            value = r.header(name)
            if value:
                headers_seen[name] = value[:60]
        if r.status == 429 and throttled_at is None:
            throttled_at = i + 1
        if gap:
            time.sleep(gap)

    ev = {"sent": len(statuses), "statuses": statuses[:30],
          "rate_headers": headers_seen}
    if error:
        ev["stopped"] = error

    if throttled_at:
        checks.pass_("rate-limit", "Endpoint throttles repeated requests",
                     f"HTTP 429 appeared on request {throttled_at} of "
                     f"{len(statuses)}.", evidence=ev)
    elif len(statuses) < count:
        checks.info("rate-limit", "Endpoint throttles repeated requests",
                    f"Burst stopped after {len(statuses)} request(s): {error}",
                    evidence=ev)
    else:
        checks.fail("rate-limit", "Endpoint throttles repeated requests",
                    f"{len(statuses)} sequential requests were all accepted "
                    "without a 429; an attacker can script this endpoint at "
                    "full speed.",
                    severity="High" if auth_sensitive else "Medium",
                    evidence=ev)

    if "retry-after" in headers_seen:
        checks.pass_("retry-after", "Throttle response is actionable",
                     f"Retry-After is present ({headers_seen['retry-after']}).",
                     evidence=ev)
    elif throttled_at:
        checks.fail("retry-after", "Throttle response is actionable",
                    "The endpoint returned 429 without a Retry-After header; "
                    "clients have no guidance on when to retry.",
                    severity="Low", evidence=ev)
    else:
        checks.info("retry-after", "Throttle response is actionable",
                    "No throttle was observed, so Retry-After was not tested.",
                    evidence=ev)

    limited = [k for k in headers_seen if "remaining" in k or "limit" in k]
    if limited:
        checks.pass_("rate-headers", "Rate-limit state is advertised",
                     "Rate-limit headers are returned: "
                     + ", ".join(sorted(limited)) + ".",
                     evidence=ev)
    else:
        checks.info("rate-headers", "Rate-limit state is advertised",
                    "No RateLimit-* header family was returned.", evidence=ev)

    # Consistency: after the first 429, later requests should also be refused.
    if throttled_at:
        idx = throttled_at - 1
        after = statuses[idx:]
        allowed = [s for s in after if s not in (429, 503)]
        if allowed:
            checks.fail("throttle-consistency", "Throttle is applied consistently",
                        f"{len(allowed)} request(s) were accepted after the "
                        "first 429; the control is intermittent.",
                        severity="Medium",
                        evidence={"after_throttle": after})
        else:
            checks.pass_("throttle-consistency", "Throttle is applied consistently",
                         "Every request after the first 429 was also refused.",
                         evidence={"after_throttle": after})

    return A.build_result(MODULE, target, checks, started_utc, started_ts,
                          client)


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

