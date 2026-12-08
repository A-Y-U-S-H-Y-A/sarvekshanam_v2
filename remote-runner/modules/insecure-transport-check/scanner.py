import json
import re
import sys
from urllib.parse import urljoin, urlparse

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

MAX_HOPS = 5
REDIRECTS = {301, 302, 303, 307, 308}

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

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

OFFLINE_MARKERS = ("Connection", "Timeout", "refused", "Reset", "Unreachable",
                   "NameResolution", "nodename", "getaddrinfo")

# check_insecure_transport.py: a clear "use HTTPS only" refusal at protocol
# level proves the HTTP listener exists for TLS-offloading only -> not vulnerable.
HTTPS_ONLY_RE = re.compile(
    r"https[- ]?(?:only|required|mandatory)|ssl[- ]required|use.*https|"
    r"tls[- ]required|redirect.*https|port\s*443", re.I)


def parse_args(argv):
    opts = {"target": "", "timeout": 8, "insecure": False}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--timeout":
            opts["timeout"] = int(argv[i + 1]) if i + 1 < len(argv) else 8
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


def split_target(u):
    t = (u or "").strip()
    if not t:
        return "", ""
    if not re.match(r"^https?://", t, re.I):
        t = "http://" + t
    p = urlparse(t)
    # netloc, not hostname: an explicit :port is part of the scan target
    netloc = p.netloc.rsplit("@", 1)[-1]
    path = p.path or "/"
    if p.query:
        path += "?" + p.query
    return netloc, path


def host_of(url):
    try:
        return (urlparse(url).hostname or "").lower()
    except Exception:
        return ""


def is_challenge(body):
    return any(m in (body or "")[:200000].lower() for m in BLOCK_MARKERS)


def looks_app_content(status, body):
    if not body or len(body) < 500:
        return False
    if is_challenge(body):
        return False
    low = body[:200000].lower()
    return any(k in low for k in ("<form", "login", "password", "<input",
                                  "register", "html", "<div", "<body"))


def raw_get(url, timeout, insecure):
    """One GET, pinned to allow_redirects=False (callers want the raw hop).
    Falls back exactly once to verify=False on transport failure: the whole
    Saint-Gobain estate has incomplete TLS chains, so a verified probe fails
    for essentially every https host from here."""
    try:
        r = requests.get(url, timeout=timeout, verify=not insecure,
                         allow_redirects=False,
                         headers={"User-Agent": UA,
                                  "Accept": "text/html,*/*;q=0.8"})
        return r.status_code, r.headers, r.text, ""
    except Exception as e1:
        try:
            r = requests.get(url, timeout=timeout, verify=False,
                             allow_redirects=False,
                             headers={"User-Agent": UA,
                                      "Accept": "text/html,*/*;q=0.8"})
            return r.status_code, r.headers, r.text, ""
        except Exception:
            return 0, {}, "", f"{type(e1).__name__}: {e1}"


def trace_http(url, timeout, insecure):
    chain = []
    seen = set()
    cur = url
    for _ in range(MAX_HOPS + 1):
        if cur in seen:
            return {"outcome": "loop", "chain": chain, "detail": f"redirect loop at {cur}"}
        seen.add(cur)
        status, hdrs, body, err = raw_get(cur, timeout, insecure)
        if err:
            if any(k in err for k in OFFLINE_MARKERS):
                return {"outcome": "closed" if chain else "dead",
                        "chain": chain, "detail": f"{cur} {err}"}
            return {"outcome": "error", "chain": chain, "detail": f"{cur} {err}"}
        loc = (hdrs.get("Location") or "").strip()
        if status in REDIRECTS and loc:
            dest = loc if loc.lower().startswith("http") else urljoin(cur, loc)
            chain.append(f"{status}->{dest[:90]}")
            if dest.lower().startswith("https://"):
                return {"outcome": "to_https", "chain": chain,
                        "detail": f"redirects to {dest[:120]}"}
            if host_of(dest) != host_of(url):
                return {"outcome": "offhost", "chain": chain,
                        "detail": f"leaves host to {dest[:120]}"}
            cur = dest
            continue
        if status == 200 and looks_app_content(status, body):
            return {"outcome": "served", "chain": chain,
                    "detail": f"code=200 len={len(body)} app content", "len": len(body)}
        if status == 401:
            return {"outcome": "served", "chain": chain,
                    "detail": f"code=401 auth prompt IN CLEARTEXT len={len(body)}",
                    "len": len(body)}
        if status == 200 and len(body or "") >= 200 and not is_challenge(body):
            kind = "app content" if looks_app_content(status, body) else "static/non-HTML bytes"
            return {"outcome": "served", "chain": chain,
                    "detail": f"code=200 len={len(body)} {kind}", "len": len(body)}
        if is_challenge(body):
            return {"outcome": "challenge", "chain": chain,
                    "detail": f"code={status} WAF/bot challenge"}
        if (status in (400, 403, 426) and body
                and HTTPS_ONLY_RE.search(body[:2000])):
            return {"outcome": "https_only", "chain": chain,
                    "detail": (f"code={status} explicit HTTPS-only refusal: "
                               f"{HTTPS_ONLY_RE.search(body[:2000]).group(0)}")}
        return {"outcome": "gone", "chain": chain,
                "detail": f"code={status} len={len(body or '')} no content served"}


