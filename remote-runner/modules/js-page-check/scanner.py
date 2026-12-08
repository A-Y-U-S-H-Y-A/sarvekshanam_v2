import json
import re
import sys

from playwright.sync_api import sync_playwright

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36")

SENSITIVE_TYPES = {"password", "text", "email", "tel", "number"}
SAFE_AC = {"off", "false", "new-password"}
TRACKERS = ("_ga", "_gid", "_gat", "_fbp", "_fbc", "_gcl_", "_uet", "_hjid",
            "_hjsession", "__utm", "_pinterest", "_pin_", "_dc_gtm_", "fr")
CONSENT_NAMES = ("cookieconsent", "cookie_consent", "consent", "optanonconsent",
                 "didomi", "osano", "cookiebot", "cmps", "gdpr", "oneTrust")

BLOCK_MARKERS = ("_incapsula_resource", "/cdn-cgi/challenge",
                 "verifying you are human", "captcha", "just a moment",
                 "access denied", "attention required", "cf-browser-verification")

DOM_JS = """() => {
  const inputs = Array.from(document.querySelectorAll('input, textarea, select')).map(e => ({
    tag: e.tagName.toLowerCase(),
    type: (e.getAttribute('type') || (e.tagName === 'TEXTAREA' ? 'textarea' : 'text')).toLowerCase(),
    name: (e.getAttribute('name') || e.getAttribute('id') || '').slice(0, 60),
    autocomplete: (e.getAttribute('autocomplete') || '').slice(0, 40),
    form_autocomplete: (e.form && e.form.getAttribute('autocomplete') || '').slice(0, 40)
  }));
  const v = (fn) => { try { return String(fn()); } catch (e) { return ''; } };
  return {
    url: location.href,
    title: (document.title || '').slice(0, 120),
    ready_state: document.readyState,
    body_len: (document.body && document.body.innerText || '').length,
    body_excerpt: (document.body && document.body.innerText || '').slice(0, 6000),
    inputs: inputs.slice(0, 40),
    scripts: document.scripts.length,
    libs: {
      jquery: v(() => window.jQuery && window.jQuery.fn && window.jQuery.fn.jquery ||
                         window.$ && window.$.fn && window.$.fn.jquery),
      angular: v(() => window.angular && (window.angular.version && window.angular.version.full || window.angular.version)),
      moment: v(() => window.moment && window.moment.version),
      dompurify: v(() => window.DOMPurify && window.DOMPurify.version),
      underscore: v(() => window._ && window._.VERSION)
    }
  };
}"""


def parse_args(argv):
    opts = {"target": "", "timeout": 20, "wait_ms": 5000}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--timeout" and i + 1 < len(argv):
            opts["timeout"] = int(argv[i + 1]); i += 2; continue
        if a == "--wait-ms" and i + 1 < len(argv):
            opts["wait_ms"] = int(argv[i + 1]); i += 2; continue
        if not a.startswith("--") and not opts["target"]:
            opts["target"] = a
        i += 1
    return opts


def normalise_url(u):
    u = (u or "").strip()
    if u and not re.match(r"^https?://", u, re.I):
        u = "https://" + u
    return u


def ver_tuple(s):
    if not s:
        return None
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", str(s))
    return tuple(int(x or 0) for x in m.groups()) if m else None


def lib_risk(dom):
    risks = []
    jq = ver_tuple(dom["libs"].get("jquery"))
    if jq and jq < (3, 5, 0):
        risks.append(f"jQuery {dom['libs']['jquery']} (< 3.5.0)")
    ang = ver_tuple(dom["libs"].get("angular"))
    if ang and ang[0] == 1:
        risks.append(f"AngularJS {dom['libs']['angular']} (1.x EOL)")
    mom = ver_tuple(dom["libs"].get("moment"))
    if mom and mom < (2, 29, 4):
        risks.append(f"Moment.js {dom['libs']['moment']} (< 2.29.4)")
    pur = ver_tuple(dom["libs"].get("dompurify"))
    if pur and pur < (2, 4, 0):
        risks.append(f"DOMPurify {dom['libs']['dompurify']} (< 2.4.0)")
    und = ver_tuple(dom["libs"].get("underscore"))
    if und and und < (1, 12, 1):
        risks.append(f"Underscore {dom['libs']['underscore']} (< 1.12.1)")
    return risks


