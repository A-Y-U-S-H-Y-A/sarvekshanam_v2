import json
import re
import sys
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import requests
import urllib3

import vv_common

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

REDIRECTS = {301, 302, 303, 307, 308}
MAX_HOPS = 8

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

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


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


def split_url(u):
    t = (u or "").strip()
    if not t:
        return "", ""
    if not re.match(r"^https?://", t, re.I):
        t = "https://" + t
    p = urlparse(t)
    path = p.path or "/"
    if p.query:
        path += "?" + p.query
    return p.netloc, path


def is_blocked(status, html):
    if status not in BLOCK_STATUSES:
        return False
    return any(m in (html or "")[:200000].lower() for m in BLOCK_MARKERS)


class PwParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.n_pw = 0
        self.n_inputs = 0
        self.ex = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "input":
            return
        d = {k.lower(): (v or "") for k, v in attrs}
        self.n_inputs += 1
        if (d.get("type", "") or "").strip().lower() == "password":
            self.n_pw += 1
            if len(self.ex) < 3:
                self.ex.append((d.get("name", "") or d.get("id", "") or "<password>")[:40])


def count_pw(html):
    p = PwParser()
    try:
        p.feed(html or "")
    except Exception:
        pass
    return p.n_pw, p.n_inputs, p.ex


def raw_get(url, timeout, insecure):
    # vv_common.try_fetch: 429/503 Retry-After backoff + conn retries, as in
    # validated checks (a rate-limited page parses as "no form" otherwise).
    try:
        r = vv_common.try_fetch(url, timeout=timeout, insecure=insecure,
                                allow_redirects=False)
        return r.status_code, r.headers, r.text, ""
    except requests.exceptions.SSLError as e:
        return 0, {}, "", f"TLS failure: {e}"
    except requests.exceptions.RequestException as e:
        return 0, {}, "", f"{type(e).__name__}: {e}"
    except Exception as e:
        return 0, {}, "", f"{type(e).__name__}: {e}"


def trace_chain(scheme, host, path, timeout, insecure):
    steps = []
    seen = set()
    cur = f"{scheme}://{host}{path}"
    for _ in range(MAX_HOPS + 1):
        if cur in seen:
            steps.append({"url": cur, "loop": True})
            break
        seen.add(cur)
        status, hdrs, body, err = raw_get(cur, timeout, insecure)
        if err:
            steps.append({"url": cur, "error": err})
            break
        loc = (hdrs.get("Location") or "").strip()
        if status in REDIRECTS and loc:
            dest = loc if loc.lower().startswith("http") else urljoin(cur, loc)
            steps.append({"url": cur, "status": status, "location": dest[:150]})
            cur = dest
            continue
        n_pw, n_in, ex = count_pw(body)
        steps.append({"url": cur, "status": status, "password_inputs": n_pw,
                      "total_inputs": n_in, "field_names": ex,
                      "blocked": is_blocked(status, body)})
        break
    return steps


def basic_auth_over_http(host, path, timeout):
    """One no-redirect probe of the plain-HTTP entry point: is it a Basic-auth
    challenge (cleartext credentials)? Returns (challenged, www_authenticate, status)."""
    try:
        r = requests.get(f"http://{host}{path}", timeout=timeout,
                         allow_redirects=False,
                         headers={"User-Agent": UA, "Accept": "*/*"})
        wa = r.headers.get("WWW-Authenticate", "")
        return (r.status_code == 401 and "basic" in wa.lower()), wa[:120], r.status_code
    except Exception as e:
        return None, f"{type(e).__name__}: {e}", None


def scan(target, timeout, insecure):
    host, path = split_url(target)
    if not host:
        raise ValueError(f"Could not parse target: {target!r}")

    http_steps = trace_chain("http", host, path, timeout, insecure)
    https_steps = trace_chain("https", host, path, timeout, insecure)

    # Only a password field served by an actual http:// hop counts. The plain-HTTP
    # chain often upgrades to https:// via redirect, and a form reached *after*
    # that upgrade never travels in cleartext.
    pw_steps = [s for s in http_steps
                if s.get("password_inputs")
                and s.get("url", "").lower().startswith("http://")]
    final_http = http_steps[-1] if http_steps else {}
    final_https = https_steps[-1] if https_steps else {}

    result = {
        "status": "success",
        "target": target,
        "host": host,
        "path": path,
        "http_chain": http_steps,
        "https_chain": https_steps,
    }

    if any(s.get("blocked") for s in http_steps + https_steps):
        result.update({
            "vulnerable": False, "verdict": "Blocked",
            "reason": "A WAF/bot-protection challenge answered the request",
        })
        return result

    if final_http.get("loop"):
        result.update({
            "vulnerable": False, "verdict": "Cannot Determine",
            "reason": "Redirect loop over plain HTTP",
        })
        return result

    if pw_steps:
        result.update({
            "vulnerable": True, "verdict": "Fail",
            "password_fields_over_http": [s.get("field_names") for s in pw_steps],
            "reason": (f"Password field served over plain HTTP at "
                       f"{pw_steps[0].get('url')}"),
        })
        return result

    # Merged basic-auth-over-http-check: Basic challenge on the
    # plain-HTTP entry point means cleartext credentials.
    basic_challenged, basic_wa, basic_status = basic_auth_over_http(host, path, timeout)
    if basic_challenged:
        result.update({
            "vulnerable": True, "verdict": "Fail",
            "basic_auth_over_http": True,
            "www_authenticate": basic_wa,
            "http_status": basic_status,
            "reason": ("HTTP 401 Basic challenge on the plain-HTTP entry "
                       "point - credentials travel cleartext"),
        })
        return result
    if basic_wa is not None:
        result["basic_auth_over_http"] = {"challenged": False,
                                          "http_status": basic_status,
                                          "www_authenticate": basic_wa}

    if final_http.get("error"):
        # check_password_over_http.py: verdict Pass only when the plain-HTTP
        # listener ACTIVELY refuses (HTTP service disabled). Timeouts/DNS
        # failures are indistinguishable from a filtered segment that still
        # serves the form on some other path - never certify those clean.
        err = final_http["error"]
        refused = any(k in err for k in ("refused", "Reset", "Errno 111",
                                         "Errno 10061", "Connection aborted"))
        result.update({
            "vulnerable": False,
            "verdict": "Pass" if refused and final_https.get("password_inputs")
                       else "Cannot Determine",
            "reason": (f"Plain HTTP not served ({err[:120]}) - credentials "
                       "cannot traverse it" if refused else
                       f"Plain HTTP transport error ({err[:120]}) - network "
                       "reached it?"),
        })
        return result

    if final_https.get("password_inputs"):
        upgraded = final_http.get("url", "").lower().startswith("https://")
        result.update({
            "vulnerable": False, "verdict": "Pass",
            "reason": ("The plain-HTTP entry point redirects to HTTPS before "
                       "serving any password field"
                       if upgraded else
                       "HTTP entry point never exposes a password field; the form "
                       "is only reachable over HTTPS"),
        })
        return result

    result.update({
        "vulnerable": False, "verdict": "Not Applicable",
        "reason": "No password input found on either the HTTP or HTTPS page",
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