def scan(target, timeout, insecure):
    host, path = split_target(target)
    if not host:
        raise ValueError(f"Could not parse target: {target!r}")

    base = f"http://{host}{path}"
    t = trace_http(base, timeout, insecure)

    result = {
        "status": "success",
        "target": target,
        "http_url": base,
        "outcome": t["outcome"],
        "redirect_chain": t["chain"],
        "detail": t["detail"],
    }

    if t["outcome"] == "served":
        result.update({
            "vulnerable": True, "verdict": "Fail",
            "reason": f"Plain HTTP serves content: {t['detail']}",
        })
        return result

    if t["outcome"] == "to_https":
        result.update({
            "vulnerable": False, "verdict": "Pass",
            "reason": f"Plain HTTP is upgraded to HTTPS: {t['detail']}",
        })
        return result

    if t["outcome"] == "challenge":
        result.update({
            "vulnerable": False, "verdict": "Blocked",
            "reason": f"WAF/bot challenge answered the request: {t['detail']}",
        })
        return result

    if t["outcome"] in ("closed", "dead", "https_only"):
        hs, hh, hb, herr = raw_get(f"https://{host}/", timeout, insecure)
        # check_insecure_transport.py: a WAF challenge or error page on 443 is
        # not proof the app exists there - only a usable response counts.
        alive = not herr and not is_challenge(hb) and hs not in (0,)
        if t["outcome"] == "https_only":
            result.update({
                "vulnerable": False, "verdict": "Pass" if alive else "Cannot Determine",
                "https_alive": alive,
                "reason": (f"Plain HTTP actively refuses in favour of HTTPS "
                           f"({t['detail'][:140]}); HTTPS is "
                           f"{'reachable' if alive else 'not confirmed'}"),
            })
            return result
        https_note = ("reachable" if alive else
                      "also unreachable, so the host itself may be down")
        result.update({
            "vulnerable": False,
            "verdict": "Pass" if alive else "Cannot Determine",
            "https_alive": alive,
            "reason": f"Plain HTTP not served ({t['detail'][:140]}); HTTPS is {https_note}",
        })
        return result

    if t["outcome"] == "gone":
        # check_insecure_transport.py: a 404 on the flagged path may mean the
        # path retired. Verify via the HTTPS twin and the plain-HTTP root.
        _, _, body_https, err_https = raw_get(f"https://{host}/", timeout, insecure)
        https_ok = not err_https and not is_challenge(body_https)
        root = trace_http(f"http://{host}/", timeout, insecure)
        if root["outcome"] == "served":
            result.update({
                "vulnerable": True, "verdict": "Fail",
                "reason": (f"Flagged path returned {t['detail'][:80]} but the "
                           "plain-HTTP root serves app content anyway"),
            })
            return result
        if https_ok:
            result.update({
                "vulnerable": False, "verdict": "Pass",
                "reason": (f"Path not served over HTTP ({t['detail'][:100]}) - "
                           "assumption is the app moved to HTTPS (https twin "
                           "reachable). If the detection followed this exact "
                           "path, treat as fixed"),
            })
            return result
        result.update({"vulnerable": False, "verdict": "Cannot Determine",
                       "reason": f"{t['detail']}; https twin not confirmed"})
        return result

    if t["outcome"] == "offhost":
        result.update({
            "vulnerable": False, "verdict": "Cannot Determine",
            "reason": f"Plain HTTP redirects off-host: {t['detail']}",
        })
        return result

    result.update({
        "vulnerable": False, "verdict": "Cannot Determine",
        "reason": t["detail"],
    })
    return result


def main(argv):
    if len(argv) < 2:
        print(json.dumps({"status": "error", "error": "Missing target"}))
        return 1
    opts = parse_args(argv[1:])
    try:
        print(json.dumps(scan(opts["target"], opts["timeout"], opts["insecure"]), indent=2))
        return 0
    except Exception as e:
        print(json.dumps({"status": "error", "target": opts["target"],
                          "error": str(e)}, indent=2))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))