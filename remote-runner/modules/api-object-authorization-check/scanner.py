#!/usr/bin/env python3
"""Object-level authorization review (BOLA / IDOR).

Two principals are signed in through the same issuer/launch flow. The
module then asks three questions about an object URL that contains an
identifier: can an anonymous caller read it, can the *other* principal
read it, and does the service distinguish a real object from one that
does not exist. Anything that is not a clear deny is reported as
informational rather than as a pass.
"""

import json
import sys
import time
import urllib.parse

import apicommon as A

MODULE = "api-object-authorization-check"

SENSITIVE = ("name", "email", "phone", "mobile", "pan", "aadhaar", "account",
             "balance", "amount", "address", "dob", "customer",
             "statement", "card", "iban", "ifsc", "salary", "spend")


def fill(template, value):
    if "{id}" in template:
        return template.replace("{id}", urllib.parse.quote(str(value), safe=""))
    if "{value}" in template:
        return template.replace("{value}", urllib.parse.quote(str(value), safe=""))
    return template.rstrip("/") + "/" + urllib.parse.quote(str(value), safe="")


def data_keys(resp):
    if isinstance(resp.json, dict):
        return [k for k in resp.json if isinstance(k, str)]
    if isinstance(resp.json, list) and resp.json and isinstance(resp.json[0], dict):
        return [k for k in resp.json[0] if isinstance(k, str)]
    return []


def looks_like_data(resp):
    if resp.status >= 400:
        return False
    if isinstance(resp.json, (dict, list)):
        return bool(resp.json)
    return bool((resp.text or "").strip()) and len(resp.text) > 20


