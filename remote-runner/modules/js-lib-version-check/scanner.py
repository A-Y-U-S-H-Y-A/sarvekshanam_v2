import json
import re
import sys
import urllib.parse

import requests

import vv_common

# min_fixed: first version not affected by the known fixed ranges used for the verdict.
# keep conservative: flag only clearly EOL/vulnerable majors & well-known fixed points.
LIB_RULES = {
    "jquery": {
        "page": [r"jquery(?:[.-]min)?[-.]v?(\d+\.\d+\.\d+)(?:\.min)?\.js",
                 r"jQuery JavaScript Library v(\d+\.\d+\.\d+)",
                 r"jQuery v(\d+\.\d+\.\d+)",
                 r"jquery/(\d+\.\d+\.\d+)/jquery",
                 r"libs/jquery/(\d+\.\d+\.\d+)"],
        "file": [r"jQuery JavaScript Library v(\d+\.\d+\.\d+)",
                 r"jQuery v(\d+\.\d+\.\d+)",
                 r"/\*! jQuery v(\d+\.\d+\.\d+)"],
        "min_fixed": (3, 5, 0),
        "note": "jQuery < 3.5.0 (CVE-2019-11358 / CVE-2020-11022/11023); 1.x and 2.x are EOL",
    },
    "jquery-ui": {
        "page": [r"jquery[-.]ui(?:[-.]min)?[-.]v?(\d+\.\d+\.\d+)",
                 r"jQuery UI (?:- )?v?(\d+\.\d+\.\d+)",
                 r"jquery-ui(?:\.min)?\.js[^\"']*\bver=(\d+\.\d+\.\d+)",
                 r"jquery-ui/(\d+\.\d+\.\d+)/",
                 r"jquery\.ui[^\"']*?(\d+\.\d+\.\d+)"],
        "file": [r"jQuery UI (?:- )?(?:v )?(\d+\.\d+\.\d+)"],
        "min_fixed": (1, 13, 2),
        "note": "jQuery UI < 1.13.2",
    },
    "jquery-mobile": {
        "page": [r"jquery[.-]mobile[-.]v?(\d+\.\d+\.\d+)",
                 r"jQuery Mobile v?(\d+\.\d+\.\d+)",
                 r"jquery\.mobile/(\d+\.\d+\.\d+)/"],
        "file": [r"jQuery Mobile (?:v )?(\d+\.\d+\.\d+)"],
        "min_fixed": (9, 9, 9),   # no fixed release; 1.4.5 (2014) is the last ever
        "note": "jQuery Mobile is EOL at 1.4.5 (2014)",
    },
    "angularjs": {
        "page": [r"angular(?:\.min)?(?:[-.]|%20|\?v=)v?(1\.\d+\.\d+)",
                 r"AngularJS v?(1\.\d+\.\d+)",
                 r"angularjs/(1\.\d+\.\d+)/",
                 r"version:\s*['\"]1\.\d+\.\d+['\"]"],
        "file": [r"AngularJS v?(1\.\d+\.\d+)",
                 r"version:\s*['\"]1\.\d+\.\d+['\"]",
                 r"version\s*=\s*['\"]1\.\d+\.\d+['\"]"],
        "min_fixed": (9, 9, 9),   # all 1.x EOL since Jan 2022
        "note": "AngularJS 1.x is End of Life (Jan 2022)",
    },
    "bootstrap": {
        "page": [r"bootstrap(?:[.-]min)?[-.]v?(\d+\.\d+\.\d+)",
                 r"Bootstrap v(\d+\.\d+\.\d+)",
                 r"bootstrap/(\d+\.\d+\.\d+)/bootstrap",
                 r"twitter-bootstrap/(\d+\.\d+\.\d+)/"],
        "file": [r"Bootstrap v(\d+\.\d+\.\d+)"],
        "min_fixed": (3, 4, 1),   # <=3.x; separately 4.x < 4.3.1 handled below
        "note": "Bootstrap < 3.4.1 (XSS, CVE-2019-8331); 4.x < 4.3.1 also affected",
    },
    "moment": {
        "page": [r"moment(?:[.-]min)?[-.]v?(\d+\.\d+\.\d+)",
                 r"moment(?:\.min)?\.js[^\"']*\bver?=(\d+\.\d+\.\d+)",
                 r"Moment\.js (?:v )?(\d+\.\d+\.\d+)",
                 r"moment/(\d+\.\d+\.\d+)/"],
        "file": [r"version\s*:\s*(\d+\.\d+\.\d+)"],
        "min_fixed": (2, 29, 4),
        "note": "Moment.js < 2.29.4 (CVE-2022-24785 / CVE-2022-31129)",
    },
    "dompurify": {
        "page": [r"purify(?:[.-]min)?(?:[-.]|%20|\?v?=)v?(\d+\.\d+\.\d+)",
                 r"DOMPurify (?:v )?(\d+\.\d+\.\d+)"],
        "file": [r"DOMPurify (?:v )?(\d+\.\d+\.\d+)",
                 r"version:\s*['\"](\d+\.\d+\.\d+)['\"]"],
        "min_fixed": (2, 4, 0),
        "note": "DOMPurify < 2.4.0 (known bypasses)",
    },
    "underscore": {
        "page": [r"underscore(?:[.-]min)?[-.]v?(\d+\.\d+\.\d+)",
                 r"Underscore\.js (1\.\d+\.\d+)",
                 r"underscore(?:\.min)?\.js[^\"']*\bver=(1\.\d+\.\d+)"],
        "file": [r"Underscore\.js (?:v )?(1\.\d+\.\d+)"],
        "min_fixed": (1, 12, 1),
        "note": "Underscore.js < 1.12.1 (CVE-2021-23358)",
    },
}

