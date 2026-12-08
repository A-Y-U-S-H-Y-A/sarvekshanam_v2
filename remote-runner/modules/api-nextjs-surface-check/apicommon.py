"""Shared helpers for the API-flow module family.

Every module folder keeps its own copy of this file: the remote runner
executes a module inside that module's folder only, so cross-folder
imports are not available.

Design rules used by every module in this family:

* nothing here is target-specific - endpoints, parameter names, the
  identifier to test and the cookie name all arrive as CLI flags;
* a check that cannot be evaluated is reported as INFO / Inconclusive,
  never as a pass;
* responses are summarised and masked before they reach stdout, so
  tokens, session values, names and account numbers are never printed;
* request volume is bounded by a hard budget.
"""

import base64
import json
import re
import ssl
import threading
import time
import urllib.parse
from datetime import datetime, timezone

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36")
DEFAULT_TIMEOUT = 10.0
DEFAULT_DELAY = 0.15
MAX_TEXT = 200_000

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
LONG_DIGITS_RE = re.compile(r"\b\d{6,}\b")
TOKENISH_RE = re.compile(r"\b[A-Za-z0-9_\-\.]{24,}\b")
UUIDISH_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")

TAG_RE = re.compile(r"<[^>]+>")

# Pages that indicate a WAF/challenge rather than the application itself.
BLOCK_MARKERS = (
    "verifying your browser", "verifying you are", "captcha", "cloudflare",
    "access denied", "request blocked", "request was blocked", "incapsula",
    "akamai", "robot check", "are you a robot", "bot protection",
    "attention required", "blocked by", "web application firewall",
    "enable javascript and cookies",
)


class ProbeError(Exception):
    """Raised when a request cannot be completed at all."""


class BudgetExceeded(Exception):
    """Raised when the module would exceed its request budget."""


class Budget:
    """Hard cap on requests per run; safe to share across threads."""

    def __init__(self, limit):
        self.limit = max(1, int(limit))
        self.used = 0
        self._lock = threading.Lock()

    def take(self):
        with self._lock:
            if self.used >= self.limit:
                raise BudgetExceeded(
                    f"request budget of {self.limit} exhausted")
            self.used += 1
            return self.used


class Resp:
    """Compact, printable view of a response."""

    __slots__ = ("status", "headers", "text", "url", "elapsed", "json",
                 "history", "set_cookie")

    def __init__(self, r, elapsed):
        self.status = r.status_code
        self.headers = {k.lower(): v for k, v in r.headers.items()}
        self.text = (r.text or "")[:MAX_TEXT]
        self.url = r.url
        self.elapsed = elapsed
        self.history = [h.status_code for h in r.history]
        self.set_cookie = r.raw.headers.getlist("Set-Cookie") \
            if hasattr(r.raw.headers, "getlist") else []
        try:
            self.json = r.json()
        except Exception:
            self.json = None

    def header(self, name, default=""):
        return self.headers.get(name.lower(), default)

    def cache_control(self):
        return (self.header("cache-control") or "").lower()

    def textual(self):
        return self.text or ""


class Client:
    """One HTTP client per module run, with politeness and a hard budget."""

    def __init__(self, base, timeout=DEFAULT_TIMEOUT, insecure=False,
                 delay=DEFAULT_DELAY, budget=None, base_headers=None):
        self.base = (base or "").rstrip("/")
        self.timeout = float(timeout)
        self.insecure = bool(insecure)
        self.delay = max(0.0, float(delay))
        self.budget = budget or Budget(40)
        self.base_headers = dict(base_headers or {})
        self.session = requests.Session()
        self.session.max_redirects = 3

    def url(self, path):
        if not path:
            return self.base
        if re.match(r"^https?://", path, re.I):
            return path
        return self.base + "/" + path.lstrip("/")

    def request(self, method, path, headers=None, data=None, json_body=None,
                cookies=None, allow_redirects=False):
        self.budget.take()
        if self.delay:
            time.sleep(self.delay)
        hdrs = {"User-Agent": UA, "Accept": "*/*"}
        hdrs.update(self.base_headers)
        if headers:
            hdrs.update(headers)
        started = time.time()
        try:
            r = self.session.request(
                method.upper(), self.url(path), headers=hdrs, data=data,
                json=json_body, cookies=cookies, timeout=self.timeout,
                verify=not self.insecure, allow_redirects=allow_redirects)
        except requests.exceptions.RequestException as e:
            raise ProbeError(f"{type(e).__name__}: {str(e)[:160]}")
        return Resp(r, round(time.time() - started, 3))

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, **kw):
        return self.request("POST", path, **kw)


