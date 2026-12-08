import json
import re
import sys
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import requests
import urllib3

import vv_common

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

SAFE_AUTOCOMPLETE = {"off", "false", "new-password"}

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

# search is not a sensitive field; don't flag it (FP source)
SENSITIVE_TYPES = {"password", "text", "email", "tel", "number"}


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


def is_blocked(status, html):
    if status not in BLOCK_STATUSES:
        return False
    return any(m in (html or "")[:200000].lower() for m in BLOCK_MARKERS)


class CrawlParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.form_stack = []
        self.inputs = []
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        d = {k.lower(): (v or "") for k, v in attrs}
        if t == "form":
            self.form_stack.append([d.get("action", ""), d.get("autocomplete", "")])
        elif t == "input":
            itype = (d.get("type", "") or "").strip().lower()
            if itype in SENSITIVE_TYPES:
                snippet = (d.get("name", "") or d.get("id", "") or f"<{itype}>")[:60]
                form_ac = self.form_stack[-1][1] if self.form_stack else ""
                form_action = self.form_stack[-1][0] if self.form_stack else ""
                self.inputs.append((itype, d.get("autocomplete", ""), form_ac,
                                    snippet, form_action))
        elif t == "a" and d.get("href"):
            self.hrefs.append(d.get("href"))

    def handle_endtag(self, tag):
        if tag.lower() == "form" and self.form_stack:
            self.form_stack.pop()


def action_path(action, page_url):
    try:
        a = (action or "").strip()
        if not a or a.startswith("#"):
            return urlparse(page_url).path or "/"
        return urlparse(urljoin(page_url, a)).path or "/"
    except Exception:
        return ""


def eval_autocomplete(html, page_url):
    p = CrawlParser()
    try:
        p.feed(html or "")
    except Exception:
        pass
    findings = []
    for itype, input_ac, form_ac, snippet, form_action in p.inputs:
        ia = (input_ac or "").strip().lower()
        fa = (form_ac or "").strip().lower()
        if ia in SAFE_AUTOCOMPLETE or fa in SAFE_AUTOCOMPLETE:
            continue
        findings.append({
            "input_type": itype,
            "field": snippet,
            "input_autocomplete": input_ac[:40],
            "form_autocomplete": form_ac[:40],
            "form_action": action_path(form_action, page_url),
        })
    return findings, len(p.inputs)


def scan(url, timeout, insecure):
    # check_sensitive_autocomplete.py ladder: https -> legacy-TLS retry -> http sibling.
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
                       f"(last error {err}), so its forms are unknown"),
        }
    ctype = resp.headers.get("Content-Type", "")
    html = resp.text[:400000]

    base = {
        "status": "success",
        "target": url,
        "final_url": resp.url,
        "http_status": resp.status_code,
        "replay": how if how in ("legacy-tls-retry", "http-failover") else "direct",
        "content_type": ctype.split(";")[0].strip(),
    }

    if is_blocked(resp.status_code, html):
        base.update({
            "vulnerable": False,
            "verdict": "Blocked",
            "reason": (f"HTTP {resp.status_code} returned a bot-protection / WAF "
                       "challenge, so form content is not conclusive"),
        })
        return base

    if "html" not in ctype.lower():
        base.update({
            "vulnerable": False,
            "verdict": "Not Applicable",
            "reason": f"Response is {ctype or 'unknown'}, not an HTML page",
            "inputs_found": 0,
            "findings": [],
        })
        return base

    findings, total = eval_autocomplete(html, resp.url)
    base.update({
        "inputs_found": total,
        "findings": findings[:25],
        "findings_count": len(findings),
        "vulnerable": bool(findings),
        "verdict": "Fail" if findings else ("Pass" if total else "Not Applicable"),
        "reason": (f"{len(findings)} of {total} sensitive input(s) have no "
                   "autocomplete=\"off\"/\"new-password\"" if findings else
                   (f"All {total} sensitive input(s) disable autocomplete" if total
                    else "No sensitive form inputs were found on this page")),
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