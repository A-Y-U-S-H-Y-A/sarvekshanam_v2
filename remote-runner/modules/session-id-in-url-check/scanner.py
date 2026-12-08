import json
import re
import sys

import requests

import vv_common

SID_RE = re.compile(
    r"(?:[?&;]|/)(jsessionid|phpsessid|sessionid|session_id|asp\.net_sessionid"
    r"|aspsessionid[a-z]*|cfid|cftoken|sid|sessid)=([A-Za-z0-9%\-_.!$*+]{4,})",
    re.IGNORECASE)

HREF_RE = re.compile(r"(?:href|action|src)\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)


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


def find_sids(text):
    out = []
    for m in SID_RE.finditer(text or ""):
        out.append({"name": m.group(1).lower(), "value_prefix": m.group(2)[:12],
                    "where": (text or "")[max(0, m.start()-40):m.start()+30]})
    return out


def scan(url, timeout, insecure):
    resp, err, how = vv_common.https_failover(url, timeout, insecure)
    if resp is None:
        return {"status": "error", "target": url, "error": err}
    hits = []
    hits += find_sids(resp.url)
    for hop in resp.history:
        loc = hop.headers.get("Location", "")
        hits += find_sids(loc)
    for m in HREF_RE.finditer(resp.text or ""):
        hits += find_sids(m.group(1))
    seen, uniq = set(), []
    for h in hits:
        key = (h["name"], h["value_prefix"])
        if key not in seen:
            seen.add(key)
            uniq.append(h)
    vuln = bool(uniq)
    return {
        "status": "success",
        "target": url,
        "final_url": resp.url,
        "http_status": resp.status_code,
        "replay": how or None,
        "session_ids_in_url": uniq[:10],
        "session_id_count": len(uniq),
        "vulnerable": vuln,
        "verdict": "Fail" if vuln else "Pass",
        "reason": (f"{len(uniq)} session identifier(s) exposed in URLs")
                  if vuln else
                  "No session identifiers in URL, redirects or page links",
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