def parse_args(argv):
    """--flag value / --flag=value / --switch. First bare word = target."""
    opts = {}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a.startswith("--"):
            key = a[2:]
            if "=" in key:
                key, val = key.split("=", 1)
                opts[key.replace("-", "_")] = val
                i += 1
                continue
            if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                opts[key.replace("-", "_")] = argv[i + 1]
                i += 2
            else:
                opts[key.replace("-", "_")] = "true"
                i += 1
            continue
        if "target" not in opts:
            opts["target"] = a
        i += 1
    return opts


def as_bool(value, default=False):
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def as_int(value, default, lo=None, hi=None):
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        n = default
    if lo is not None:
        n = max(lo, n)
    if hi is not None:
        n = min(hi, n)
    return n


def norm_base(target):
    t = (target or "").strip()
    if not t:
        return ""
    if not re.match(r"^https?://", t, re.I):
        t = "https://" + t
    return t.rstrip("/")


def parse_headers(raw):
    """Static headers from --headers '{"X-Api-Key": "..."}'."""
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(obj, dict):
        return {}
    return {str(k): str(v) for k, v in obj.items()}


def client_from(opts, budget, delay=None, with_headers=True):
    """Client built from the common CLI options shared by every module."""
    return Client(
        norm_base(opts.get("target", "")),
        timeout=as_int(opts.get("timeout"), 10, 1, 60),
        insecure=as_bool(opts.get("insecure")),
        delay=float(opts.get("delay") or 0.1) if delay is None else delay,
        budget=budget,
        base_headers=parse_headers(opts.get("headers")) if with_headers else {})


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ----------------------------------------------------------------- masking

def mask(value, keep=2):
    """Mask a secret or identifier: keep a short prefix, hide the rest."""
    if value is None:
        return ""
    s = str(value)
    if len(s) <= keep * 2:
        return "*" * len(s)
    return f"{s[:keep]}...{s[-keep:]}({len(s)})"


def redact_text(text, limit=300):
    """Printable, masked one-line excerpt of a body."""
    if not text:
        return ""
    s = TAG_RE.sub(" ", str(text))
    s = re.sub(r"\s+", " ", s).strip()
    s = EMAIL_RE.sub(lambda m: mask(m.group(0), 2), s)
    s = LONG_DIGITS_RE.sub(lambda m: mask(m.group(0), 1), s)
    s = TOKENISH_RE.sub(lambda m: mask(m.group(0), 3), s)
    if len(s) > limit:
        s = s[:limit] + "..."
    return s


def body_similarity(a, b):
    """Cheap structural comparison: 1.0 identical after masking volatile
    digits/hex, 0.0 nothing in common."""
    def norm(x):
        x = TAG_RE.sub(" ", (x or "").lower())
        x = re.sub(r"[0-9a-f]{8,}", "#", x)
        x = re.sub(r"\d+", "#", x)
        x = re.sub(r"\s+", " ", x)
        return x.strip()
    na, nb = norm(a), norm(b)
    if not na and not nb:
        return 1.0
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    # token Jaccard over the first 40k characters
    ta = set(na[:40000].split(" "))
    tb = set(nb[:40000].split(" "))
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / float(len(ta | tb))


def is_challenge(status, text):
    """True when a response looks like a WAF/bot challenge, not the app."""
    if status in (429, 503):
        return True
    low = (text or "")[:5000].lower()
    return any(m in low for m in BLOCK_MARKERS)


# ------------------------------------------------------------------ tokens

TOKEN_KEYS = ("tokenid", "token_id", "token", "ticket", "assertion",
              "access_token", "authcode", "auth_code", "code", "sessionid",
              "session_id", "launchtoken", "launch_token")


def find_token(obj, preferred=""):
    """Return (value, key) for the most token-like field in a JSON object."""
    if isinstance(obj, str):
        try:
            obj = json.loads(obj)
        except Exception:
            return None, None
    if not isinstance(obj, dict):
        return None, None
    if preferred:
        for k in obj:
            if k.lower() == preferred.lower() and isinstance(obj[k], str):
                return obj[k], k
    for want in TOKEN_KEYS:
        for k, v in obj.items():
            if k.lower() == want and isinstance(v, str) and 8 <= len(v) <= 4096:
                return v, k
    # Fall back to the longest bounded string that looks like a credential:
    # no whitespace, no sentence punctuation, at least 16 characters.
    best = (None, None)
    for k, v in obj.items():
        if not isinstance(v, str) or not 16 <= len(v) <= 4096:
            continue
        if re.search(r"\s", v) or not re.fullmatch(r"[A-Za-z0-9._~+/=\-]+", v):
            continue
        if best[0] is None or len(v) > len(best[0]):
            best = (v, k)
    return best


