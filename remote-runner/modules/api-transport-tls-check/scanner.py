#!/usr/bin/env python3
"""Transport security review.

Tests the TLS endpoint directly: which protocol versions are accepted,
whether a certificate validates against the system trust store, whether a
legacy cipher suite can still be negotiated, and whether the service
enforces HTTPS with HSTS. The HTTP checks are secondary; the protocol
probes use a raw socket so a permissive reverse proxy cannot hide them.
"""

import json
import socket
import ssl
import sys
import time
import urllib.parse
from datetime import datetime, timezone

import apicommon as A

MODULE = "api-transport-tls-check"


def split_target(target):
    p = urllib.parse.urlsplit(target if "://" in target else "https://" + target)
    host = p.hostname or ""
    scheme = (p.scheme or "https").lower()
    port = p.port or (443 if scheme == "https" else 80)
    return host, port, scheme


def handshake(host, port, version, timeout, ciphers=None):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = version
    ctx.maximum_version = version
    if ciphers:
        try:
            ctx.set_ciphers(ciphers)
        except ssl.SSLError as e:
            return False, f"cipher string rejected: {e}"
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as tls:
                return True, tls.version()
    except ssl.SSLError as e:
        return False, f"{type(e).__name__}: {str(e)[:120]}"
    except (socket.timeout, OSError) as e:
        return False, f"{type(e).__name__}: {str(e)[:120]}"


def certificate(host, port, timeout):
    ctx = ssl.create_default_context()
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as tls:
                der = tls.getpeercert()
                return True, der, ""
    except ssl.SSLCertVerificationError as e:
        return False, None, str(e)[:200]
    except (ssl.SSLError, socket.timeout, OSError) as e:
        return None, None, f"{type(e).__name__}: {str(e)[:120]}"


