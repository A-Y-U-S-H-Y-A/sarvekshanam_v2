#!/usr/bin/env python3
"""Principal-enumeration review.

Compares the response to a known principal with the response to an
unknown one at the same endpoint: status, body shape, error text and
timing. A service that answers differently tells an attacker which
identifiers are real before any credential is presented. The module is
bounded to a handful of requests and masks both identifiers in evidence.
"""

import json
import statistics
import sys
import time
import uuid

import apicommon as A

MODULE = "api-identifier-enumeration-check"

MESSAGE_KEYS = ("message", "error", "detail", "reason", "description",
                "title", "msg")


def message_of(resp):
    if isinstance(resp.json, dict):
        if A.find_token(resp.json)[0]:
            return ""
        for k in resp.json:
            if str(k).lower() in MESSAGE_KEYS and isinstance(resp.json[k], str):
                return resp.json[k]
    return (resp.text or "")[:200]


def shape_of(resp):
    if isinstance(resp.json, dict):
        return "json-keys:" + ",".join(sorted(str(k) for k in resp.json))[:200]
    if isinstance(resp.json, list):
        return "json-list"
    return "text"


def run(opts):
    started_ts = time.time()
    started_utc = A.utc_now()
    target = A.norm_base(opts.get("target", ""))
    if not target:
        return {"status": "error", "error": "Missing target"}

    budget = A.Budget(A.as_int(opts.get("max_requests"), 24, 6, 40))
    client = A.client_from(opts, budget, delay=float(opts.get("delay") or 0.05))
    checks = A.Checks()
    flow = A.Flow(client, dict(opts))

    known = opts.get("known_identifier") or ""
    unknown = opts.get("unknown_identifier") or \
        "absent-" + uuid.uuid4().hex[:10]
    samples = A.as_int(opts.get("samples"), 5, 3, 10)

    if not flow.issuer_path or not known:
        checks.info("config", "Enumeration probe",
                    "Both --issuer-path and --known-identifier are required.")
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)

    def probe(identifier):
        started = time.time()
        token, r = flow.mint(identifier)
        body = getattr(r, "text", "") if r is not None else ""
        if token:
            body = body.replace(token, "<token>")
        return {
            "elapsed": round(time.time() - started, 3),
            "status": getattr(r, "status", None),
            "location": getattr(r, "header", lambda *_: "")("location")
            if r is not None else "",
            "message": message_of(r) if r is not None else "",
            "shape": shape_of(r) if r is not None else "",
            "body": body,
            "token": token,
        }

    try:
        known_runs = [probe(known) for _ in range(samples)]
        unknown_runs = [probe(unknown) for _ in range(samples)]
    except A.ProbeError as e:
        checks.info("baseline", "Enumeration probe", f"Probe failed: {e}")
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)

    k, u = known_runs[-1], unknown_runs[-1]
    k_times = [x["elapsed"] for x in known_runs]
    u_times = [x["elapsed"] for x in unknown_runs]
    k_med, u_med = statistics.median(k_times), statistics.median(u_times)
    ev = {
        "known": {"status": k["status"], "shape": k["shape"],
                  "message": A.redact_text(k["message"], 120),
                  "median_s": round(k_med, 3)},
        "unknown": {"status": u["status"], "shape": u["shape"],
                    "message": A.redact_text(u["message"], 120),
                    "median_s": round(u_med, 3)},
    }

    # ---------------------------------------------------------- status/shape
    same_status = k["status"] == u["status"]
    same_shape = k["shape"] == u["shape"]
    sim = A.body_similarity(k["body"], u["body"])
    if same_status and same_shape and sim >= 0.85:
        checks.pass_("response-oracle", "Response does not reveal existence",
                     f"Both identifiers returned HTTP {k['status']} with the "
                     f"same body shape (similarity {sim:.2f}).", evidence=ev)
    elif same_status and same_shape and sim >= 0.6:
        checks.info("response-oracle", "Response does not reveal existence",
                    f"Same status and shape but body similarity is only "
                    f"{sim:.2f}; compare the messages manually.", evidence=ev)
    else:
        checks.fail("response-oracle", "Response does not reveal existence",
                    "Known and unknown identifiers produced different "
                    f"responses (HTTP {k['status']} vs {u['status']}, "
                    f"similarity {sim:.2f}).", severity="Medium", evidence=ev)

    # --------------------------------------------------------------- message
    km = A.redact_text(k["message"], 200).lower()
    um = A.redact_text(u["message"], 200).lower()
    if km != um:
        checks.fail("message-oracle", "Error text is identical",
                    "The response text differs between a known and an unknown "
                    "identifier.", severity="Medium",
                    evidence={"known": km[:120], "unknown": um[:120]})
    else:
        checks.pass_("message-oracle", "Error text is identical",
                     "Both identifiers produced the same response text.",
                     evidence={"known": km[:120], "unknown": um[:120]})

    # ---------------------------------------------------------------- timing
    delta = abs(k_med - u_med)
    spread = max(k_times + u_times) - min(k_times + u_times)
    if delta >= 0.3 and delta > spread * 0.5:
        checks.fail("timing-oracle", "Response time does not reveal existence",
                    f"Median time differs by {delta:.2f}s between a known "
                    f"({k_med:.2f}s) and an unknown ({u_med:.2f}s) identifier.",
                    severity="Low",
                    evidence={"known_times": k_times,
                              "unknown_times": u_times})
    else:
        checks.pass_("timing-oracle", "Response time does not reveal existence",
                     f"Median times differ by only {delta:.2f}s "
                     f"(known {k_med:.2f}s, unknown {u_med:.2f}s).",
                     evidence={"known_times": k_times,
                               "unknown_times": u_times})

    # -------------------------------------------------------- token issuance
    if k["token"] and not u["token"]:
        checks.fail("token-oracle", "Tokens are only issued for real principals",
                    "A token was issued for the known identifier but not for "
                    "the unknown one, which confirms existence.",
                    severity="Medium",
                    evidence={"known_token": A.mask(k["token"])})
    elif k["token"] and u["token"]:
        checks.info("token-oracle", "Tokens are only issued for real principals",
                    "A token was issued for both identifiers; existence is not "
                    "revealed at this step.",
                    evidence={"known_token": A.mask(k["token"]),
                              "unknown_token": A.mask(u["token"])})
    else:
        checks.info("token-oracle", "Tokens are only issued for real principals",
                    "No token was issued for the known identifier; check the "
                    "issuer configuration.")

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

