import json
import re
import sys
import urllib.parse

import requests

import vv_common

XPATH_MARKERS = [
    r"xpathexception", r"invalidpathexpression", r"xpathsyntax",
    r"xpath.*(?:syntax|error|invalid)", r"simplexmlelement::xpath",
    r"simplexml_load[^<]{0,60}xpath", r"javax\.xml\.xpath",
    r"org\.apache\.xpath", r"saxon[^<]{0,40}xpath", r"oxexception",
    r"xpathparseexception", r"unknown nodetest",
    r"expression must evaluate to a (node-set|nodelist)",
    r"xmlxpatheval[^<]{0,60}(?:failure|error)",
    r"msxml[^<]{0,80}xpath", r"DOMXPath",
]
XPATH_RE = [re.compile(m, re.IGNORECASE) for m in XPATH_MARKERS]


def parse_args(argv):
    opts = {"target": "", "timeout": 15, "insecure": False}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--timeout":
            opts["timeout"] = int(argv[i + 1]) if i + 1 < len(argv) else 15
            i += 2
            continue
        if a == "--insecure":
            opts["insecure"] = True
            i += 1
            continue
        if not a.startswith("--") and not opts["target"]:
            opts["target"] = a
        i += 1
    return opts


def normalise_url(u):
    u = (u or "").strip()
    if u and not re.match(r"^https?://", u, re.I):
        u = "https://" + u
    return u


def matches_xpath(body):
    body = (body or "")[:200000]
    return [m.pattern for m in XPATH_RE if m.search(body)]


def scan(url, timeout, insecure):
    base, err, how = vv_common.https_failover(url, timeout, insecure)
    if base is None:
        return {"status": "error", "target": url, "error": err}
    parsed = urllib.parse.urlparse(url)
    params = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    probes = []
    # probe each existing parameter with a single quote
    for name, value in params:
        q = urllib.parse.urlencode(
            [(n, v) for n, v in params if n != name] + [(name, "'")])
        probes.append((f"param:{name}", urllib.parse.urlunparse(
            (parsed.scheme, parsed.netloc, parsed.path, "", q, ""))))
    # plus one extra parameter in case none are present
    q = parsed.query + ("&" if parsed.query else "") + "sarvk='"
    probes.append(("param:sarvk", urllib.parse.urlunparse(
        (parsed.scheme, parsed.netloc, parsed.path, "", q, ""))))
    findings = []
    for label, probe_url in probes:
        try:
            r, e, h = vv_common.https_failover(probe_url, timeout, insecure)
            if r is None:
                continue
            markers = matches_xpath(r.text)
            if markers:
                findings.append({"probe": label, "status": r.status_code,
                                 "markers": markers})
        except Exception:
            continue
    vuln = bool(findings)
    return {
        "status": "success",
        "target": url,
        "replay": how or None,
        "probes_sent": len(probes),
        "findings": findings,
        "vulnerable": vuln,
        "verdict": "Fail" if vuln else "Pass",
        "reason": (f"XPath error signatures leaked on {len(findings)} probe(s)")
                  if vuln else
                  "No XPath error signatures observed (error-based only; blind/boolean XPath is not covered)",
    }


def main(argv):
    if len(argv) < 2:
        print(json.dumps({"status": "error", "error": "Missing target"}))
        return 1
    opts = parse_args(argv[1:])
    url = normalise_url(opts["target"])
    try:
        print(json.dumps(scan(url, opts["timeout"], opts["insecure"]), indent=2))
        return 0
    except Exception as e:
        print(json.dumps({"status": "error", "target": url,
                          "error": str(e)}, indent=2))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
