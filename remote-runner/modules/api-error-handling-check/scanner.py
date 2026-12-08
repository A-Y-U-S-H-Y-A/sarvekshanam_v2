#!/usr/bin/env python3
"""Error-handling and method-hygiene review.

Feeds the service a small set of malformed requests and reads the reply:
does a bad body produce a generic 4xx, or a stack trace, a framework
banner or an internal path? Also checks that unknown paths are 404 rather
than a soft 200, that an unsupported method is 405, and that TRACE is not
enabled. Each probe is reported separately so a clean service produces a
full set of PASS rows.
"""

import json
import sys
import time

import apicommon as A

MODULE = "api-error-handling-check"

STACK_MARKERS = (
    "traceback (most recent call last)", "system.nullreferenceexception",
    "system.invalidoperationexception", "typeerror:", "referenceerror:",
    "newtonsoft.json", "sqlexception",
    "sqlstate", "ora-0", "pg::", "mysqli_", "sequelize", "node_modules",
    "webpack://", "at java.", "at sun.", "at org.springframework",
    "express.js", "django.core", "laravel", "stack trace", "stacktrace",
    "unhandled promise rejection", "rsc payload", "__next_error__",
    "application error: a client-side exception",
)

PATH_MARKERS = ("c:\\\\", "/var/www", "/var/app", "/home/", "/usr/local/",
                "/opt/app", "\\\\app\\\\", "/srv/", "site-packages")

GENERIC_ENVELOPE = ("error", "message", "detail", "code", "status",
                    "correlationid", "traceid", "requestid", "title")


def leaks(text):
    low = (text or "").lower()
    stacks = [m for m in STACK_MARKERS if m in low]
    paths = [m for m in PATH_MARKERS if m in low]
    return stacks, paths


