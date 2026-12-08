import json
import re
import sys

import requests

import vv_common

# high-signal internal-error markers; a single hit is enough for Fail,
# because these strings do not occur on healthy production pages
MARKERS = [
    r"Traceback \(most recent call last\)",
    r"java\.lang\.[A-Za-z]*(Exception|Error)",
    r"org\.apache\.tomcat",
    r"org\.hibernate",
    r"javax\.(servlet|persistence)",
    r"\.NET Framework[^<]{0,60}exception",
    r"Server Error in '[^']{0,80}' Application",
    r"Microsoft (OLE DB|ODBC|SQL)",
    r"\[ODBC SQL Server Driver\]",
    r"SQL syntax.*MySQL|MySQLSyntaxErrorException",
    r"ORA-\d{5}",
    r"PL/SQL",
    r"PostgreSQL[^<]{0,80}ERROR",
    r"psql:[^<]{0,60}error",
    r"Warning:\s+(include|require|mysql|pg_)[^<]{0,80}on line",
    r"Notice:\s+(Undefined index|Undefined variable)[^<]{0,80}on line",
    r"Whoops, looks like something went wrong",
    r"Django[^<]{0,40}(DEBUG|settings)",
    r"DEBUG = (True|False)",
    r"stack trace:",
    r"at [\w.$]+\([\w.]+\.java:\d+\)",
    r"System\.Web\.HttpUnhandledException",
    r"Exception in thread",
    r"SyntaxError:\s*unexpected token",
]

MARKER_RE = [(m, re.compile(m, re.IGNORECASE)) for m in MARKERS]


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


def scan(url, timeout, insecure):
    resp, err, how = vv_common.https_failover(url, timeout, insecure)
    if resp is None:
        return {"status": "error", "target": url, "error": err}
    body = (resp.text or "")[:200000]
    hits = [m for m, rx in MARKER_RE if rx.search(body)]
    status5xx = 500 <= resp.status_code < 600
    vuln = bool(hits)
    return {
        "status": "success",
        "target": url,
        "final_url": resp.url,
        "http_status": resp.status_code,
        "replay": how or None,
        "markers_matched": hits,
        "status_5xx": status5xx,
        "vulnerable": vuln,
        "verdict": "Fail" if vuln else "Pass",
        "reason": (f"Response discloses internal error detail ({', '.join(hits[:3])})"
                   if vuln else
                   "No internal error signatures in the response body"),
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
