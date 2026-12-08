import json
import re
import sys

import requests

import vv_common

GEN_RE = re.compile(r"<meta[^>]+name=[\"']generator[\"'][^>]*content=[\"']WordPress (\d+)\.(\d+)", re.IGNORECASE)
GEN_RE2 = re.compile(r"content=[\"']WordPress (\d+)\.(\d+)[^\"']*[\"'][^>]*name=[\"']generator[\"']", re.IGNORECASE)
VER_RE = re.compile(r"(?:wp-content|wp-includes)[^\"'\s>]*\?ver=(\d+)\.(\d+)(?:\.(\d+))?", re.IGNORECASE)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
LIST_METHODS = ("<?xml version=\"1.0\"?><methodCall>"
                "<methodName>system.listMethods</methodName>"
                "<params></params></methodCall>")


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
    return u.rstrip("/")


def check_eol(resp):
    html = resp.text or ""
    versions = []
    for m in GEN_RE.finditer(html):
        versions.append(f"generator:{m.group(1)}.{m.group(2)}")
    if not versions:
        for m in GEN_RE2.finditer(html):
            versions.append(f"generator:{m.group(1)}.{m.group(2)}")
    for m in VER_RE.finditer(html):
        versions.append(f"asset-ver:{m.group(1)}.{m.group(2)}")
    eol = sorted({v.split(":", 1)[1] for v in versions
                  if int(v.split(":", 1)[1].split(".")[0]) <= 5})
    return {"versions_seen": versions[:10], "eol_versions": eol,
            "verdict": "Fail" if eol else ("Cannot Determine" if not versions else "Pass"),
            "vulnerable": bool(eol)}


def check_rest_email(url, timeout, insecure):
    emails = set()
    checked = []
    for ep in (url + "/wp-json/wp/v2/users?search=a&per_page=3",
               url + "/wp-json/wp/v2/users?per_page=3"):
        try:
            r, err, _ = vv_common.https_failover(ep, timeout, insecure)
            if r is None:
                continue
            checked.append({"endpoint": ep, "status": r.status_code})
            if r.status_code != 200:
                continue
            data = r.json()
            if isinstance(data, list):
                for entry in data:
                    em = (entry or {}).get("email") if isinstance(entry, dict) else None
                    if em and EMAIL_RE.fullmatch(str(em).strip()):
                        emails.add(str(em))
        except Exception:
            continue
    return {"checks": checked, "emails_disclosed": sorted(emails),
            "verdict": "Fail" if emails else "Pass", "vulnerable": bool(emails)}


def check_xmlrpc(url, timeout, insecure):
    methods = []
    post_status = None
    try:
        try:
            p = requests.post(url + "/xmlrpc.php", data=LIST_METHODS, timeout=timeout,
                              verify=not insecure,
                              headers={"Content-Type": "text/xml",
                                       "User-Agent": vv_common.UA})
        except Exception:
            p = requests.post(url + "/xmlrpc.php", data=LIST_METHODS, timeout=timeout,
                              verify=False,
                              headers={"Content-Type": "text/xml",
                                       "User-Agent": vv_common.UA})
        post_status = p.status_code
        for m in ("pingback.pingback", "wp.getUsersBlogs", "system.listMethods"):
            if m in (p.text or ""):
                methods.append(m)
    except Exception as e:
        return {"post_status": post_status, "methods_found": [],
                "error": f"{type(e).__name__}: {e}",
                "verdict": "Cannot Determine", "vulnerable": False}
    pingback = "pingback.pingback" in methods
    verdict = "Fail" if pingback else ("Pass" if methods else "Cannot Determine")
    return {"post_status": post_status, "methods_found": methods,
            "verdict": verdict, "vulnerable": pingback}


def main(argv):
    if len(argv) < 2:
        print(json.dumps({"status": "error", "error": "Missing target"}))
        return 1
    opts = parse_args(argv[1:])
    url = normalise_url(opts["target"])
    try:
        resp, err, how = vv_common.https_failover(url, opts["timeout"], opts["insecure"])
        if resp is None:
            print(json.dumps({"status": "error", "target": url,
                              "error": err}, indent=2))
            return 1
        eol = check_eol(resp)
        rest = check_rest_email(url, opts["timeout"], opts["insecure"])
        xmlrpc = check_xmlrpc(url, opts["timeout"], opts["insecure"])
        fails = [name for name, sub in (("eol", eol), ("rest_email", rest),
                                        ("xmlrpc_pingback", xmlrpc))
                 if sub.get("vulnerable")]
        print(json.dumps({
            "status": "success",
            "target": url,
            "final_url": resp.url,
            "replay": how or None,
            "eol": eol,
            "rest_email": rest,
            "xmlrpc_pingback": xmlrpc,
            "vulnerable": bool(fails),
            "verdict": "Fail" if fails else "Pass",
            "reason": f"Failing sub-checks: {', '.join(fails)}" if fails
                      else "No WordPress exposure found by the three sub-checks",
        }, indent=2))
        return 0
    except Exception as e:
        print(json.dumps({"status": "error", "target": url,
                          "error": str(e)}, indent=2))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
