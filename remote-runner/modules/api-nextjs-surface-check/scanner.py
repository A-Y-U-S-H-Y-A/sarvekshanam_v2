#!/usr/bin/env python3
"""Next.js surface review.

Checks the build artefacts that are often left reachable, source maps, the
framework data route, the middleware-bypass header, the server-action surface
and the server-rendered payload. The module is framework-aware but the paths
and sensitive field names are parameters, so it does not encode a client.
"""

import json
import re
import sys
import time

import apicommon as A

MODULE = "api-nextjs-surface-check"

DEFAULT_SENSITIVE = ("account", "balance", "email", "phone", "pan",
                     "address", "dob", "customername", "customer_name",
                     "cardnumber", "card_number")
MANIFEST_SIGNS = ('"buildid"', '"pages"', '"files"', "webpack",
                  "static/chunks", "<title>index of", "middleware-manifest")
MAP_SIGNS = ('"sources"', '"mappings"', '"sourcescontent"')
NEXT_DATA_RE = re.compile(
    r'<script[^>]*id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
    re.I | re.S)
BUILD_ID_RE = re.compile(r'"buildId"\s*:\s*"([^"]{1,200})"')


def sensitive_keys(raw):
    if not raw:
        return set(DEFAULT_SENSITIVE)
    return {k.strip().lower() for k in raw.split(",") if k.strip()}


def payload_has_sensitive(body, keys):
    low = (body or "").lower()
    hits = []
    for key in keys:
        if re.search(r'["\']' + re.escape(key) + r'["\']\s*:', low):
            hits.append(key)
    return hits


