#!/usr/bin/env python3
"""Browser-facing response header review.

Checks the headers that decide how a browser treats a response, plus the
CORS policy that decides which origins may read it. Both a hardened and a
weak target produce a full report: every control that holds is a PASS, so
the output is evidence of coverage rather than a list of complaints only.
"""

import json
import sys
import time

import apicommon as A

MODULE = "api-response-headers-check"

DISCLOSURE = ("server", "x-powered-by", "x-aspnet-version", "x-aspnetmvc-version",
              "x-backend-server", "x-generator", "x-drupal-cache", "via",
              "x-varnish", "x-runtime", "x-debug-token")

HTML_TYPES = ("text/html", "application/xhtml+xml")


def origin_test(client, path, origin):
    """Send a request with a foreign Origin and return the CORS decision."""
    try:
        r = client.get(path, headers={"Origin": origin,
                                      "Accept": "application/json"})
    except A.ProbeError as e:
        return {"error": str(e)[:120]}
    acao = r.header("access-control-allow-origin")
    acac = (r.header("access-control-allow-credentials") or "").lower()
    return {
        "http_status": r.status,
        "acao": acao,
        "acac": acac,
        "reflects_origin": acao.strip() == origin,
        "wildcard": acao.strip() == "*",
        "credentials": acac == "true",
    }


def try_preflight(client, path, origin):
    try:
        r = client.request(
            "OPTIONS", path,
            headers={"Origin": origin,
                     "Access-Control-Request-Method": "POST",
                     "Access-Control-Request-Headers": "content-type,authorization"})
        return {
            "http_status": r.status,
            "acao": r.header("access-control-allow-origin"),
            "acac": r.header("access-control-allow-credentials"),
            "methods": r.header("access-control-allow-methods"),
        }
    except A.ProbeError as e:
        return {"error": str(e)[:120]}