def token_shape(token):
    if not token:
        return {}
    shape = {
        "length": len(token),
        "charset": "uuid" if UUIDISH_RE.fullmatch(token or "") else
                   ("hex" if re.fullmatch(r"[0-9a-fA-F]+", token) else
                    ("base64url" if re.fullmatch(r"[A-Za-z0-9_\-]+", token)
                     else "other")),
        "has_hyphens": "-" in token,
        "digit_ratio": round(sum(c.isdigit() for c in token) / len(token), 2),
    }
    return shape


def entropy_bits(token):
    """Rough Shannon entropy of the token, in bits."""
    if not token:
        return 0.0
    counts = {}
    for ch in token:
        counts[ch] = counts.get(ch, 0) + 1
    import math
    n = float(len(token))
    h = -sum((c / n) * math.log2(c / n) for c in counts.values())
    return round(h * n, 1)


def jwt_payload(token):
    """Decode the claims of a JWT without verifying it. None if not a JWT."""
    parts = (token or "").split(".")
    if len(parts) != 3 or not parts[1]:
        return None
    try:
        pad = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(pad))
    except Exception:
        return None
    return claims if isinstance(claims, dict) else None


def jwt_summary(token):
    """Masked, non-sensitive summary of JWT claims for evidence."""
    claims = jwt_payload(token)
    if claims is None:
        return None
    keep = ("iss", "aud", "sub", "scope", "scp", "exp", "iat", "nbf",
            "jti", "typ", "alg")
    out = {k: claims[k] for k in keep if k in claims}
    if "exp" in claims and "iat" in claims:
        try:
            out["lifetime_s"] = int(claims["exp"]) - int(claims["iat"])
        except (TypeError, ValueError):
            pass
    return out


# ----------------------------------------------------------------- cookies

def parse_set_cookie(header):
    """Parse one Set-Cookie header into name/value/attributes."""
    parts = [p.strip() for p in (header or "").split(";")]
    if not parts or "=" not in parts[0]:
        return None
    name, _, value = parts[0].partition("=")
    attrs = {}
    for p in parts[1:]:
        if "=" in p:
            k, _, v = p.partition("=")
            attrs[k.strip().lower()] = v.strip()
        else:
            attrs[p.strip().lower()] = True
    return {"name": name.strip(), "value": value.strip(), "attrs": attrs}


def cookie_report(resp):
    out = []
    for raw in resp.set_cookie:
        c = parse_set_cookie(raw)
        if not c:
            continue
        a = c["attrs"]
        out.append({
            "name": c["name"],
            "value": mask(c["value"]),
            "secure": bool(a.get("secure")),
            "httponly": bool(a.get("httponly")),
            "samesite": (a.get("samesite") or "absent"),
            "path": a.get("path", ""),
            "domain": a.get("domain", ""),
            "max_age": a.get("max-age", ""),
            "expires": a.get("expires", ""),
            "host_prefix": c["name"].startswith("__Host-"),
        })
    return out


def cookie_values(resp):
    """Unmasked name->value map for reuse inside the module (never printed)."""
    out = {}
    for raw in resp.set_cookie:
        c = parse_set_cookie(raw)
        if c and c["value"]:
            out.setdefault(c["name"], c["value"])
    return out


# -------------------------------------------------------------------- flow

