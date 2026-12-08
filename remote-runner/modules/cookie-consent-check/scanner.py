import json
import re
import sys

import requests

import vv_common

CMP_MARKERS = [
    "cookiebot", "cookie-law", "onetrust", "trustarc", "osano", "iubenda",
    "didomi", "quantcast", "sourcepoint", "cookieinformation", "consentmanager",
    "axeptio", "termly", "usercentrics", "complianz", "cookieyes",
]
# cookie name prefixes that are analytics/marketing (not strictly necessary)
TRACKING_PREFIXES = ("_ga", "_gid", "_gat", "_fbp", "_fbc", "_uet", "_uetsid",
                     "_gcl_", "_hjid", "_hjsession", "__utm", "_dc_gtm_",
                     "_pinterest", "_pin_", "ajs_", "_hjAbsoluteSessionInProgress",
                     "nid", "_ga_", "cto_", "fr")
NECESSARY_MARKERS = ("session", "sessid", "csrf", "xsrf", "auth", "login",
                     "cart", "basket", "consent", "OptanonConsent", "cookieconsent",
                     "gdpr", "__cf_bm", "AWSALB", "_ab", "BC_sessionID",
                     "_fus_ssp", "sid", "mellon", "ingress", "ARRAffinity",
                     "nlbi", "visid_incap", "incap_ses", "saplb", "dtCookie",
                     "INGRESSCOOKIE", "ARRAffinitySameSite")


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


def set_cookies_of(resp):
    raw = []
    for r in list(resp.history) + [resp]:
        try:
            if r.raw:
                raw.extend(r.raw.headers.getlist("Set-Cookie"))
        except Exception:
            pass
    return raw


def cookie_name(sc):
    try:
        return (sc or "").split(";", 1)[0].split("=", 1)[0].strip()
    except Exception:
        return "?"


def scan(url, timeout, insecure):
    resp, err, how = vv_common.https_failover(url, timeout, insecure)
    if resp is None:
        return {"status": "error", "target": url, "error": err}
    html = (resp.text or "")[:400000].lower()
    cmp_found = [m for m in CMP_MARKERS if m in html]
    tracking, necessary = [], []
    for sc in set_cookies_of(resp):
        name = cookie_name(sc).lower()
        if any(name.startswith(p) for p in TRACKING_PREFIXES):
            tracking.append(cookie_name(sc))
        elif any(m.lower() in name for m in NECESSARY_MARKERS):
            necessary.append(cookie_name(sc))
        # uncategorised cookies are not evidence of tracking: ignore
    pre = bool(tracking)
    if cmp_found and not pre:
        verdict, vuln = "Pass", False
        reason = "Consent platform present; no tracking cookies set pre-consent"
    elif pre and not cmp_found:
        verdict, vuln = "Fail", True
        reason = (f"No consent platform detected and tracking/non-essential "
                  f"cookies set on first response: {', '.join(sorted(set(tracking)))[:200]}")
    elif pre and cmp_found:
        verdict, vuln = "Cannot Determine", False
        reason = ("Consent platform present but tracking cookies are set on the "
                  "first (unauthenticated) response - needs JS execution to confirm timing")
    else:
        verdict, vuln = "Not Applicable", False
        reason = "No cookies observed on first response - nothing to flag"
    return {
        "status": "success",
        "target": url,
        "final_url": resp.url,
        "http_status": resp.status_code,
        "replay": how or None,
        "cmp_detected": cmp_found,
        "tracking_cookies_first_response": sorted(set(tracking)),
        "necessary_cookies": sorted(set(necessary)),
        "vulnerable": vuln,
        "verdict": verdict,
        "reason": reason,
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