def scan(url, timeout, wait_ms):
    out = {"status": "success", "target": url}
    with sync_playwright() as pw:
        browser = None
        for channel in ("msedge", "chrome", None):
            try:
                browser = pw.chromium.launch(headless=True, channel=channel,
                                             args=["--no-sandbox",
                                                   "--disable-dev-shm-usage"])
                break
            except Exception:
                continue
        if browser is None:
            return {"status": "error", "target": url,
                    "error": "No usable Chromium-based browser (needs Edge/Chrome)"}
        try:
            ctx = browser.new_context(ignore_https_errors=True,
                                      user_agent=UA,
                                      java_script_enabled=True,
                                      viewport={"width": 1280, "height": 800})
            ctx.route("**/*", lambda route: route.abort()
                      if route.request.resource_type in ("image", "media", "font")
                      else route.continue_())
            page = ctx.new_page()
            nav_error = ""
            try:
                resp = page.goto(url, wait_until="domcontentloaded",
                                 timeout=timeout * 1000)
                out["http_status"] = resp.status if resp else None
            except Exception as e:
                nav_error = f"{type(e).__name__}: {str(e)[:150]}"
            page.wait_for_timeout(wait_ms)
            dom = page.evaluate(DOM_JS)
            cookies = ctx.cookies()
            out["nav_error"] = nav_error or None
            out["final_url"] = dom.get("url")
            out["title"] = dom.get("title")
            out["body_len"] = dom.get("body_len")
            out["scripts"] = dom.get("scripts")
            out["js_enabled"] = True
            out["libs"] = {k: v for k, v in dom.get("libs", {}).items() if v and v != "undefined"}
        finally:
            browser.close()

    body = dom.get("body_excerpt", "")
    blocked = any(m in body.lower() for m in BLOCK_MARKERS) and dom.get("body_len", 0) < 5000
    if blocked:
        out.update({"verdict": "Blocked", "vulnerable": False,
                    "reason": "WAF/bot challenge page - JS state is inconclusive"})
        return out

    # --- cookie flags ---
    cookie_findings = []
    for c in cookies:
        miss = []
        if not c.get("secure"):
            miss.append("Secure")
        if not c.get("httpOnly"):
            miss.append("HttpOnly")
        if miss:
            cookie_findings.append({"name": c.get("name"), "missing": miss})
    out["cookies_total"] = len(cookies)
    out["cookie_names"] = [c.get("name") for c in cookies][:40]
    out["cookies_missing_flags"] = cookie_findings[:20]
    out["cookies_verdict"] = "Fail" if cookie_findings else (
        "Pass" if cookies else "Not Applicable")

    # --- consent ---
    names = [(c.get("name") or "").lower() for c in cookies]
    trackers = [n for n in names if any(n.startswith(t) for t in TRACKERS)]
    consent = [n for n in names if any(t in n for t in CONSENT_NAMES)]
    cmp_in_dom = any(m in body.lower() for m in
                     ("cookiebot", "onetrust", "iubenda", "didomi", "termly",
                      "trustarc", "Osano", "consentmanager"))
    out["tracking_cookies"] = trackers
    out["consent_cookies"] = consent
    out["cmp_in_dom"] = cmp_in_dom
    if trackers:
        out["consent_verdict"] = "Fail"
    elif cookies:
        out["consent_verdict"] = "Pass" if (consent and not trackers) else "Not Applicable"
    else:
        out["consent_verdict"] = "Not Applicable"

    # --- sensitive inputs rendered by JS ---
    bad_inputs = []
    sensitive_seen = []
    for inp in dom.get("inputs", []):
        if inp["type"] not in SENSITIVE_TYPES:
            continue
        sensitive_seen.append(inp["name"] or f"<{inp['type']}>")
        ac = (inp.get("autocomplete") or inp.get("form_autocomplete") or "").lower()
        if ac not in SAFE_AC:
            bad_inputs.append({"field": inp["name"], "type": inp["type"],
                               "autocomplete": inp.get("autocomplete") or None})
    out["sensitive_inputs"] = sensitive_seen[:20]
    out["inputs_missing_autocomplete"] = bad_inputs[:20]
    out["autocomplete_verdict"] = "Fail" if bad_inputs else (
        "Pass" if sensitive_seen else "Not Applicable")

    # --- runtime library versions ---
    risks = lib_risk(dom)
    out["vulnerable_libraries"] = risks
    out["libs_verdict"] = "Fail" if risks else (
        "Pass" if out["libs"] else "Not Applicable")

    verdicts = [out["cookies_verdict"], out["consent_verdict"],
                out["autocomplete_verdict"], out["libs_verdict"]]
    if "Fail" in verdicts:
        out["verdict"], out["vulnerable"] = "Fail", True
        out["reason"] = "JS-loaded state shows: " + ", ".join(
            n for n, v in (("missing cookie flags", out["cookies_verdict"] == "Fail"),
                           ("tracking cookies without consent", out["consent_verdict"] == "Fail"),
                           ("sensitive inputs without autocomplete protection", out["autocomplete_verdict"] == "Fail"),
                           ("known-vulnerable JS library versions", out["libs_verdict"] == "Fail")) if v)
    elif "Pass" in verdicts:
        out["verdict"], out["vulnerable"] = "Pass", False
        out["reason"] = "JS-loaded state available; no finding in applicable checks"
    else:
        out["verdict"], out["vulnerable"] = "Not Applicable", False
        out["reason"] = "No cookies, sensitive inputs or identifiable JS libraries after script execution"
    return out


def main(argv):
    if len(argv) < 2:
        print(json.dumps({"status": "error", "error": "Missing target"}))
        return 1
    opts = parse_args(argv[1:])
    url = normalise_url(opts["target"])
    try:
        print(json.dumps(scan(url, opts["timeout"], opts["wait_ms"]), indent=2))
        return 0
    except Exception as e:
        print(json.dumps({"status": "error", "target": url,
                          "error": f"{type(e).__name__}: {e}"}, indent=2))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