SCRIPT_SRC_RE = re.compile(r"<script[^>]+src\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)
LIB_HINT_RE = re.compile(
    r"jquery(?:[-_.]?ui|[-_.]?mobile|[-_.]?modernizr|[-_.]?fancybox)?|angular|bootstrap|moment|purify|underscore",
    re.IGNORECASE)

BLOCK_MARKERS = ("_incapsula_resource", "verifying you are human", "captcha",
                 "cf-browser-verification", "attention required", "request blocked",
                 "datadome", "kasada")
BLOCK_MIN_BYTES = 3000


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


def ver_tuple(s):
    try:
        return tuple(int(p) for p in str(s).split(".")[:3]) + (0,) * (3 - len(str(s).split(".")))
    except Exception:
        return None


def is_blocked_page(html):
    h = (html or "")[:4000].lower()
    if len(html or "") < BLOCK_MIN_BYTES and any(m in h for m in BLOCK_MARKERS):
        return True
    return any(m in h for m in ("_incapsula_resource", "cf-browser-verification"))


def find_lib_files(html, base_url):
    out = []
    seen = set()
    for m in SCRIPT_SRC_RE.finditer(html or ""):
        src = m.group(1).strip()
        if not LIB_HINT_RE.search(src):
            continue
        url = urllib.parse.urljoin(base_url, src)
        if url in seen or not url.lower().startswith(("http://", "https://")):
            continue
        seen.add(url)
        out.append(url)
    return out[:10]


def detect_from_text(text, which):
    found = []
    for lib, rule in LIB_RULES.items():
        for pat in rule[which]:
            m = re.search(pat, text or "", re.IGNORECASE)
            if m:
                v = ver_tuple(m.group(1))
                if v:
                    found.append({"library": lib,
                                  "version": ".".join(str(p) for p in v)})
                    break
    return found


def bootstrap_eol(v):
    return (v[0] < 3) or (v[0] == 3 and v < (3, 4, 1)) or \
           (v[0] == 4 and v < (4, 3, 1))


def scan(url, timeout, insecure):
    resp, err, how = vv_common.https_failover(url, timeout, insecure)
    if resp is None:
        return {"status": "error", "target": url, "error": err}
    html = resp.text or ""
    if is_blocked_page(html):
        return {"status": "success", "target": url, "final_url": resp.url,
                "http_status": resp.status_code,
                "vulnerable": False, "verdict": "Blocked",
                "reason": "WAF/bot challenge answered, JS libraries not visible"}

    detected = detect_from_text(html, "page")
    found_libs = {d["library"] for d in detected}
    # second pass: fetch the actual script files and read banners
    for script_url in find_lib_files(html, resp.url):
        lib_guess = None
        low = script_url.lower()
        if re.search(r"jquery[-.]?ui", low):
            lib_guess = "jquery-ui"
        elif re.search(r"jquery[-.]?mobile", low):
            lib_guess = "jquery-mobile"
        elif "jquery" in low:
            lib_guess = "jquery"
        elif "angular" in low:
            lib_guess = "angularjs"
        elif "bootstrap" in low:
            lib_guess = "bootstrap"
        elif "moment" in low:
            lib_guess = "moment"
        elif "purif" in low:
            lib_guess = "dompurify"
        elif "underscore" in low:
            lib_guess = "underscore"
        if not lib_guess or lib_guess in found_libs:
            continue
        try:
            try:
                r = requests.get(script_url, timeout=10, verify=not insecure,
                                 headers={"User-Agent": vv_common.UA})
            except Exception:
                r = requests.get(script_url, timeout=10, verify=False,
                                 headers={"User-Agent": vv_common.UA})
            js = r.text or ""
        except Exception:
            continue
        for d in detect_from_text(js, "file"):
            if d["library"] == lib_guess:
                d["source"] = "script"
                detected.append(d)
                found_libs.add(lib_guess)

    findings = []
    for lib in detected:
        v = ver_tuple(lib["version"])
        if not v:
            continue
        rule = LIB_RULES[lib["library"]]
        if lib["library"] == "bootstrap":
            bad = bootstrap_eol(v)
        elif lib["library"] in ("angularjs", "jquery-mobile"):
            bad = True
        else:
            bad = v < rule["min_fixed"]
        if bad:
            findings.append({"library": lib["library"], "version": lib["version"],
                             "note": rule["note"]})
    return {
        "status": "success",
        "target": url,
        "final_url": resp.url,
        "http_status": resp.status_code,
        "replay": how or None,
        "libraries_detected": detected,
        "vulnerable_libraries": findings,
        "vulnerable": bool(findings),
        "verdict": "Fail" if findings else ("Pass" if detected else "Cannot Determine"),
        "reason": (f"{len(findings)} vulnerable/EOL JS librarie(s): "
                   f"{', '.join(sorted({f['library'] for f in findings}))}")
                  if findings else
                  ("No known-vulnerable JS library versions detected" if detected
                   else "No fingerprintable JS libraries found on the page"),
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
