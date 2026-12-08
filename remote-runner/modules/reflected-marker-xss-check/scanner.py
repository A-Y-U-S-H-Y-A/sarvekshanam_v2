import json
import re
import secrets
import sys
import urllib.parse

import requests

import vv_common

MARKER_PREFIX = "svk"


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


def reflected(body, marker):
    return marker in (body or "")


def scan(url, timeout, insecure):
    marker = MARKER_PREFIX + secrets.token_hex(6)
    parsed = urllib.parse.urlparse(url)
    params = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    findings = []

    def check(label, probe_url, headers=None):
        try:
            _kwargs = {"timeout": timeout, "allow_redirects": False,
                       "headers": {**{"User-Agent": vv_common.UA,
                                      "Accept": vv_common.ACCEPT},
                                   **(headers or {})}}
            try:
                r = requests.get(probe_url, verify=not insecure, **_kwargs)
            except Exception:
                r = requests.get(probe_url, verify=False, **_kwargs)
        except Exception:
            return
        if reflected(r.text, marker):
            findings.append({"vector": label, "status": r.status_code})

    # (a1) each existing query parameter replaced with the marker
    for name, _ in params:
        q = urllib.parse.urlencode(
            [(n, (marker if n == name else v)) for n, v in params])
        check(f"query-param:{name}", urllib.parse.urlunparse(
            (parsed.scheme, parsed.netloc, parsed.path, "", q, "")))

    # (a2) marker as an additional query parameter
    sep = "&" if params else ""
    q = parsed.query + sep + "svkmarker=" + marker
    check("query", urllib.parse.urlunparse(
        (parsed.scheme, parsed.netloc, parsed.path, "", q, "")))

    # (b) path suffix reflection
    base_path = parsed.path if parsed.path.endswith("/") else parsed.path + "/"
    check("path", urllib.parse.urlunparse(
        (parsed.scheme, parsed.netloc, base_path + marker, "", "", "")))

    # (c) headers commonly reflected / used in redirects & links
    for hdr in ("Referer", "X-Forwarded-Host", "X-Forwarded-For",
                "True-Client-IP", "X-Original-URL"):
        value = f"https://{marker}.invalid/" if hdr == "Referer" else marker
        check(f"header:{hdr}", url, {hdr: value})

    vuln = bool(findings)
    return {
        "status": "success",
        "target": url,
        "marker": marker,
        "findings": findings,
        "vulnerable": vuln,
        "verdict": "Fail" if vuln else "Pass",
        "reason": (f"Marker reflected un-encoded via {len(findings)} vector(s): "
                   f"{', '.join(sorted({f['vector'] for f in findings}))}")
                  if vuln else
                  "Marker not reflected un-encoded via query/path/headers",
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