def run(opts):
    started_ts = time.time()
    started_utc = A.utc_now()
    target = A.norm_base(opts.get("target", ""))
    if not target:
        return {"status": "error", "error": "Missing target"}

    budget = A.Budget(A.as_int(opts.get("max_requests"), 20, 6, 40))
    client = A.client_from(opts, budget)
    checks = A.Checks()
    path = (opts.get("path") or "/").strip()

    observed_stacks = []
    observed_paths = []
    probes = []

    def record(name, r, expect):
        stacks, paths = leaks(r.text)
        observed_stacks.extend(stacks)
        observed_paths.extend(paths)
        probes.append({"probe": name, "http_status": r.status,
                       "expected": expect,
                       "stack_markers": stacks,
                       "path_markers": paths})

    # ------------------------------------------------------ malformed JSON
    try:
        r = client.post(path, data='{"broken": ',
                        headers={"Content-Type": "application/json"})
        record("malformed-json", r, "4xx")
        if r.status >= 500 or leaks(r.text)[0]:
            checks.fail("malformed-json", "Malformed JSON is rejected cleanly",
                        f"A truncated JSON body produced HTTP {r.status}"
                        + (f" and a stack marker ({', '.join(leaks(r.text)[0])})"
                           if leaks(r.text)[0] else "")
                        + ".", severity="Medium",
                        evidence={"http_status": r.status,
                                  "body": A.redact_text(r.text, 200)})
        elif 400 <= r.status < 500:
            checks.pass_("malformed-json", "Malformed JSON is rejected cleanly",
                         f"Malformed JSON returned HTTP {r.status}.",
                         evidence={"http_status": r.status,
                                   "body": A.redact_text(r.text, 160)})
        else:
            checks.info("malformed-json", "Malformed JSON is rejected cleanly",
                        f"Malformed JSON returned HTTP {r.status}; the path "
                        "may not parse a body.", evidence={"http_status": r.status})
    except A.ProbeError as e:
        checks.info("malformed-json", "Malformed JSON is rejected cleanly",
                    f"Probe failed: {e}")

    # --------------------------------------------------- wrong content type
    try:
        r = client.post(path, data="a=b",
                        headers={"Content-Type": "text/plain"})
        record("wrong-content-type", r, "4xx")
        if r.status >= 500:
            checks.fail("wrong-content-type", "Unexpected media type is rejected",
                        f"A text/plain body produced HTTP {r.status}.",
                        severity="Low", evidence={"http_status": r.status})
        elif 400 <= r.status < 500:
            checks.pass_("wrong-content-type", "Unexpected media type is rejected",
                         f"An unexpected Content-Type returned HTTP {r.status}.",
                         evidence={"http_status": r.status})
        else:
            checks.info("wrong-content-type", "Unexpected media type is rejected",
                        f"An unexpected Content-Type returned HTTP {r.status}.",
                        evidence={"http_status": r.status})
    except A.ProbeError as e:
        checks.info("wrong-content-type", "Unexpected media type is rejected",
                    f"Probe failed: {e}")

    # -------------------------------------------------------- unknown path
    missing = opts.get("missing_path") or \
        "/no-such-" + str(int(time.time())) + "/endpoint"
    try:
        r = client.get(missing)
        record("unknown-path", r, "404")
        soft = 200 <= r.status < 300
        if r.status == 404:
            checks.pass_("unknown-path", "Unknown paths return 404",
                         "An unknown path returned HTTP 404.",
                         evidence={"http_status": r.status})
        elif soft:
            checks.fail("unknown-path", "Unknown paths return 404",
                        "An unknown path returned HTTP 2xx (soft 404), so "
                        "routing and caching treat it as a real page.",
                        severity="Low",
                        evidence={"http_status": r.status,
                                  "body": A.redact_text(r.text, 160)})
        elif r.status >= 500:
            checks.fail("unknown-path", "Unknown paths return 404",
                        f"An unknown path produced HTTP {r.status}.",
                        severity="Medium",
                        evidence={"http_status": r.status,
                                  "body": A.redact_text(r.text, 200)})
        else:
            checks.info("unknown-path", "Unknown paths return 404",
                        f"An unknown path returned HTTP {r.status}.",
                        evidence={"http_status": r.status})
    except A.ProbeError as e:
        checks.info("unknown-path", "Unknown paths return 404",
                    f"Probe failed: {e}")

    # --------------------------------------------------- unsupported method
    try:
        r = client.request("PATCH", path, data="{}",
                           headers={"Content-Type": "application/json"})
        record("unsupported-method", r, "405/4xx")
        if r.status == 405:
            checks.pass_("unsupported-method",
                         "Unsupported methods are refused",
                         "PATCH on the endpoint returned HTTP 405.",
                         evidence={"http_status": r.status,
                                   "allow": r.header("allow")})
        elif r.status >= 500:
            checks.fail("unsupported-method", "Unsupported methods are refused",
                        f"PATCH returned HTTP {r.status}.",
                        severity="Low", evidence={"http_status": r.status})
        elif 400 <= r.status < 500:
            checks.pass_("unsupported-method", "Unsupported methods are refused",
                         f"PATCH returned HTTP {r.status}.",
                         evidence={"http_status": r.status})
        else:
            checks.info("unsupported-method", "Unsupported methods are refused",
                        f"PATCH returned HTTP {r.status}; confirm whether the "
                        "method is meant to be supported.",
                        evidence={"http_status": r.status})
    except A.ProbeError as e:
        checks.info("unsupported-method", "Unsupported methods are refused",
                    f"Probe failed: {e}")

    # --------------------------------------------------------------- TRACE
    try:
        r = client.request("TRACE", path)
        record("trace-method", r, "405/501")
        if r.status == 200 and "message/http" in (r.header("content-type") or "").lower():
            checks.fail("trace-method", "TRACE is disabled",
                        "TRACE returned the request back to the caller "
                        "(HTTP 200, message/http).", severity="Low",
                        evidence={"http_status": r.status})
        elif r.status in (405, 501, 403, 404):
            checks.pass_("trace-method", "TRACE is disabled",
                         f"TRACE returned HTTP {r.status}.",
                         evidence={"http_status": r.status})
        else:
            checks.info("trace-method", "TRACE is disabled",
                        f"TRACE returned HTTP {r.status}; manual review needed.",
                        evidence={"http_status": r.status})
    except A.ProbeError as e:
        checks.info("trace-method", "TRACE is disabled", f"Probe failed: {e}")

    # ------------------------------------------------------- aggregate leak
    if observed_stacks or observed_paths:
        checks.fail("verbose-error", "Errors do not leak internals",
                    "Error responses contained stack or path markers: "
                    + ", ".join(sorted(set(observed_stacks + observed_paths))[:8])
                    + ".", severity="Medium",
                    evidence={"stack": sorted(set(observed_stacks)),
                              "paths": sorted(set(observed_paths)),
                              "probes": probes[:6]})
    else:
        checks.pass_("verbose-error", "Errors do not leak internals",
                     f"{len(probes)} malformed request(s) produced no stack "
                     "trace, framework banner or internal path.",
                     evidence={"probes": probes[:6]})

    # ------------------------------------------------------ error envelope
    try:
        r = client.get(missing, headers={"Accept": "application/json"})
        keys = [k for k in (r.json or {}) if isinstance(k, str)] \
            if isinstance(r.json, dict) else []
        if keys and any(k.lower() in GENERIC_ENVELOPE for k in keys):
            checks.pass_("error-schema", "Errors use a stable envelope",
                         "The 404 body is a JSON object with a generic key "
                         f"({', '.join(keys[:6])}).",
                         evidence={"keys": keys[:10]})
        elif keys:
            checks.info("error-schema", "Errors use a stable envelope",
                        f"The 404 body is JSON but has no generic key "
                        f"({', '.join(keys[:6])}).",
                        evidence={"keys": keys[:10]})
        else:
            checks.info("error-schema", "Errors use a stable envelope",
                        "The 404 body is not a JSON object; envelope not "
                        "assessed.", evidence={"http_status": r.status})
    except A.ProbeError as e:
        checks.info("error-schema", "Errors use a stable envelope",
                    f"Probe failed: {e}")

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

