"""Shared transport helpers for retry, TLS fallback and scheme failover.

Each module folder keeps a copy of this file (the runner sandboxes a module's
own folder only, so cross-folder imports are not possible).
"""
import random
import socket
import ssl
import time

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36")
ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"

# politeness + rate-limit handling from check_http_headers.py / check_clickjacking.py
REQUEST_DELAY = 0.3
MAX_RETRIES = 3
BACKOFF_BASE = 2.0
REQ_TIMEOUT = 8


# legacy-TLS adapter (check_clickjacking.py): tolerated for Imperva Error-29
# style old origins where the TLS handshake fails renegotiation.
def _legacy_tls_context():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    if hasattr(ssl, "OP_LEGACY_SERVER_CONNECT"):
        ctx.options |= ssl.OP_LEGACY_SERVER_CONNECT
    else:
        try:
            ctx.options |= 0x4
        except Exception:
            pass
    try:
        ctx.set_ciphers("DEFAULT@SECLEVEL=1")
    except Exception:
        pass
    return ctx


class LegacyTLSAdapter(requests.adapters.HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        kwargs["ssl_context"] = _legacy_tls_context()
        return super().init_poolmanager(*args, **kwargs)


def legacy_fetch(url, timeout=15, insecure=False, allow_redirects=True):
    """One GET with legacy TLS allowed. Raises on failure like requests does."""
    s = requests.Session()
    if url.lower().startswith("https"):
        s.mount("https://", LegacyTLSAdapter())
    try:
        return s.get(url, timeout=timeout, verify=not insecure,
                     allow_redirects=allow_redirects,
                     headers={"User-Agent": UA, "Accept": ACCEPT})
    finally:
        s.close()


def try_fetch(url, timeout=15, insecure=False, allow_redirects=True,
              retries=MAX_RETRIES):
    """GET with 429/503 Retry-After/exponential backoff, conn-error retries and
    a small politeness delay - the rate-limit discipline used by validated checks
    use. Returns the final requests.Response or raises."""
    last = None
    for attempt in range(retries + 1):
        time.sleep(REQUEST_DELAY + random.uniform(0, 0.3))
        try:
            r = requests.get(url, timeout=timeout, verify=not insecure,
                             allow_redirects=allow_redirects,
                             headers={"User-Agent": UA, "Accept": ACCEPT})
            if r.status_code in (429, 503) and attempt < retries:
                try:
                    wait = float(r.headers.get("Retry-After", "")
                                 or BACKOFF_BASE * (2 ** attempt))
                except ValueError:
                    wait = BACKOFF_BASE * (2 ** attempt)
                time.sleep(min(wait, 30.0) + random.uniform(0, 1.0))
                last = r
                continue
            return r
        except (requests.exceptions.ConnectionError,
                requests.exceptions.Timeout) as e:
            last = e
            if attempt < retries:
                time.sleep(BACKOFF_BASE * (2 ** attempt) + random.uniform(0, 1.0))
                continue
            raise
    if isinstance(last, requests.Response):
        return last
    raise last


def _scheme_ladder(url, timeout, insecure, retries=1):
    """One URL through the ladder: plain GET (single try; 429/503 still retried
    once by try_fetch), legacy TLS on SSLError, unverified retry as last resort.
    Content modules read, they don't authenticate; certificate validity is
    ssl-audit-check's job. Returns (resp|None, err, how)."""
    try:
        return try_fetch(url, timeout, insecure, retries=retries), "", ""
    except requests.exceptions.SSLError:
        try:
            r = legacy_fetch(url, timeout, insecure)
            if r.status_code < 500:
                return r, "", "legacy-tls-retry"
            return None, f"legacy-tls also failed (code={r.status_code})", "legacy-tls-retry"
        except Exception as e2:
            try:
                r = legacy_fetch(url, timeout, True)
                if r.status_code < 500:
                    return r, "", "unverified-retry"
            except Exception:
                pass
            return None, f"legacy SSLError: {type(e2).__name__}", "legacy-tls-retry"
    except Exception as e:
        return None, f"{type(e).__name__}: {str(e)[:200]}", ""


def https_failover(url, timeout=15, insecure=False):
    """Scheme ladder with sibling failover in BOTH directions: blackholed/
    hung http or https endpoints flip to the other scheme automatically.
    Returns (resp|None, err, how)."""
    resp, err, how = _scheme_ladder(url, timeout, insecure, retries=1)
    if resp is not None:
        return resp, err, how
    sib = url.replace("https://", "http://", 1) if url.lower().startswith("https://") \
        else url.replace("http://", "https://", 1)
    resp, err2, how2 = _scheme_ladder(sib, timeout, insecure, retries=1)
    if resp is not None:
        return resp, "", "scheme-failover:" + (how2 or "direct")
    return None, f"{err} | sibling: {err2}", how


def http_sibling(url):
    return url.replace("https://", "http://", 1)


def dns_resolves(fqdn):
    """Cached DNS check (check_clickjacking.py): (True, '') or the error text."""
    host = (fqdn or "").strip()
    try:
        socket.getaddrinfo(host, None, family=socket.AF_UNSPEC,
                           type=socket.SOCK_STREAM)
        return True, ""
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