class Flow:
    """Token-issuance + launch + session helpers built from CLI options."""

    def __init__(self, client, cfg):
        self.c = client
        self.issuer_path = (cfg.get("issuer_path") or "").strip()
        self.launch_path = (cfg.get("launch_path") or "").strip()
        self.heartbeat_path = (cfg.get("heartbeat_path") or "").strip()
        self.id_param = cfg.get("id_param") or "userId"
        self.token_param = cfg.get("token_param") or "tokenId"
        self.channel_param = cfg.get("channel_param") or "channelId"
        self.channel = cfg.get("channel") or ""
        self.cookie = cfg.get("session_cookie") or "session"
        self.body_format = (cfg.get("body_format") or "json").lower()
        self.token_field = cfg.get("token_field") or ""

    def mint(self, identifier):
        """POST the identifier to the issuer; return (token, response)."""
        if not self.issuer_path:
            return None, None
        if self.body_format == "form":
            r = self.c.post(
                self.issuer_path, data={self.id_param: identifier},
                headers={"Content-Type": "application/x-www-form-urlencoded"})
        else:
            r = self.c.post(
                self.issuer_path, json_body={self.id_param: identifier},
                headers={"Content-Type": "application/json"})
        if r.status >= 400:
            return None, r
        tok, _key = find_token(r.json, self.token_field) \
            if isinstance(r.json, dict) else (None, None)
        if not tok and r.text:
            m = re.search(
                r"name=[\"']([^\"']*token[^\"']*)[\"'][^>]*value=[\"']([^\"']{8,})[\"']",
                r.text, re.I)
            if m:
                tok = m.group(2)
        return tok, r

    def launch(self, identifier, token, headers=None, data=None,
               allow_redirects=False):
        payload = {self.id_param: identifier, self.token_param: token}
        if self.channel:
            payload[self.channel_param] = self.channel
        if data:
            payload.update(data)
        hdrs = {"Content-Type": "application/x-www-form-urlencoded"}
        if headers:
            hdrs.update(headers)
        return self.c.post(self.launch_path, data=payload, headers=hdrs,
                           allow_redirects=allow_redirects)

    def heartbeat(self, cookie_value, payload=None, headers=None,
                  allow_redirects=False):
        hdrs = {"Content-Type": "application/json"}
        if headers:
            hdrs.update(headers)
        return self.c.post(self.heartbeat_path, json_body=payload if payload is not None else {},
                           headers=hdrs,
                           cookies={self.cookie: cookie_value} if cookie_value else None,
                           allow_redirects=allow_redirects)

    def authenticated_launch(self, identifier):
        """Mint, launch, return (token, launch_resp, session_value)."""
        token, _ = self.mint(identifier)
        if not token:
            return None, None, None
        r = self.launch(identifier, token)
        sess = cookie_values(r).get(self.cookie)
        return token, r, sess

    def configured(self, *names):
        missing = []
        for n in names:
            if not getattr(self, n):
                missing.append(n.replace("_path", ""))
        return missing



# ---------------------------------------------------------------- results

class Checks:
    def __init__(self):
        self.items = []

    def add(self, cid, title, status, detail, severity=None, evidence=None):
        status = status.upper()
        if status not in ("PASS", "FAIL", "INFO"):
            status = "INFO"
        item = {"id": cid, "title": title, "status": status,
                "detail": detail}
        if severity and status == "FAIL":
            item["severity"] = severity
        if evidence:
            item["evidence"] = evidence
        self.items.append(item)
        return item

    def pass_(self, cid, title, detail, evidence=None):
        return self.add(cid, title, "PASS", detail, evidence=evidence)

    def fail(self, cid, title, detail, severity="Medium", evidence=None):
        return self.add(cid, title, "FAIL", detail, severity=severity,
                        evidence=evidence)

    def info(self, cid, title, detail, evidence=None):
        return self.add(cid, title, "INFO", detail, evidence=evidence)

    def counts(self):
        c = {"PASS": 0, "FAIL": 0, "INFO": 0}
        for i in self.items:
            c[i["status"]] += 1
        return c


def build_result(module, target, checks, started_utc, started_ts, client,
                 notes=None, reason=None):
    counts = checks.counts()
    if counts["FAIL"]:
        verdict = "Fail"
    elif counts["PASS"]:
        verdict = "Pass"
    else:
        verdict = "Cannot Determine"
    if reason is None:
        reason = (f"{counts['FAIL']} failing check(s), "
                  f"{counts['PASS']} passing, {counts['INFO']} informational")
    if isinstance(client, Client):
        used = client.budget.used
    elif isinstance(client, Budget):
        used = client.used
    else:
        used = int(client or 0)
    return {
        "status": "success",
        "module": module,
        "target": target,
        "started_utc": started_utc,
        "elapsed_s": round(time.time() - started_ts, 2),
        "request_count": used,
        "checks": checks.items,
        "summary": {
            "total": len(checks.items),
            "pass": counts["PASS"],
            "fail": counts["FAIL"],
            "info": counts["INFO"],
        },
        "verdict": verdict,
        "vulnerable": counts["FAIL"] > 0,
        "reason": reason,
        "notes": notes or [],
    }
