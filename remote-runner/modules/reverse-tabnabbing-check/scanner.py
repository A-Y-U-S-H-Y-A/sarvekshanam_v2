import json
import re
import sys
from html.parser import HTMLParser

import requests
import urllib3

import vv_common

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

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

NON_HTML_CTYPES = ("application/json", "application/xml", "text/xml",
                   "text/plain", "application/octet-stream", "application/pdf",
                   "application/javascript", "text/javascript")

ANCHOR_RE = re.compile(r"<a\b[^<>]*?target\s*=\s*[\"']?\s*_blank\s*[\"']?[^<>]*>", re.I)
REL_RE = re.compile(r"rel\s*=\s*[\"']([^\"']*)[\"']", re.I)
HREF_RE = re.compile(r"href\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))", re.I)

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


def is_non_html_page(ctype, html):
    ct = (ctype or "").split(";")[0].strip().lower()
    if ct and (ct in NON_HTML_CTYPES or ct.startswith(("image/", "font/",
                                                       "audio/", "video/"))):
        return True
    body = (html or "").strip()
    if not body:
        return False
    return "<" not in body and ">" not in body


class AnchorParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.anchors = []
        self.hrefs = []
        self.base_target = ""

    def handle_starttag(self, tag, attrs):
        tl = tag.lower()
        d = {k.lower(): (v or "") for k, v in attrs}
        if tl == "base" and d.get("target", "") and not self.base_target:
            self.base_target = d.get("target", "")
            return
        if tl != "a":
            return
        self.anchors.append((d.get("href", ""), d.get("target", ""), d.get("rel", "")))
        if d.get("href"):
            self.hrefs.append(d.get("href"))

    def handle_endtag(self, tag):
        return


def eval_tabnabbing(html):
    p = AnchorParser()
    try:
        p.feed(html or "")
    except Exception:
        pass

    total_blank = 0
    vuln = []
    seen = set()
    for href, target, rel in p.anchors:
        if (target or "").strip().lower() != "_blank":
            continue
        total_blank += 1
        key = ((href or "").strip().lower(), (rel or "").strip().lower())
        seen.add(key)
        if "noopener" not in set((rel or "").strip().lower().split()):
            vuln.append({"href": href[:120], "rel": (rel or "")[:60], "via": "parser"})

    for m in ANCHOR_RE.finditer(html or ""):
        tag = m.group(0)
        rm = REL_RE.search(tag)
        rel = rm.group(1) if rm else ""
        hm = HREF_RE.search(tag)
        href = (hm.group(1) or hm.group(2) or hm.group(3)) if hm else ""
        key = ((href or "").strip().lower(), (rel or "").strip().lower())
        if key in seen:
            continue
        seen.add(key)
        total_blank += 1
        if "noopener" in set((rel or "").strip().lower().split()):
            continue
        vuln.append({"href": (href[:120] or "?") + " [regex]", "rel": (rel or "")[:60],
                      "via": "regex"})

    base_blank = (p.base_target or "").strip().lower() == "_blank"
    if base_blank:
        for href, target, rel in p.anchors:
            if (target or "").strip().lower() == "_blank":
                continue
            if "noopener" in set((rel or "").strip().lower().split()):
                continue
            vuln.append({"href": href[:120], "rel": ((rel or "")[:60] + " [via-base]").strip(),
                          "via": "base"})

    return vuln, total_blank, len(p.anchors), p.base_target


def scan(url, timeout, insecure):
    # check_reverse_tabnabbing.py ladder: https -> legacy-TLS retry -> http sibling.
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
                       f"(last error {err}), so its anchors are unknown"),
        }
    ctype = resp.headers.get("Content-Type", "")
    html = resp.text[:500000]

    base = {
        "status": "success",
        "target": url,
        "final_url": resp.url,
        "http_status": resp.status_code,
        "replay": how if how in ("legacy-tls-retry", "http-failover") else "direct",
        "content_type": ctype.split(";")[0].strip(),
    }

    # check_reverse_tabnabbing.py: 5xx / empty bodies are not usable evidence.
    if resp.status_code >= 500:
        base.update({
            "vulnerable": False, "verdict": "Cannot Determine",
            "reason": f"HTTP {resp.status_code} server error - anchors cannot be judged",
        })
        return base
    if not resp.text.strip():
        base.update({
            "vulnerable": False, "verdict": "Cannot Determine",
            "reason": f"HTTP {resp.status_code} answered with an empty body",
        })
        return base

    if is_blocked(resp.status_code, html):
        base.update({
            "vulnerable": False, "verdict": "Blocked",
            "reason": (f"HTTP {resp.status_code} returned a bot-protection / WAF "
                       "challenge, so anchors are not conclusive"),
        })
        return base

    if is_non_html_page(ctype, html):
        base.update({
            "vulnerable": False, "verdict": "Not Applicable",
            "reason": "Response is not an HTML page",
            "anchors_total": 0, "blank_targets": 0, "findings": [],
        })
        return base

    vuln, total_blank, total_anchors, base_target = eval_tabnabbing(html)
    # check_reverse_tabnabbing.py: an HTML page with zero anchors may be a JS
    # shell that renders anchors client-side - do not certify it clean.
    if not total_anchors and "<script" in html.lower():
        base.update({
            "anchors_total": 0, "blank_targets": 0, "base_target": base_target,
            "vulnerable": False, "verdict": "Cannot Determine",
            "reason": "HTML page has no anchors in the source but contains "
                      "scripts - anchors may be rendered client-side; a "
                      "browser render is needed",
        })
        return base
    base.update({
        "anchors_total": total_anchors,
        "blank_targets": total_blank,
        "base_target": base_target,
        "findings": vuln[:25],
        "findings_count": len(vuln),
        "vulnerable": bool(vuln),
        "verdict": "Fail" if vuln else ("Pass" if total_anchors else "Not Applicable"),
        "reason": (f"{len(vuln)} anchor(s) open in a new tab without rel=\"noopener\""
                   if vuln else
                   (f"All {total_blank} new-tab anchor(s) carry rel=\"noopener\""
                    if total_anchors else "No anchors were found on this page")),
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