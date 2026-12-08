#!/usr/bin/env python3
"""Response caching review for authenticated data.

A response is cacheable unless the origin says otherwise. This module
signs in, fetches a protected resource, and inspects the caching contract:
Cache-Control, CDN-specific headers, Vary, validators, and whether a
shared cache could store identity-bound data. Error responses are checked
too, because a cacheable 404 can pin a negative result for every user.
"""

import json
import sys
import time

import apicommon as A

MODULE = "api-cache-control-check"

SHARED_CACHE_HEADERS = ("age", "x-cache", "cf-cache-status", "x-proxy-cache",
                        "x-served-by", "x-cache-hits", "akamai-cache-status",
                        "x-cdn", "surrogate-control", "cdn-cache-control")

SENSITIVE = ("name", "email", "phone", "mobile", "pan", "account", "balance",
             "amount", "address", "dob", "customer", "statement",
             "card", "iban", "ifsc", "token", "salary")


def directives(value):
    out = {}
    for part in (value or "").split(","):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            k, _, v = part.partition("=")
            out[k.strip().lower()] = v.strip().strip('"')
        else:
            out[part.lower()] = True
    return out


def cache_view(resp):
    view = {
        "http_status": resp.status,
        "cache_control": resp.header("cache-control"),
        "pragma": resp.header("pragma"),
        "expires": resp.header("expires"),
        "vary": resp.header("vary"),
        "etag": resp.header("etag"),
        "last_modified": resp.header("last-modified"),
    }
    for name in SHARED_CACHE_HEADERS:
        value = resp.header(name)
        if value:
            view[name] = value[:80]
    return view


