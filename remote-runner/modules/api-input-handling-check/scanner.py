#!/usr/bin/env python3
"""Input handling and injection review.

The probes are deliberately benign: they look for reflected markup, database
error text, template evaluation, traversal markers, response-header injection
and unhandled 5xx responses. No destructive SQL, command or file operation is
sent. A target that rejects or safely encodes every marker is reported as PASS.
"""

import json
import re
import sys
import time
from urllib.parse import urlencode

import apicommon as A

MODULE = "api-input-handling-check"

SQL_RE = re.compile(
    r"(sql syntax|mysql|postgres(?:ql)?|sqlite|ora-\d{4,}|"
    r"unclosed quotation|quoted string not properly terminated|"
    r"syntax error at or near|odbc sql server|microsoft ole db)",
    re.I)
NOSQL_RE = re.compile(
    r"(mongo(?:db)?error|bson|unknown operator|operator .* not allowed|"
    r"cast to objectid failed)", re.I)
TRAVERSAL_MARK = "root:x:0:0"
TEMPLATE_RESULT = "51317"

PAYLOADS = [
    ("xss", "xss", 'XSSMARK"><svg/onload=alert(1)>'),
    ("sql-single", "sql", "' OR '1'='1"),
    ("sql-double", "sql", '" OR "1"="1'),
    ("nosql", "nosql", '{"$ne": null}'),
    ("template-dollar", "template", "${7331*7}"),
    ("template-brace", "template", "{{7331*7}}"),
    ("traversal", "traversal", "../../../../etc/passwd"),
    ("header", "header", "value\r\nX-Injected: yes"),
]


def send(client, path, method, param, value, body_format, headers):
    method = (method or "GET").upper()
    if method == "POST":
        hdrs = dict(headers or {})
        if (body_format or "form").lower() == "json":
            hdrs["Content-Type"] = "application/json"
            return client.post(path, json_body={param: value}, headers=hdrs)
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        return client.post(path, data={param: value}, headers=hdrs)
    sep = "&" if "?" in path else "?"
    return client.get(path + sep + urlencode({param: value}), headers=headers)


def looks_html(resp):
    ctype = resp.header("content-type").lower()
    return "html" in ctype or resp.text.lstrip().startswith("<")


