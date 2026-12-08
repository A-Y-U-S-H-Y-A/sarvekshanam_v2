#!/usr/bin/env python3
"""Host header and SSRF review.

A host header is dangerous when the application trusts it for generated links,
redirects or cache keys. The module compares a normal request with a foreign
Host and X-Forwarded-Host value, then optionally sends a URL to a configured
fetch parameter and looks for a canary only the server could have fetched.
"""

import json
import sys
import time
from urllib.parse import urlencode

import apicommon as A

MODULE = "api-host-header-check"


def reflects(resp, value):
    value = (value or "").lower()
    if not value:
        return False
    if value in (resp.text or "").lower():
        return True
    return value in (resp.header("location") or "").lower()


def run(opts):
    started_ts = time.time()
    started_utc = A.utc_now()
    target = A.norm_base(opts.get("target", ""))
    if not target:
        return {"status": "error", "error": "Missing target"}

    budget = A.Budget(A.as_int(opts.get("max_requests"), 12, 6, 24))
    client = A.client_from(opts, budget,
                           delay=float(opts.get("delay") or 0.1))
    checks = A.Checks()
    path = opts.get("path") or "/"
    foreign = opts.get("foreign_host") or "foreign.invalid"

    try:
        base = client.get(path)
        checks.info("baseline", "Baseline request",
                    f"The page returned HTTP {base.status}.",
                    evidence={"http_status": base.status})
    except A.ProbeError as e:
        checks.info("baseline", "Baseline request", f"Probe failed: {e}")
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)

    # --------------------------------------------------------- Host header
    try:
        r = client.get(path, headers={"Host": foreign})
        if reflects(r, foreign):
            checks.fail("host-reflection", "Host header is not reflected",
                        "A foreign Host value appeared in the response body or "
                        "a redirect.",
                        severity="Medium",
                        evidence={"http_status": r.status,
                                  "host": foreign,
                                  "location": r.header("location") or "",
                                  "body": A.redact_text(r.text, 160)})
        elif r.status >= 500:
            checks.info("host-reflection", "Host header is not reflected",
                        f"A foreign Host returned HTTP {r.status}; not "
                        "conclusive.",
                        evidence={"http_status": r.status})
        else:
            checks.pass_("host-reflection", "Host header is not reflected",
                         "A foreign Host value was not reflected.",
                         evidence={"http_status": r.status, "host": foreign})
    except A.ProbeError as e:
        checks.info("host-reflection", "Host header is not reflected",
                    f"Probe failed: {e}")

    # ------------------------------------------------- X-Forwarded-Host
    try:
        r = client.get(path, headers={"X-Forwarded-Host": foreign})
        if reflects(r, foreign):
            checks.fail("forwarded-host", "Forwarded host is not reflected",
                        "An X-Forwarded-Host value appeared in the response "
                        "body or a redirect.",
                        severity="Medium",
                        evidence={"http_status": r.status,
                                  "forwarded_host": foreign,
                                  "location": r.header("location") or "",
                                  "body": A.redact_text(r.text, 160)})
        elif r.status >= 500:
            checks.info("forwarded-host", "Forwarded host is not reflected",
                        f"A forwarded host returned HTTP {r.status}; not "
                        "conclusive.",
                        evidence={"http_status": r.status})
        else:
            checks.pass_("forwarded-host", "Forwarded host is not reflected",
                         "An X-Forwarded-Host value was not reflected.",
                         evidence={"http_status": r.status,
                                   "forwarded_host": foreign})
    except A.ProbeError as e:
        checks.info("forwarded-host", "Forwarded host is not reflected",
                    f"Probe failed: {e}")

    # --------------------------------------------------------------- SSRF
    param = opts.get("ssrf_param")
    ssrf_url = opts.get("ssrf_url") or "http://127.0.0.1:1/canary"
    canary = opts.get("ssrf_canary")
    if param and canary:
        sep = "&" if "?" in path else "?"
        try:
            r = client.get(path + sep + urlencode({param: ssrf_url}))
            if canary in (r.text or ""):
                checks.fail("ssrf", "Fetch parameter is restricted",
                            "The canary from the supplied URL appeared in the "
                            "response, so the server fetched an arbitrary URL.",
                            severity="High",
                            evidence={"http_status": r.status,
                                      "param": param,
                                      "body": A.redact_text(r.text, 160)})
            else:
                checks.pass_("ssrf", "Fetch parameter is restricted",
                             "The canary did not appear after the fetch probe.",
                             evidence={"http_status": r.status, "param": param})
        except A.ProbeError as e:
            checks.info("ssrf", "Fetch parameter is restricted",
                        f"Probe failed: {e}")
    else:
        checks.info("ssrf", "Fetch parameter is restricted",
                    "SSRF was not probed; set --ssrf-param and --ssrf-canary "
                    "with a controlled URL to assert it.")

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
