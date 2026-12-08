import json
import re
import sys

import requests
import urllib3

import vv_common

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

NON_HTML_CTYPES = ("application/json", "application/xml", "text/xml",
                   "text/plain", "image/", "font/", "audio/", "video/",
                   "application/octet-stream", "application/pdf",
                   "application/javascript", "text/javascript")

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


def is_non_html_page(ctype, html):
    ct = (ctype or "").split(";")[0].strip().lower()
    if ct and (ct in NON_HTML_CTYPES or ct.startswith(("image/", "font/",
                                                       "audio/", "video/"))):
        return True
    body = (html or "").strip()
    if not body:
        return False
    if "<" not in body and ">" not in body:
        return True
    return False


def _frame_ancestors_value(csp):
    for policy in (csp or "").split(","):
        for part in policy.split(";"):
            part = part.strip()
            if part.lower().startswith("frame-ancestors"):
                return part[len("frame-ancestors"):].strip()
    return ""


def eval_framing(resp_headers, ctype="", html=""):
    hdrs = {str(k).lower(): str(v) for k, v in (resp_headers or {}).items()}
    xfo = (hdrs.get("x-frame-options") or "").strip()
    csp = (hdrs.get("content-security-policy") or "").strip()
    xfo_up = xfo.upper()

    if xfo_up in ("DENY", "SAMEORIGIN"):
        return True, f"X-Frame-Options={xfo}"
    if xfo_up.startswith("ALLOW-FROM"):
        return True, f"X-Frame-Options={xfo} (ALLOW-FROM restriction)"

    fa = _frame_ancestors_value(csp)
    if fa:
        tokens = fa.strip().lower().split()
        if "'none'" in tokens:
            return True, "CSP frame-ancestors 'none'"
        if "'self'" in tokens and not any(
                t in ("*", "data:", "blob:", "http:", "https:",
                      "http://*", "https://*") or t.endswith("://*")
                for t in tokens):
            return True, f"CSP frame-ancestors {fa[:120]}"
        if not any(t in ("*", "'unsafe-inline'") or t.endswith("://*")
                   or t in ("http:", "https:", "data:", "blob:")
                   for t in tokens):
            return True, f"CSP frame-ancestors allowlist {fa[:120]}"
        return False, f"CSP frame-ancestors too permissive ({fa[:120]})"

    bits = []
    bits.append(f"X-Frame-Options={xfo} (not DENY/SAMEORIGIN)" if xfo
                else "X-Frame-Options missing")
    bits.append("CSP present but no frame-ancestors" if csp
                else "CSP frame-ancestors missing")
    return False, "; ".join(bits)


def scan(url, timeout, insecure):
    # check_clickjacking.py ladder: https -> legacy-TLS retry -> http sibling.
    resp, err, how = vv_common.https_failover(url, timeout, insecure)
    if resp is None and url.lower().startswith("https://"):
        resp, err, how = vv_common.https_failover(
            vv_common.http_sibling(url), timeout, insecure)
        if resp is not None:
            how = "http-failover"
    if resp is None:
        dns_ok, dns_err = vv_common.dns_resolves(
            re.sub(r"^https?://", "", url).split("/")[0].split(":")[0])
        note = (f"hostname does not resolve: {dns_err}" if not dns_ok
                else f"last error {err}")
        return {
            "status": "success",
            "target": url,
            "vulnerable": False,
            "verdict": "Cannot Determine",
            "reason": ("Page could not be retrieved over https or http "
                       f"({note}). Framing headers elsewhere do not "
                       "confirm this detection"),
        }

    ctype = resp.headers.get("Content-Type", "")
    body = resp.text[:200000]
    html = body if "html" in ctype.lower() else ""

    result = {
        "status": "success",
        "target": url,
        "final_url": resp.url,
        "http_status": resp.status_code,
        "content_type": ctype.split(";")[0].strip(),
        "replay": how if how in ("legacy-tls-retry", "http-failover") else "direct",
    }

    # A WAF/challenge page carries no framing headers by construction; scoring
    # it would report a false positive against the real origin.
    if is_blocked(resp.status_code, body):
        result.update({
            "vulnerable": False,
            "verdict": "Blocked",
            "reason": (f"HTTP {resp.status_code} returned a bot-protection / WAF "
                       "challenge, so framing headers are not conclusive"),
        })
        return result

    # check_clickjacking.py: 5xx / empty bodies are not usable evidence.
    if resp.status_code >= 500:
        result.update({
            "vulnerable": False,
            "verdict": "Cannot Determine",
            "reason": (f"HTTP {resp.status_code} server error - body not "
                       "usable as framing evidence"),
        })
        return result
    if not resp.text.strip():
        result.update({
            "vulnerable": False,
            "verdict": "Not Applicable",
            "reason": f"HTTP {resp.status_code} answered with an empty body - nothing to frame",
        })
        return result

    if is_non_html_page(ctype, html):
        result.update({
            "vulnerable": False,
            "verdict": "Not Applicable",
            "reason": "Response is not an HTML page and cannot be framed",
            "evidence": {"x_frame_options": resp.headers.get("X-Frame-Options"),
                         "content_security_policy": resp.headers.get("Content-Security-Policy")},
        })
        return result

    protected, reason = eval_framing(resp.headers, ctype, html)
    result.update({
        "vulnerable": not protected,
        "verdict": "Pass" if protected else "Fail",
        "reason": reason,
        "evidence": {
            "x_frame_options": resp.headers.get("X-Frame-Options"),
            "csp_frame_ancestors": _frame_ancestors_value(
                resp.headers.get("Content-Security-Policy", "")),
        },
    })
    return result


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