import json
import re
import sys

import requests
import urllib3

import vv_common

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

BLOCK_STATUSES = {403, 429, 503}
BLOCK_MARKERS = (
    "verifying your browser", "verifying you are", "captcha", "cloudflare",
    "access denied", "request blocked", "request was blocked", "incapsula",
    "akamai", "robot check", "are you a robot", "bot protection",
    "attention required", "forbidden", "blocked by", "web application firewall",
    "waf block", "perimeterx", "kasada", "datadome", "f5 asm", "fortinet",
    "imperva", "sucuri", "bienvenue", "denied by policy",
)
BLOCK_MARKERS = BLOCK_MARKERS + ("/cdn-cgi/", "/cdn-cgi/challenge",
                                 "just a moment", "cf-browser-verification",
                                 "_cf_chl", "captcha-delivery",
                                 "akamai-ghost", "interstitial",
                                 "bot-protection", "request unsuccessful")


def is_blocked(status, html):
    if status not in BLOCK_STATUSES:
        return False
    return any(m in (html or "")[:200000].lower() for m in BLOCK_MARKERS)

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
    if not u:
        return u
    if not re.match(r"^https?://", u, re.I):
        u = "https://" + u
    return u


def cookie_name(set_cookie):
    try:
        first = (set_cookie or "").split(";", 1)[0].strip()
        return first.split("=", 1)[0].strip()[:80] or "?"
    except Exception:
        return "?"


def cookie_attrs(set_cookie):
    parts = (set_cookie or "").split(";")
    return [p.strip().lower() for p in parts[1:]]


def eval_missing(set_cookies, attr):
    vuln = []
    for sc in set_cookies or []:
        attrs = cookie_attrs(sc)
        if not any(a == attr or a.startswith(attr + "=") for a in attrs):
            vuln.append(cookie_name(sc))
    return vuln, len(set_cookies or [])


def set_cookies_of(resp):
    """All Set-Cookie headers across the redirect chain (hops + final);
    .getlist() preserves repeated Set-Cookie headers (see vv_common note)."""
    raw = []
    for r in list(resp.history) + [resp]:
        try:
            if r.raw:
                raw.extend(r.raw.headers.getlist("Set-Cookie"))
        except Exception:
            pass
    return raw


def scan(url, timeout, insecure):
    # check_cookie_secure.py ladder: https -> legacy-TLS retry -> http sibling.
    resp, err, how = vv_common.https_failover(url, timeout, insecure)
    if resp is None and url.lower().startswith("https://"):
        resp, err, how = vv_common.https_failover(
            vv_common.http_sibling(url), timeout, insecure)
    if resp is None:
        return {
            "status": "success",
            "target": url,
            "vulnerable": False,
            "verdict": "Cannot Determine",
            "reason": (f"Page could not be retrieved over https or http "
                       f"(last error {err}), so its cookies are unknown"),
        }

    raw = set_cookies_of(resp)
    miss_secure = eval_missing(raw, "secure")[0]
    miss_httponly = eval_missing(raw, "httponly")[0]
    total = len(raw)
    cookies = sorted({cookie_name(sc) for sc in raw})

    base = {
        "status": "success",
        "target": url,
        "final_url": resp.url,
        "http_status": resp.status_code,
        "replay": how if how in ("legacy-tls-retry", "http-failover") else "direct",
        "cookies_seen": total,
        "cookie_names": sorted(cookies)[:50],
        "missing_secure": miss_secure,
        "missing_secure_count": len(miss_secure),
        "missing_httponly": miss_httponly,
        "missing_httponly_count": len(miss_httponly),
        "vulnerable": bool(miss_secure or miss_httponly),
    }
    if is_blocked(resp.status_code, resp.text):
        base.update({
            "vulnerable": False,
            "verdict": "Blocked",
            "reason": (f"HTTP {resp.status_code} returned a bot-protection / WAF "
                       "challenge, so cookies are not conclusive"),
        })
        return base
    # check_cookie_secure.py: zero Set-Cookie on one anonymous request proves
    # nothing - the app may only set cookies for authenticated requests.
    if not total:
        base.update({
            "vulnerable": False,
            "verdict": "Not Applicable",
            "reason": ("No Set-Cookie header on the redirect chain - nothing to "
                       "flag missing flags on"),
        })
        return base
    vuln = bool(miss_secure or miss_httponly)
    parts = []
    if miss_secure:
        parts.append(f"{len(miss_secure)}/{total} lack Secure")
    if miss_httponly:
        parts.append(f"{len(miss_httponly)}/{total} lack HttpOnly")
    base.update({
        "verdict": "Fail" if vuln else "Pass",
        "reason": ", ".join(parts) if parts else f"All {total} cookies carry Secure and HttpOnly",
    })
    return base


def main(argv):
    if len(argv) < 2:
        print(json.dumps({"status": "error", "error": "Missing target"}))
        return 1
    opts = parse_args(argv[1:])
    url = normalise_url(opts["target"])
    try:
        print(json.dumps(scan(url, opts["timeout"], opts["insecure"]), indent=2))
        return 0
    except requests.exceptions.SSLError as e:
        print(json.dumps({"status": "error", "target": url,
                          "error": f"TLS failure: {e}"}, indent=2))
        return 1
    except Exception as e:
        print(json.dumps({"status": "error", "target": url,
                          "error": str(e)}, indent=2))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
