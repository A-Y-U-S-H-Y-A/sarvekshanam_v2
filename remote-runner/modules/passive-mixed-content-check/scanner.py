import json
import re
import sys

import requests

import vv_common

ATTR_RE = re.compile(r"(?:src|href|action|formaction|poster)\s*=\s*[\"'](http://[^\"']+)[\"']",
                     re.IGNORECASE)
# namespace / non-fetched http:// references that are safe
ALLOWLIST = ("w3.org", "schema.org", "purl.org", "opengis.net", "xmlsoap.org",
             "schemas.microsoft.com", "www.apache.org/licenses")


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


def mixed(url, timeout, insecure):
    resp, err, how = vv_common.https_failover(url, timeout, insecure)
    if resp is None:
        return {"status": "error", "target": url, "error": err}
    if not resp.url.lower().startswith("https://"):
        return {"status": "success", "target": url, "final_url": resp.url,
                "vulnerable": False, "verdict": "Cannot Determine",
                "reason": "Page was not served over HTTPS; mixed-content check is HTTPS-only"}
    hits = []
    for m in ATTR_RE.finditer((resp.text or "")[:400000]):
        ref = m.group(1)
        if any(a in ref.lower() for a in ALLOWLIST):
            continue
        hits.append(ref[:200])
    uniq = sorted(set(hits))
    vuln = bool(uniq)
    return {
        "status": "success",
        "target": url,
        "final_url": resp.url,
        "http_status": resp.status_code,
        "replay": how or None,
        "http_subresources": uniq[:20],
        "http_subresource_count": len(uniq),
        "vulnerable": vuln,
        "verdict": "Fail" if vuln else "Pass",
        "reason": f"{len(uniq)} http:// subresource(s) on an https page" if vuln
                  else "No http:// subresources on the page",
    }


def main(argv):
    if len(argv) < 2:
        print(json.dumps({"status": "error", "error": "Missing target"}))
        return 1
    opts = parse_args(argv[1:])
    url = normalise_url(opts["target"])
    try:
        print(json.dumps(mixed(url, opts["timeout"], opts["insecure"]), indent=2))
        return 0
    except Exception as e:
        print(json.dumps({"status": "error", "target": url,
                          "error": str(e)}, indent=2))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
