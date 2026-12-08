import json
import random
import re
import sys
import time

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

REQUIRED_HTTP = ["x-frame-options", "x-content-type-options",
                 "content-security-policy", "referrer-policy"]
REQUIRED_HTTPS_EXTRA = ["strict-transport-security"]

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

HTTPS_PORTS = {443, 8443, 7443, 9443, 8444, 6443, 1443, 4343, 4443, 444,
               1444, 5986, 8090, 8093, 8110, 8111, 8040, 8080, 8081, 9090,
               990, 1311, 1501, 5555, 51106}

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
    opts = {"target": "", "timeout": 15, "retries": 2, "insecure": False}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--timeout":
            opts["timeout"] = int(argv[i + 1]) if i + 1 < len(argv) else 15
            i += 2
            continue
        if a == "--retries":
            opts["retries"] = int(argv[i + 1]) if i + 1 < len(argv) else 2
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


def split_host_port(target):
    t = (target or "").strip()
    t = re.sub(r"^https?://", "", t, flags=re.I).split("/")[0]
    if t.startswith("["):
        host, _, rest = t[1:].partition("]")
        port = int(rest[1:]) if rest.startswith(":") and rest[1:].isdigit() else None
        return host, port
    if t.count(":") == 1:
        host, _, p = t.partition(":")
        return host, int(p) if p.isdigit() else None
    return t, None


def candidate_urls(target):
    host, port = split_host_port(target)
    if not host:
        return []
    if port == 80:
        # port 80 speaks http
        return [f"http://{host}:{port}/"]
    if port:
        first = "https" if port in HTTPS_PORTS else "http"
        second = "http" if first == "https" else "https"
        return [f"{first}://{host}:{port}/", f"{second}://{host}:{port}/"]
    return [f"https://{host}/", f"http://{host}/"]


def try_fetch(url, timeout, retries, insecure):
    last = None
    for attempt in range(retries + 1):
        try:
            r = requests.get(url, timeout=timeout, verify=not insecure,
                             allow_redirects=True,
                             headers={"User-Agent": UA,
                                      "Accept": "text/html,*/*;q=0.8"})
            if r.status_code in (429, 503) and attempt < retries:
                try:
                    wait = float(r.headers.get("Retry-After", "") or 2 ** attempt)
                except ValueError:
                    wait = float(2 ** attempt)
                last = r
                time.sleep(min(wait, 30.0) + random.uniform(0, 1.0))
                continue
            return r
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            if attempt >= retries:
                raise
            last = None
            time.sleep(float(2 ** attempt) + random.uniform(0, 1.0))
    if isinstance(last, requests.Response):
        return last
    raise RuntimeError("no response")


def scan(url, timeout, retries, insecure):
    resp = try_fetch(url, timeout, retries, insecure)
    hdrs = {k.lower(): v for k, v in resp.headers.items()}
    requested_https = url.lower().startswith("https://")
    scheme = "https" if resp.url.lower().startswith("https") else "http"

    required = list(REQUIRED_HTTP)
    # STS is required whenever the requested scheme OR the final URL is
    # https (check_http_headers.py, line "scheme == 'https' or r.url ...").
    if scheme == "https" or requested_https:
        required += REQUIRED_HTTPS_EXTRA

    missing = [h for h in required if not str(hdrs.get(h, "")).strip()]
    present = [h for h in required if h not in missing]
    extra = {k: hdrs[k] for k in ("x-xss-protection", "permissions-policy")
             if k in hdrs}

    base = {
        "status": "success",
        "target": url,
        "final_url": resp.url,
        "http_status": resp.status_code,
        "scheme": scheme,
        "required_headers": required,
        "present_headers": present,
        "missing_headers": missing,
        "missing_count": len(missing),
        "other_headers": extra,
        "server": hdrs.get("server", ""),
    }

    # A WAF/challenge page strips the headers we are auditing - scoring it as a
    # failure would report a false positive against the origin.
    if is_blocked(resp.status_code, resp.text):
        base.update({
            "vulnerable": False,
            "verdict": "Blocked",
            "reason": (f"HTTP {resp.status_code} returned a bot-protection / WAF "
                       "challenge, so header presence is not conclusive"),
        })
        return base

    base.update({
        "vulnerable": bool(missing),
        "verdict": "Fail" if missing else "Pass",
        "reason": (f"Missing {len(missing)} required header(s): {', '.join(missing)}"
                   if missing else "All required security headers are present"),
    })
    return base


def main(argv):
    if len(argv) < 2:
        print(json.dumps({"status": "error", "error": "Missing target"}))
        return 1
    opts = parse_args(argv[1:])
    target = opts["target"]
    last_err = ""
    for url in candidate_urls(target):
        try:
            print(json.dumps(scan(url, opts["timeout"], opts["retries"],
                                  opts["insecure"]), indent=2))
            return 0
        except requests.exceptions.SSLError as e:
            last_err = f"TLS failure at {url}: {e}"
        except requests.exceptions.RequestException as e:
            last_err = f"{type(e).__name__} at {url}: {e}"
        except Exception as e:
            last_err = f"{type(e).__name__} at {url}: {e}"
    print(json.dumps({"status": "error", "target": target,
                      "error": f"No HTTP(S) response. {last_err}"}, indent=2))
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))