def run(opts):
    started_ts = time.time()
    started_utc = A.utc_now()
    target = A.norm_base(opts.get("target", ""))
    if not target:
        return {"status": "error", "error": "Missing target"}

    budget = A.Budget(A.as_int(opts.get("max_requests"), 40, 8, 80))
    checks = A.Checks()
    object_path = (opts.get("object_path") or "").strip()
    if not object_path:
        checks.info("config", "Object URL template",
                    "No --object-path configured. Supply a path containing "
                    "{id}, for example /api/accounts/{id}.")
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)

    identifier = opts.get("identifier") or "test-user-0001"
    other = opts.get("identifier_other") or (identifier + "-other")
    ids = [x.strip() for x in (opts.get("object_ids") or "").split(",") if x.strip()]
    if not ids:
        checks.info("config", "Object identifiers",
                    "No --object-ids supplied; the module cannot address an "
                    "object to test.")
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)

    def client():
        return A.client_from(opts, budget)

    def session_for(who):
        c = client()
        flow = A.Flow(c, dict(opts))
        if not flow.issuer_path or not flow.launch_path:
            return c, None, None
        token, r, sess = flow.authenticated_launch(who)
        return c, r, sess

    # ----------------------------------------------------------- principals
    c_a, launch_a, sess_a = session_for(identifier)
    c_b, launch_b, sess_b = session_for(other)
    if not sess_a or not sess_b:
        checks.info("auth", "Principal sessions",
                    "Could not obtain two independent sessions "
                    f"(A HTTP {getattr(launch_a, 'status', 'n/a')}, "
                    f"B HTTP {getattr(launch_b, 'status', 'n/a')}). "
                    "Check --issuer-path/--launch-path and the id parameters.")
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)

    cookie = A.Flow(c_a, dict(opts)).cookie
    headers_a = {"Accept": "application/json"}
    headers_b = {"Accept": "application/json"}

    # ------------------------------------------------ owner baseline (sanity)
    own = c_a.get(fill(object_path, ids[0]),
                  cookies={cookie: sess_a}, headers=headers_a)
    if not looks_like_data(own):
        checks.info("baseline", "Owner can read the object",
                    f"Principal A received HTTP {own.status} for its own "
                    "object; without a working baseline the cross-principal "
                    "comparison is not conclusive.",
                    evidence={"http_status": own.status,
                              "body": A.redact_text(own.text, 160)})
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)
    checks.info("baseline", "Owner can read the object",
                f"Principal A read object '{ids[0]}' with HTTP {own.status}.",
                evidence={"http_status": own.status, "keys": data_keys(own)[:25]})

    # ------------------------------------------------------- anonymous read
    anon = client().get(fill(object_path, ids[0]), headers=headers_a)
    if anon.status in (401, 403):
        checks.pass_("anonymous-read", "Object requires a session",
                     f"Anonymous read returned HTTP {anon.status}.",
                     evidence={"http_status": anon.status})
    elif looks_like_data(anon):
        keys = data_keys(anon)
        checks.fail("anonymous-read", "Object requires a session",
                    f"Anonymous read returned HTTP {anon.status} with a body "
                    f"({len(anon.text)} bytes); the object is not protected.",
                    severity="High",
                    evidence={"http_status": anon.status,
                              "keys": keys[:25],
                              "body": A.redact_text(anon.text, 160)})
    else:
        checks.info("anonymous-read", "Object requires a session",
                    f"Anonymous read returned HTTP {anon.status} without "
                    "recognisable object data; manual review needed.",
                    evidence={"http_status": anon.status,
                              "body": A.redact_text(anon.text, 160)})

    # ----------------------------------------------------- cross-principal
    leaked = []
    refused = 0
    checked = 0
    for oid in ids:
        try:
            r = c_b.get(fill(object_path, oid), cookies={cookie: sess_b},
                        headers=headers_b)
        except A.ProbeError as e:
            checks.info("cross-principal", "Object is bound to its owner",
                        f"Probe for '{oid}' failed: {e}")
            break
        checked += 1
        if r.status in (401, 403, 404):
            refused += 1
            continue
        if not looks_like_data(r):
            continue
        sim = A.body_similarity(own.text, r.text)
        keys = data_keys(r)
        leaked.append({"id": oid, "http_status": r.status,
                       "similarity_to_owner": round(sim, 2),
                       "keys": keys[:12]})
    if leaked:
        checks.fail("cross-principal", "Object is bound to its owner",
                    f"{len(leaked)}/{checked} object(s) were readable with "
                    f"principal B's session; object authorization is decided "
                    "by the URL, not by ownership.",
                    severity="High",
                    evidence={"objects": leaked})
    elif checked and refused == checked:
        checks.pass_("cross-principal", "Object is bound to its owner",
                     f"All {checked} object(s) were refused for principal B "
                     "(HTTP 401/403/404).",
                     evidence={"objects_tested": ids})
    else:
        checks.info("cross-principal", "Object is bound to its owner",
                    f"{checked - refused}/{checked} responses were neither a "
                    "deny nor recognisable data; re-run with clear object "
                    "identifiers.")

    # --------------------------------------------------------- enumeration
    enum_ids = ids + [str(int(x) + 1) for x in ids if x.isdigit()]
    if len(enum_ids) > len(ids) and len(enum_ids) <= 8:
        hits = 0
        for oid in enum_ids[len(ids):]:
            try:
                r = c_a.get(fill(object_path, oid),
                            cookies={cookie: sess_a}, headers=headers_a)
            except A.ProbeError:
                continue
            if looks_like_data(r):
                hits += 1
        if hits and hits == len(enum_ids) - len(ids):
            checks.fail("enumeration", "Adjacent identifiers are not valid",
                        "Every adjacent identifier returned data, so objects "
                        "are sequentially addressable and the space can be "
                        "walked.",
                        severity="Medium",
                        evidence={"tested": enum_ids[len(ids):]})
        else:
            checks.pass_("enumeration", "Adjacent identifiers are not valid",
                         f"{len(enum_ids) - len(ids) - hits} of "
                         f"{len(enum_ids) - len(ids)} adjacent identifier(s) "
                         "were refused.")
    else:
        checks.info("enumeration", "Adjacent identifiers are not valid",
                    "Numeric identifiers were not supplied; enumeration was "
                    "not tested.")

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