def run(opts):
    started_ts = time.time()
    started_utc = A.utc_now()
    target = A.norm_base(opts.get("target", ""))
    if not target:
        return {"status": "error", "error": "Missing target"}

    host, port, scheme = split_target(target)
    if opts.get("port"):
        port = A.as_int(opts.get("port"), port, 1, 65535)
    timeout = A.as_int(opts.get("timeout"), 8, 2, 30)
    checks = A.Checks()

    if not host:
        checks.info("config", "Target host", "Could not parse a host name.")
        return A.build_result(MODULE, target, checks, started_utc, started_ts, 0)

    # ------------------------------------------------------------ protocol
    ok12, detail12 = handshake(host, port, ssl.TLSVersion.TLSv1_2, timeout)
    if ok12:
        checks.pass_("tls12", "TLS 1.2 is available",
                     f"TLS 1.2 handshake succeeded ({detail12}).",
                     evidence={"host": host, "port": port})
    else:
        checks.fail("tls12", "TLS 1.2 is available",
                    "TLS 1.2 could not be negotiated, so older clients are "
                    f"forced onto a weaker path or excluded ({detail12}).",
                    severity="Low",
                    evidence={"host": host, "port": port,
                              "error": detail12})

    ok13, detail13 = handshake(host, port, ssl.TLSVersion.TLSv1_3, timeout)
    if ok13:
        checks.pass_("tls13", "TLS 1.3 is available",
                     f"TLS 1.3 handshake succeeded ({detail13}).",
                     evidence={"host": host, "port": port})
    else:
        checks.info("tls13", "TLS 1.3 is available",
                    "TLS 1.3 was not offered; acceptable today, but it is the "
                    "preferred version for new deployments.",
                    evidence={"host": host, "port": port, "error": detail13})

    legacy = []
    for label, version in (("TLS 1.0", ssl.TLSVersion.TLSv1),
                           ("TLS 1.1", ssl.TLSVersion.TLSv1_1)):
        ok, _detail = handshake(host, port, version, timeout,
                                ciphers="ALL:@SECLEVEL=0")
        if ok:
            legacy.append(label)
    if legacy:
        checks.fail("legacy-tls", "Deprecated TLS versions are refused",
                    f"{', '.join(legacy)} still complete a handshake; the "
                    "endpoint accepts protocols with known weaknesses.",
                    severity="High",
                    evidence={"accepted": legacy})
    else:
        checks.pass_("legacy-tls", "Deprecated TLS versions are refused",
                     "TLS 1.0 and TLS 1.1 handshakes were both refused.")

    # --------------------------------------------------------- certificate
    verified, cert, error = certificate(host, port, timeout)
    if verified is True and cert:
        not_after = cert.get("notAfter", "")
        days = None
        try:
            exp = datetime.strptime(not_after, "%b %d %H:%M:%S %Y %Z") \
                .replace(tzinfo=timezone.utc)
            days = (exp - datetime.now(timezone.utc)).days
        except ValueError:
            pass
        ev = {"subject": cert.get("subject", []),
              "issuer": cert.get("issuer", []),
              "not_after": not_after,
              "days_remaining": days}
        if days is not None and days < 0:
            checks.fail("certificate", "Certificate is valid",
                        f"The certificate expired {abs(days)} day(s) ago.",
                        severity="High", evidence=ev)
        elif days is not None and days < 15:
            checks.fail("certificate", "Certificate is valid",
                        f"The certificate expires in {days} day(s).",
                        severity="Low", evidence=ev)
        else:
            checks.pass_("certificate", "Certificate is valid",
                         "The certificate chains to a trusted issuer and is "
                         f"valid for {days if days is not None else '?'} more "
                         "day(s).", evidence=ev)
    elif verified is False:
        checks.fail("certificate", "Certificate is valid",
                    "The certificate did not validate against the system "
                    f"trust store: {error}",
                    severity="High", evidence={"error": error})
    else:
        checks.info("certificate", "Certificate is valid",
                    f"Certificate could not be retrieved: {error}")

    # ------------------------------------------------------- legacy ciphers
    weak_ok, weak_detail = handshake(
        host, port, ssl.TLSVersion.TLSv1_2, timeout,
        ciphers="3DES:RC4:DES:EXPORT:NULL")
    if weak_ok:
        checks.fail("weak-cipher", "Legacy cipher suites are refused",
                    "A 3DES/RC4/DES/EXPORT suite was negotiated on TLS 1.2.",
                    severity="High",
                    evidence={"negotiated": weak_detail})
    elif "cipher string rejected" in weak_detail:
        checks.info("weak-cipher", "Legacy cipher suites are refused",
                    "The local OpenSSL build does not expose legacy suites, "
                    "so the probe is not conclusive.")
    else:
        checks.pass_("weak-cipher", "Legacy cipher suites are refused",
                     "No 3DES/RC4/DES/EXPORT suite could be negotiated.",
                     evidence={"error": weak_detail})

    # --------------------------------------------------------- HTTP checks
    client = A.Client(target, timeout=timeout,
                      insecure=A.as_bool(opts.get("insecure")),
                      delay=0.0, budget=A.Budget(10))
    try:
        r = client.get("")
        hsts = (r.header("strict-transport-security") or "").strip()
        ev = {"http_status": r.status, "hsts": hsts}
        if hsts:
            age = 0
            import re
            m = re.search(r"max-age\s*=\s*(\d+)", hsts, re.I)
            if m:
                age = int(m.group(1))
            ev["max_age"] = age
            ev["include_subdomains"] = "includesubdomains" in hsts.lower()
            if age >= 15552000:
                checks.pass_("hsts", "HSTS is enforced",
                             f"Strict-Transport-Security sets max-age={age}.",
                             evidence=ev)
            else:
                checks.fail("hsts", "HSTS is enforced",
                            f"Strict-Transport-Security max-age={age} is below "
                            "six months (15552000).", severity="Low",
                            evidence=ev)
        else:
            checks.fail("hsts", "HSTS is enforced",
                        "No Strict-Transport-Security header on the HTTPS "
                        "response; a downgrade to HTTP is not prevented.",
                        severity="Medium", evidence=ev)
    except A.ProbeError as e:
        checks.info("hsts", "HSTS is enforced", f"Probe failed: {e}")

    http_base = "http://" + host + ("" if port in (80, 443) else f":{port}")
    try:
        http_client = A.Client(http_base, timeout=timeout, delay=0.0,
                               budget=A.Budget(5))
        r = http_client.get("")
        loc = r.header("location") or ""
        ev = {"http_status": r.status, "location": loc[:120]}
        if r.status in (301, 302, 307, 308) and loc.lower().startswith("https://"):
            checks.pass_("http-redirect", "HTTP is redirected to HTTPS",
                         f"Plain HTTP returned HTTP {r.status} to the HTTPS "
                         "URL.", evidence=ev)
        elif r.status in (301, 302, 307, 308):
            checks.info("http-redirect", "HTTP is redirected to HTTPS",
                        f"Plain HTTP redirected to '{loc[:80]}', which is not "
                        "an HTTPS URL.", evidence=ev)
        else:
            checks.fail("http-redirect", "HTTP is redirected to HTTPS",
                        f"Plain HTTP answered with HTTP {r.status} and no "
                        "HTTPS redirect.",
                        severity="Medium", evidence=ev)
    except A.ProbeError as e:
        checks.info("http-redirect", "HTTP is redirected to HTTPS",
                    f"Plain HTTP probe failed (port 80 may be closed): {e}")

    return A.build_result(MODULE, target, checks, started_utc, started_ts,
                          client)


def main(argv):
    if len(argv) < 2:
        print(json.dumps({"status": "error", "error": "Missing target"}))
        return 1
    try:
        print(json.dumps(run(A.parse_args(argv[1:])), indent=2))
        return 0
    except A.BudgetExceeded as e:
        print(json.dumps({"status": "error", "error": str(e)}, indent=2))
        return 1
    except Exception as e:  # noqa: BLE001 - module boundary
        print(json.dumps({"status": "error",
                          "error": f"{type(e).__name__}: {e}"}, indent=2))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))

