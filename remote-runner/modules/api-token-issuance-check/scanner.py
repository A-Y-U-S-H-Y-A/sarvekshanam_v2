#!/usr/bin/env python3
"""Token issuance review.

Looks at the endpoint that mints a one-time token for a principal and
answers four questions: does it require a caller identity, is the token
unpredictable, is it unique per mint, and does it validate the principal
identifier it is given. Every check is outcome-based, so the same module
is equally useful on an issuer that is intentionally public (mark it with
--allow-public-issuer and the finding becomes informational).
"""

import json
import sys
import time

import apicommon as A

MODULE = "api-token-issuance-check"

BAD_IDENTIFIERS = [
    ("space", "test user"),
    ("dot", "test.user"),
    ("overlong", "a" * 200),
    ("quote", "test'user"),
]


def run(opts):
    started_ts = time.time()
    started_utc = A.utc_now()
    target = A.norm_base(opts.get("target", ""))
    if not target:
        return {"status": "error", "error": "Missing target"}

    budget = A.Budget(A.as_int(opts.get("max_requests"), 40, 5, 80))
    client = A.client_from(opts, budget, delay=float(opts.get("delay") or 0.15))
    checks = A.Checks()
    cfg = dict(opts)
    flow = A.Flow(client, cfg)
    bare = A.Flow(A.client_from(opts, budget, delay=0.0, with_headers=False), cfg)

    if not flow.issuer_path:
        checks.info("token-issuer", "Token issuance endpoint",
                    "No --issuer-path configured; the module needs the path "
                    "that mints the token.")
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              client)

    identifier = opts.get("identifier") or "test-user-0001"
    alt = opts.get("identifier_alt") or (identifier + "-alt")
    allow_public = A.as_bool(opts.get("allow_public_issuer"))
    max_tokens = A.as_int(opts.get("max_tokens"), 5, 2, 8)

    # ---------------------------------------------------------- first mint
    token, resp = bare.mint(identifier)
    unauth_token = token
    if resp is None:
        checks.info("token-issuer", "Token issuance endpoint",
                    "Request could not be completed.")
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              client)

    if not token:
        if resp.status in (401, 403, 407, 419) or resp.status in (301, 302, 303, 307):
            checks.pass_("unauth-mint", "Issuer requires a caller identity",
                         f"Unauthenticated mint was refused with HTTP "
                         f"{resp.status}; no token was issued.",
                         evidence={"http_status": resp.status})
            # Retry with the configured headers (API key / signed request).
            token, resp = flow.mint(identifier)
            if not token:
                checks.info("token-issuer", "Token issuance endpoint",
                            "The unauthenticated mint was refused, but no "
                            "token was issued with the configured --headers "
                            f"(HTTP {resp.status if resp else 'n/a'}). Check "
                            "--token-field, --body-format and the credential.",
                            evidence={"http_status": getattr(resp, "status", None)})
                return A.build_result(MODULE, target, checks, started_utc,
                                      started_ts, client)
        else:
            checks.info("token-issuer", "Token issuance endpoint",
                        f"HTTP {resp.status} without a recognisable token in "
                        "the response; check --token-field or --body-format.",
                        evidence={"http_status": resp.status,
                                  "body": A.redact_text(resp.text)})
            return A.build_result(MODULE, target, checks, started_utc,
                                  started_ts, client)

    if unauth_token:
        if allow_public:
            checks.info("unauth-mint", "Unauthenticated token issuance",
                        "The issuer mints without caller authentication; "
                        "recorded as expected for this deployment.",
                        evidence={"http_status": resp.status,
                                  "token": A.mask(unauth_token)})
        else:
            checks.fail("unauth-mint", "Unauthenticated token issuance",
                        "A token was issued with no caller authentication, API "
                        "key, signed request or session. Anyone who can reach "
                        "the issuer can mint for any principal.",
                        severity="High",
                        evidence={"http_status": resp.status,
                                  "token": A.mask(unauth_token)})

    # ------------------------------------------------------ token properties
    tokens = [token]
    error = None
    for _ in range(max_tokens - 1):
        try:
            t, _r = flow.mint(identifier)
        except A.ProbeError as e:
            error = str(e)
            break
        if t:
            tokens.append(t)
    if error:
        checks.info("token-uniqueness", "Token uniqueness",
                    f"Stopped after {len(tokens)} mints: {error}")
    unique = len(set(tokens))
    if unique == len(tokens) and len(tokens) >= 2:
        checks.pass_("token-uniqueness", "Token uniqueness",
                     f"{unique}/{len(tokens)} mints produced distinct tokens.",
                     evidence={"samples": [A.mask(t) for t in tokens[:3]]})
    elif len(tokens) >= 2:
        checks.fail("token-uniqueness", "Token uniqueness",
                    f"Only {unique} distinct value(s) across {len(tokens)} "
                    "mints; tokens are reused or predictable.",
                    severity="High",
                    evidence={"samples": [A.mask(t) for t in tokens[:3]]})

    shape = A.token_shape(token)
    bits = A.entropy_bits(token)
    ev = {"shape": shape, "estimated_bits": bits, "sample": A.mask(token)}
    if shape["length"] >= 32 and bits >= 100:
        checks.pass_("token-entropy", "Token length and entropy",
                     f"{shape['length']} characters, {shape['charset']} "
                     f"charset, about {bits} bits of entropy in the sample.",
                     evidence=ev)
    elif shape["length"] >= 16:
        checks.fail("token-entropy", "Token length and entropy",
                    f"Only {shape['length']} characters (~{bits} bits). A "
                    "short token narrows the guessing space.",
                    severity="Medium", evidence=ev)
    else:
        checks.fail("token-entropy", "Token length and entropy",
                    f"Token is {shape['length']} characters (~{bits} bits), "
                    "well below a safe random-token length.",
                    severity="High", evidence=ev)

    shared = 0
    for a, b in zip(tokens, tokens[1:]):
        n = 0
        for ca, cb in zip(a, b):
            if ca != cb:
                break
            n += 1
        shared = max(shared, n)
    if shared >= 12:
        checks.fail("token-predictability", "Token predictability",
                    f"{shared} leading characters are identical across "
                    "consecutive mints; the value is partly structured.",
                    severity="Medium",
                    evidence={"common_prefix": shared})
    else:
        checks.pass_("token-predictability", "Token predictability",
                     "No shared prefix longer than 12 characters across "
                     "consecutive mints.")

    # ------------------------------------------------ identifier validation
    accepted = []
    for label, value in BAD_IDENTIFIERS:
        try:
            t, r = flow.mint(value)
        except A.ProbeError as e:
            checks.info("identifier-validation", "Identifier validation",
                        f"Probe '{label}' failed: {e}")
            break
        if t:
            accepted.append({"case": label, "http_status": r.status,
                             "token": A.mask(t)})
        elif r.status < 400:
            accepted.append({"case": label, "http_status": r.status})
    if accepted:
        checks.fail("identifier-validation", "Identifier validation",
                    f"{len(accepted)} malformed identifier(s) still produced a "
                    "token; the identifier is not validated before minting.",
                    severity="Low", evidence={"accepted": accepted})
    else:
        checks.pass_("identifier-validation", "Identifier validation",
                     "Space, dot, overlong and quoted identifiers were all "
                     "refused.")

    # ------------------------------------------------------------- optional
    ttl_delay = A.as_int(opts.get("ttl_delay"), 0, 0, 300)
    max_ttl = A.as_int(opts.get("max_ttl"), 0, 0, 86400)
    if ttl_delay and flow.launch_path:
        t, _r = flow.mint(alt)
        if t:
            time.sleep(ttl_delay)
            lr = flow.launch(alt, t)
            ev = {"delay_s": ttl_delay, "http_status": lr.status}
            if lr.status < 400:
                if max_ttl and ttl_delay > max_ttl:
                    checks.fail("token-ttl", "Token lifetime",
                                f"An unused token was still accepted after "
                                f"{ttl_delay}s, beyond the {max_ttl}s policy.",
                                severity="Medium", evidence=ev)
                else:
                    checks.info("token-ttl", "Token lifetime",
                                f"An unused token was still accepted after "
                                f"{ttl_delay}s.", evidence=ev)
            else:
                checks.pass_("token-ttl", "Token lifetime",
                             f"The token was refused after {ttl_delay}s.",
                             evidence=ev)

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