def next_data(body):
    m = NEXT_DATA_RE.search(body or "")
    if not m:
        return None
    try:
        obj = json.loads(m.group(1))
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def run(opts):
    started_ts = time.time()
    started_utc = A.utc_now()
    target = A.norm_base(opts.get("target", ""))
    if not target:
        return {"status": "error", "error": "Missing target"}

    budget = A.Budget(A.as_int(opts.get("max_requests"), 20, 10, 40))
    client = A.client_from(opts, budget,
                           delay=float(opts.get("delay") or 0.1))
    checks = A.Checks()
    path = opts.get("path") or "/"
    protected = opts.get("protected_path") or "/protected"
    keys = sensitive_keys(opts.get("sensitive_keys"))

    try:
        page = client.get(path)
    except A.ProbeError as e:
        checks.info("baseline", "Rendered page", f"Probe failed: {e}")
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)
    checks.info("baseline", "Rendered page",
                f"The page returned HTTP {page.status}.",
                evidence={"http_status": page.status,
                          "content_type": page.header("content-type")})

    # ----------------------------------------------------- build artefacts
    artifacts = ["/_next/static/", "/_next/server/",
                 "/_next/static/development/_buildManifest.js",
                 "/_next/static/chunks/"]
    exposed = []
    ambiguous = []
    for p in artifacts:
        try:
            r = client.get(p)
        except A.ProbeError:
            continue
        if r.status == 200:
            body = (r.text or "").lower()
            if any(sign in body for sign in MANIFEST_SIGNS):
                exposed.append({"path": p, "http_status": r.status,
                                "body": A.redact_text(r.text, 120)})
            elif body.strip():
                ambiguous.append({"path": p, "http_status": r.status})
    if exposed:
        checks.fail("build-artifacts", "Build artefacts are not exposed",
                    "A framework build directory or manifest is reachable.",
                    severity="Medium", evidence={"paths": exposed})
    elif ambiguous:
        checks.info("build-artifacts", "Build artefacts are not exposed",
                    "A framework path returned content without a manifest "
                    "signature; review the listed paths.",
                    evidence={"paths": ambiguous})
    else:
        checks.pass_("build-artifacts", "Build artefacts are not exposed",
                     "Framework build paths were not served.",
                     evidence={"probed": artifacts})

    # ---------------------------------------------------------- source maps
    maps = ["/_next/static/chunks/main.js.map",
            "/_next/static/chunks/pages/_app.js.map"]
    exposed_maps = []
    for p in maps:
        try:
            r = client.get(p)
        except A.ProbeError:
            continue
        if r.status == 200 and any(sign in (r.text or "").lower()
                                   for sign in MAP_SIGNS):
            exposed_maps.append({"path": p, "http_status": r.status})
    if exposed_maps:
        checks.fail("source-maps", "Source maps are not exposed",
                    "A JavaScript source map is publicly readable.",
                    severity="Low", evidence={"paths": exposed_maps})
    else:
        checks.pass_("source-maps", "Source maps are not exposed",
                     "No source map was readable at the probed paths.",
                     evidence={"probed": maps})

    # ------------------------------------------------------ middleware bypass
    try:
        base = client.get(protected)
        bypass = client.get(protected, headers={
            "x-middleware-subrequest":
                "middleware:middleware:middleware:middleware:middleware"})
        if base.status in (401, 403) and bypass.status < 400:
            checks.fail("middleware-bypass", "Middleware cannot be bypassed",
                        "A crafted middleware-subrequest header changed a "
                        "denied request into an allowed one.",
                        severity="Critical",
                        evidence={"baseline_status": base.status,
                                  "bypass_status": bypass.status,
                                  "path": protected})
        elif base.status in (401, 403):
            checks.pass_("middleware-bypass", "Middleware cannot be bypassed",
                         "The protected path stayed denied with the bypass "
                         "header.",
                         evidence={"baseline_status": base.status,
                                   "bypass_status": bypass.status,
                                   "path": protected})
        else:
            checks.info("middleware-bypass", "Middleware cannot be bypassed",
                        "The baseline request was not denied, so a bypass "
                        "cannot be demonstrated.",
                        evidence={"baseline_status": base.status,
                                  "path": protected})
    except A.ProbeError as e:
        checks.info("middleware-bypass", "Middleware cannot be bypassed",
                    f"Probe failed: {e}")

    # ----------------------------------------------------------- SSR payload
    data = next_data(page.text)
    build_id = ""
    if isinstance(data, dict):
        build_id = str(data.get("buildId") or "")
    if not build_id:
        m = BUILD_ID_RE.search(page.text or "")
        if m:
            build_id = m.group(1)
    has_payload = bool(data) or "self.__next_f" in (page.text or "")
    hits = payload_has_sensitive(page.text, keys) if has_payload else []
    if hits:
        checks.fail("ssr-payload", "SSR payload is minimised",
                    "The server-rendered payload contains sensitive field "
                    f"names: {', '.join(sorted(hits))}.",
                    severity="High",
                    evidence={"keys": sorted(hits),
                              "http_status": page.status})
    elif has_payload:
        checks.pass_("ssr-payload", "SSR payload is minimised",
                     "A server-rendered payload is present but no configured "
                     "sensitive field name was found.",
                     evidence={"keys": sorted(keys),
                               "http_status": page.status})
    else:
        checks.pass_("ssr-payload", "SSR payload is minimised",
                     "No framework payload was found in the rendered page.",
                     evidence={"http_status": page.status})

    # -------------------------------------------------------- data route
    if build_id:
        page_name = path.strip("/") or "index"
        data_path = f"/_next/data/{build_id}/{page_name}.json"
        try:
            r = client.get(data_path)
            if r.status < 400 and r.text.strip() not in ("", "{}"):
                route_hits = payload_has_sensitive(r.text, keys)
                if route_hits:
                    checks.fail("next-data", "Data route is protected",
                                "The framework data route returned sensitive "
                                "fields.",
                                severity="High",
                                evidence={"path": data_path,
                                          "http_status": r.status,
                                          "keys": sorted(route_hits)})
                else:
                    checks.fail("next-data", "Data route is protected",
                                "The framework data route is readable.",
                                severity="Medium",
                                evidence={"path": data_path,
                                          "http_status": r.status,
                                          "body": A.redact_text(r.text, 120)})
            elif r.status in (401, 403, 404):
                checks.pass_("next-data", "Data route is protected",
                             f"The framework data route returned HTTP "
                             f"{r.status}.",
                             evidence={"path": data_path,
                                       "http_status": r.status})
            else:
                checks.info("next-data", "Data route is protected",
                            f"The data route returned HTTP {r.status}; not "
                            "conclusive.",
                            evidence={"path": data_path,
                                      "http_status": r.status})
        except A.ProbeError as e:
            checks.info("next-data", "Data route is protected",
                        f"Probe failed: {e}")
    else:
        checks.info("next-data", "Data route is protected",
                    "No build identifier was found; the data route was not "
                    "probed.")

    # ------------------------------------------------------ server actions
    try:
        r = client.post(path, json_body=[], headers={
            "Next-Action": "0000000000000000000000000000000000000000"})
        if r.status == 200:
            checks.fail("server-actions", "Server actions are not exposed",
                        "A POST with an arbitrary Next-Action header returned "
                        "HTTP 200.",
                        severity="High",
                        evidence={"http_status": r.status,
                                  "body": A.redact_text(r.text, 140)})
        elif r.status >= 500:
            checks.info("server-actions", "Server actions are not exposed",
                        f"A bogus action returned HTTP {r.status}; the action "
                        "surface may exist but was not proven.",
                        evidence={"http_status": r.status})
        else:
            checks.pass_("server-actions", "Server actions are not exposed",
                         f"A bogus action returned HTTP {r.status}.",
                         evidence={"http_status": r.status})
    except A.ProbeError as e:
        checks.info("server-actions", "Server actions are not exposed",
                    f"Probe failed: {e}")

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