def run(opts):
    started_ts = time.time()
    started_utc = A.utc_now()
    target = A.norm_base(opts.get("target", ""))
    if not target:
        return {"status": "error", "error": "Missing target"}

    budget = A.Budget(A.as_int(opts.get("max_requests"), 16, 8, 30))
    client = A.client_from(opts, budget,
                           delay=float(opts.get("delay") or 0.1))
    checks = A.Checks()

    path = opts.get("path") or "/"
    method = (opts.get("method") or "GET").upper()
    param = opts.get("param") or "q"
    body_format = (opts.get("body_format") or "form").lower()
    marker = opts.get("marker") or "probe-baseline"
    static_headers = A.parse_headers(opts.get("headers"))

    responses = {}
    try:
        base = send(client, path, method, param, marker, body_format,
                    static_headers)
        if base.status >= 500:
            checks.info("baseline", "Baseline request",
                        f"The baseline request returned HTTP {base.status}; "
                        "later probes may be measuring an unhealthy target.",
                        evidence={"http_status": base.status})
        else:
            checks.pass_("baseline", "Baseline request",
                         f"The parameter accepted a benign marker (HTTP "
                         f"{base.status}).",
                         evidence={"http_status": base.status,
                                   "param": param, "method": method})
    except A.ProbeError as e:
        checks.info("baseline", "Baseline request", f"Probe failed: {e}")
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)

    for label, kind, value in PAYLOADS:
        try:
            responses[label] = (kind, value,
                                send(client, path, method, param, value,
                                     body_format, static_headers))
        except A.ProbeError as e:
            checks.info(f"probe-{label}", f"Probe {label}",
                        f"Probe failed: {e}")
    if not responses:
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)

    # --------------------------------------------------------- reflected XSS
    xss = responses.get("xss")
    if xss:
        _kind, value, resp = xss
        if value in resp.text and looks_html(resp):
            checks.fail("reflected-xss", "Markup is safely encoded",
                        "The injected markup was returned unencoded in an HTML "
                        "response.",
                        severity="High",
                        evidence={"http_status": resp.status,
                                  "content_type": resp.header("content-type"),
                                  "body": A.redact_text(resp.text, 180)})
        elif "&lt;" in resp.text or "&quot;" in resp.text or value not in resp.text:
            checks.pass_("reflected-xss", "Markup is safely encoded",
                         "The injected markup was not returned as executable "
                         "HTML.",
                         evidence={"http_status": resp.status,
                                   "content_type": resp.header("content-type")})
        else:
            checks.info("reflected-xss", "Markup is safely encoded",
                        "The payload was reflected, but the response type is "
                        "not HTML; exploitation is not demonstrated.",
                        evidence={"http_status": resp.status,
                                  "content_type": resp.header("content-type")})
    else:
        checks.info("reflected-xss", "Markup is safely encoded",
                    "The XSS probe did not complete.")

    # ------------------------------------------------------- SQL / NoSQL error
    sql_hits = []
    for label, (kind, value, resp) in responses.items():
        if kind not in ("sql", "nosql"):
            continue
        if SQL_RE.search(resp.text or "") or NOSQL_RE.search(resp.text or ""):
            sql_hits.append({"probe": label, "http_status": resp.status,
                             "body": A.redact_text(resp.text, 140)})
    if sql_hits:
        checks.fail("database-error", "Database errors are not exposed",
                    "Injection markers produced database error text.",
                    severity="High", evidence={"hits": sql_hits})
    else:
        checks.pass_("database-error", "Database errors are not exposed",
                     "No SQL or NoSQL error text followed the injection markers.")

    # ------------------------------------------------------ template evaluation
    evaluated = []
    for label, (kind, value, resp) in responses.items():
        if kind != "template":
            continue
        if TEMPLATE_RESULT in resp.text and value not in resp.text:
            evaluated.append({"probe": label, "http_status": resp.status})
    if evaluated:
        checks.fail("template-eval", "Template expressions are not evaluated",
                    "An arithmetic expression in the input was evaluated by "
                    "the server.",
                    severity="High", evidence={"hits": evaluated})
    else:
        checks.pass_("template-eval", "Template expressions are not evaluated",
                     "No arithmetic result followed the template markers.")

    # --------------------------------------------------------- traversal
    traversal = responses.get("traversal")
    if traversal:
        _kind, _value, resp = traversal
        if TRAVERSAL_MARK in resp.text:
            checks.fail("path-traversal", "Traversal markers are not served",
                        "A traversal marker returned file-content text.",
                        severity="High",
                        evidence={"http_status": resp.status,
                                  "body": A.redact_text(resp.text, 160)})
        else:
            checks.pass_("path-traversal", "Traversal markers are not served",
                         "The traversal marker did not return file content.",
                         evidence={"http_status": resp.status})
    else:
        checks.info("path-traversal", "Traversal markers are not served",
                    "The traversal probe did not complete.")

    # ---------------------------------------------------- response splitting
    injected = []
    for label, (kind, value, resp) in responses.items():
        if kind == "header" and "x-injected" in resp.headers:
            injected.append({"probe": label, "http_status": resp.status,
                             "header": resp.header("x-injected")})
    if injected:
        checks.fail("header-injection", "Response headers are not injectable",
                    "A CRLF marker created an attacker-controlled response "
                    "header.",
                    severity="High", evidence={"hits": injected})
    else:
        checks.pass_("header-injection", "Response headers are not injectable",
                     "No injected response header appeared.")

    # ------------------------------------------------------- server errors
    server_errors = []
    for label, (_kind, _value, resp) in responses.items():
        if resp.status >= 500:
            server_errors.append({"probe": label, "http_status": resp.status})
    if server_errors:
        checks.fail("server-error", "Malformed input does not crash the service",
                    "At least one marker produced a 5xx response.",
                    severity="Medium", evidence={"hits": server_errors})
    else:
        checks.pass_("server-error", "Malformed input does not crash the service",
                     "No marker produced a 5xx response.")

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