def run(opts):
    started_ts = time.time()
    started_utc = A.utc_now()
    target = A.norm_base(opts.get("target", ""))
    if not target:
        return {"status": "error", "error": "Missing target"}

    budget = A.Budget(A.as_int(opts.get("max_requests"), 25, 6, 50))
    client = A.client_from(opts, budget)
    checks = A.Checks()
    flow = A.Flow(client, dict(opts))
    identifier = opts.get("identifier") or "test-user-0001"
    path = (opts.get("path") or "").strip()

    session = None
    if flow.issuer_path and flow.launch_path:
        _token, launch, session = flow.authenticated_launch(identifier)
        if not session:
            checks.info("auth", "Authenticated session",
                        "No session cookie was issued; caching of authenticated "
                        "responses cannot be assessed.",
                        evidence={"http_status": getattr(launch, "status", None)})
    else:
        checks.info("auth", "Authenticated session",
                    "No --issuer-path/--launch-path configured; only the "
                    "unauthenticated path will be checked.")

    if not path:
        path = "/"

    # ----------------------------------------------------- authenticated URL
    if session:
        try:
            r = client.get(path, cookies={flow.cookie: session},
                           headers={"Accept": "application/json"})
        except A.ProbeError as e:
            checks.info("authenticated-cache", "Authenticated response caching",
                        f"Probe failed: {e}")
            r = None
        if r is not None:
            view = cache_view(r)
            d = directives(view["cache_control"])
            ev = dict(view)
            public = d.get("public") is True
            has_age = any(k in view for k in ("age", "x-cache", "cf-cache-status",
                                             "akamai-cache-status", "x-cdn"))
            if "no-store" in d:
                checks.pass_("authenticated-cache",
                             "Authenticated response caching",
                             "Cache-Control includes no-store.", evidence=ev)
            elif public or (has_age and "no-store" not in d and
                            "private" not in d):
                sev = "High" if body_sensitive(r) else "Medium"
                checks.fail("authenticated-cache",
                            "Authenticated response caching",
                            "An authenticated response is marked cacheable "
                            f"(Cache-Control: {view['cache_control'] or 'absent'}"
                            f"; shared-cache headers: "
                            f"{[k for k in view if k in SHARED_CACHE_HEADERS] or 'none'}"
                            "). A shared cache may serve it to another user.",
                            severity=sev, evidence=ev)
            elif "private" in d and ("no-cache" in d or d.get("max-age", "0") == "0"):
                checks.pass_("authenticated-cache",
                             "Authenticated response caching",
                             "Cache-Control is private and requires "
                             "revalidation.", evidence=ev)
            elif not view["cache_control"]:
                checks.fail("authenticated-cache",
                            "Authenticated response caching",
                            "No Cache-Control on an authenticated response; a "
                            "cache may apply a heuristic lifetime.",
                            severity="Medium", evidence=ev)
            else:
                checks.info("authenticated-cache",
                            "Authenticated response caching",
                            f"Cache-Control is '{view['cache_control']}'; "
                            "manual review of the shared-cache chain is needed.",
                            evidence=ev)

            # ---------------------------------------------------------- Vary
            vary = (view["vary"] or "").lower()
            cacheable = "no-store" not in d and not (
                "private" in d and "no-cache" in d)
            if not cacheable:
                checks.pass_("vary", "Cache key includes the caller",
                             "The response is not stored, so Vary is not "
                             "needed.", evidence={"vary": view["vary"]})
            elif "cookie" in vary or "authorization" in vary or "*" in vary:
                checks.pass_("vary", "Cache key includes the caller",
                             f"Vary includes the caller identity ({vary}).",
                             evidence={"vary": view["vary"]})
            else:
                checks.fail("vary", "Cache key includes the caller",
                            "A cacheable response does not vary on Cookie or "
                            "Authorization, so one user's body can be served "
                            "to another.", severity="High",
                            evidence=ev)

            # ------------------------------------------------- validators
            if view["etag"] or view["last_modified"]:
                try:
                    cond = {}
                    if view["etag"]:
                        cond["If-None-Match"] = view["etag"]
                    if view["last_modified"]:
                        cond["If-Modified-Since"] = view["last_modified"]
                    rr = client.get(path, headers=cond)
                    if rr.status == 304:
                        checks.fail("validator", "Validators do not cross users",
                                    "A conditional request without a session "
                                    "returned HTTP 304, so the validator "
                                    "confirms a representation the caller "
                                    "cannot read.", severity="Medium",
                                    evidence={"etag": view["etag"],
                                              "http_status": rr.status})
                    else:
                        checks.pass_("validator",
                                     "Validators do not cross users",
                                     f"An unauthenticated conditional request "
                                     f"returned HTTP {rr.status}, not 304.",
                                     evidence={"http_status": rr.status})
                except A.ProbeError as e:
                    checks.info("validator", "Validators do not cross users",
                                f"Probe failed: {e}")
            else:
                checks.info("validator", "Validators do not cross users",
                            "No ETag or Last-Modified on the response.",
                            evidence=ev)

    # ------------------------------------------------------------- 404 page
    missing = (opts.get("missing_path") or
               "/this-path-does-not-exist-" + str(int(time.time())))
    try:
        r404 = client.get(missing, headers={"Accept": "*/*"})
        view = cache_view(r404)
        d = directives(view["cache_control"])
        hdrs = [k for k in view if k in SHARED_CACHE_HEADERS]
        ev = dict(view)
        if "no-store" in d or d.get("max-age") == "0" or \
                "no-cache" in d or "private" in d:
            checks.pass_("error-cache", "Error responses are not cached",
                         "The 404 response is not cacheable.", evidence=ev)
        elif view["cache_control"] or hdrs:
            checks.fail("error-cache", "Error responses are not cached",
                        "The 404 response carries a cacheable policy "
                        f"(Cache-Control: {view['cache_control'] or 'absent'}; "
                        f"shared-cache headers: {hdrs or 'none'}).",
                        severity="Low", evidence=ev)
        else:
            checks.info("error-cache", "Error responses are not cached",
                        "No explicit caching policy on the 404 response; most "
                        "CDNs will not store it by default.", evidence=ev)
    except A.ProbeError as e:
        checks.info("error-cache", "Error responses are not cached",
                    f"Probe failed: {e}")

    return A.build_result(MODULE, target, checks, started_utc, started_ts,
                          client)


def body_sensitive(resp):
    if isinstance(resp.json, dict):
        keys = [k.lower() for k in resp.json if isinstance(k, str)]
    elif isinstance(resp.json, list) and resp.json and isinstance(resp.json[0], dict):
        keys = [k.lower() for k in resp.json[0]]
    else:
        return False
    return any(any(s in k for s in SENSITIVE) for k in keys)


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