def run(opts):
    started_ts = time.time()
    started_utc = A.utc_now()
    target = A.norm_base(opts.get("target", ""))
    if not target:
        return {"status": "error", "error": "Missing target"}

    budget = A.Budget(A.as_int(opts.get("max_requests"), 20, 4, 40))
    client = A.client_from(opts, budget)
    checks = A.Checks()
    path = (opts.get("path") or "").strip()

    try:
        r = client.get(path, headers={"Accept": "*/*"})
    except A.ProbeError as e:
        checks.info("baseline", "Baseline response", f"Request failed: {e}")
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)

    if A.is_challenge(r.status, r.text):
        checks.info("baseline", "Baseline response",
                    f"HTTP {r.status} looks like a WAF/bot challenge; header "
                    "results would not reflect the application.")
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)

    ctype = (r.header("content-type") or "").lower()
    is_html = any(t in ctype for t in HTML_TYPES)
    h = {name: r.header(name) for name in
         ("content-type", "content-security-policy", "x-content-type-options",
          "x-frame-options", "referrer-policy", "permissions-policy",
          "cross-origin-opener-policy", "cross-origin-resource-policy",
          "strict-transport-security", "cache-control")}
    checks.info("baseline", "Baseline response",
                f"HTTP {r.status}, content-type '{ctype or 'absent'}'.",
                evidence={k: v for k, v in h.items() if v})

    # ------------------------------------------------------- MIME sniffing
    xcto = (r.header("x-content-type-options") or "").lower()
    if "nosniff" in xcto:
        checks.pass_("nosniff", "MIME sniffing is disabled",
                     "X-Content-Type-Options: nosniff is present.")
    else:
        checks.fail("nosniff", "MIME sniffing is disabled",
                    "X-Content-Type-Options is missing or does not say "
                    "nosniff, so a browser may reinterpret the body.",
                    severity="Low",
                    evidence={"x_content_type_options": xcto})

    # --------------------------------------------------------- framing
    xfo = (r.header("x-frame-options") or "").lower()
    csp = r.header("content-security-policy") or ""
    framed = ("frame-ancestors" in csp.lower()) or xfo in ("deny", "sameorigin")
    if framed:
        checks.pass_("framing", "Response cannot be framed cross-site",
                     "X-Frame-Options or a CSP frame-ancestors directive "
                     "restricts framing.")
    elif is_html:
        checks.fail("framing", "Response cannot be framed cross-site",
                    "An HTML response has neither X-Frame-Options nor a CSP "
                    "frame-ancestors directive.", severity="Low",
                    evidence={"x_frame_options": xfo, "csp": csp[:120]})
    else:
        checks.info("framing", "Response cannot be framed cross-site",
                    "The response is not HTML, so framing does not apply.",
                    evidence={"content_type": ctype})

    # ------------------------------------------------------------- CSP
    if csp:
        low = csp.lower()
        weak = [t for t in ("unsafe-inline", "unsafe-eval", "*") if t in low]
        if is_html and weak:
            checks.fail("csp", "Content Security Policy",
                        "CSP allows " + ", ".join(weak) + ", which removes "
                        "most of its value.", severity="Low",
                        evidence={"csp": csp[:300]})
        else:
            checks.pass_("csp", "Content Security Policy",
                         "A Content-Security-Policy header is present.",
                         evidence={"csp": csp[:300]})
    elif is_html:
        checks.fail("csp", "Content Security Policy",
                    "No Content-Security-Policy on an HTML response.",
                    severity="Low")
    else:
        checks.info("csp", "Content Security Policy",
                    "No CSP; not applicable to a non-HTML API response.",
                    evidence={"content_type": ctype})

    # --------------------------------------------------------- referrer
    ref = (r.header("referrer-policy") or "").strip()
    if ref:
        checks.pass_("referrer-policy", "Referrer policy",
                     f"Referrer-Policy: {ref}.")
    elif is_html:
        checks.fail("referrer-policy", "Referrer policy",
                    "No Referrer-Policy on an HTML response.", severity="Low")
    else:
        checks.info("referrer-policy", "Referrer policy",
                    "No Referrer-Policy; not applicable to a non-HTML API "
                    "response.")

    # ------------------------------------------------------- disclosure
    found = {}
    for name in DISCLOSURE:
        value = r.header(name)
        if value:
            found[name] = value[:120]
    if found:
        checks.fail("disclosure", "Technology disclosure is minimised",
                    "Response headers reveal implementation details: "
                    + ", ".join(sorted(found)) + ".",
                    severity="Low", evidence=found)
    else:
        checks.pass_("disclosure", "Technology disclosure is minimised",
                     "No Server, X-Powered-By or framework version headers "
                     "were returned.")

    # ------------------------------------------------------------- CORS
    foreign = (opts.get("foreign_origin") or "https://origin.invalid").strip()
    cors = origin_test(client, path, foreign)
    if "error" in cors:
        checks.info("cors", "Cross-origin read policy",
                    f"CORS probe failed: {cors['error']}")
    else:
        ev = cors
        if cors["reflects_origin"] and cors["credentials"]:
            checks.fail("cors", "Cross-origin read policy",
                        "The response reflects an arbitrary Origin and allows "
                        "credentials, so any site can read authenticated "
                        "responses.", severity="High", evidence=ev)
        elif cors["reflects_origin"]:
            checks.fail("cors", "Cross-origin read policy",
                        "The response reflects an arbitrary Origin in "
                        "Access-Control-Allow-Origin.",
                        severity="Medium", evidence=ev)
        elif cors["wildcard"] and cors["credentials"]:
            checks.fail("cors", "Cross-origin read policy",
                        "Access-Control-Allow-Origin is '*' together with "
                        "credentials; browsers reject this, but the intent is "
                        "unsafe.", severity="Medium", evidence=ev)
        elif cors["wildcard"]:
            checks.info("cors", "Cross-origin read policy",
                        "Access-Control-Allow-Origin is '*'; acceptable only "
                        "for public, unauthenticated data.", evidence=ev)
        else:
            checks.pass_("cors", "Cross-origin read policy",
                         "No wildcard and no reflection of the test Origin.",
                         evidence=ev)

        pre = try_preflight(client, path, foreign)
        if "error" not in pre:
            ev = {"preflight": pre}
            if (pre.get("acao") or "").strip() in (foreign, "*") and \
                    (pre.get("acac") or "").lower() == "true":
                checks.fail("cors-preflight", "Preflight policy",
                            "The preflight response allows the test Origin "
                            "with credentials.", severity="High",
                            evidence=ev)
            elif pre.get("http_status", 0) >= 400:
                checks.pass_("cors-preflight", "Preflight policy",
                             f"Preflight was refused with HTTP "
                             f"{pre['http_status']}.", evidence=ev)
            else:
                checks.info("cors-preflight", "Preflight policy",
                            "Preflight did not grant the test Origin.",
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

