import json
import re
import smtplib
import socket
import ssl
import sys
import warnings
from datetime import datetime, timezone

MAX_VALIDITY_DAYS = 398
SMTP_PORT = 25
FTP_PORTS = (21, 990, 991)


def parse_args(argv):
    opts = {"target": "", "port": 443, "warn_days": 30, "timeout": 10}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--warn-days":
            opts["warn_days"] = int(argv[i + 1]) if i + 1 < len(argv) else 30
            i += 2
            continue
        if a == "--timeout":
            opts["timeout"] = int(argv[i + 1]) if i + 1 < len(argv) else 10
            i += 2
            continue
        if a == "--port":
            opts["port"] = int(argv[i + 1]) if i + 1 < len(argv) else 443
            i += 2
            continue
        if a.startswith("--"):
            i += 1
            continue
        if not opts["target"]:
            opts["target"] = a
        elif opts["port"] == 443 and a.isdigit():
            opts["port"] = int(a)
        i += 1
    return opts


def split_target(t):
    t = (t or "").strip()
    if not t:
        return "", 443
    t = re.sub(r"^[a-z]+://", "", t, flags=re.I).split("/")[0]
    if t.startswith("["):
        host, _, rest = t[1:].partition("]")
        return host, int(rest[1:]) if rest.startswith(":") and rest[1:].isdigit() else 443
    if t.count(":") == 1:
        h, _, p = t.partition(":")
        return h, int(p) if p.isdigit() else 443
    return t, 443


def tls_context():
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    # Legacy servers need TLS1.0; DeprecationWarning would pollute stderr.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        try:
            ctx.minimum_version = ssl.TLSVersion.TLSv1
        except Exception:
            pass
    return ctx


def fetch_direct(host, port, timeout):
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        with tls_context().wrap_socket(sock, server_hostname=host) as ss:
            return ss.getpeercert(binary_form=True), "direct-tls"


def fetch_smtp_starttls(host, port, timeout):
    srv = smtplib.SMTP(host, port, timeout=timeout)
    try:
        srv.ehlo()
        srv.starttls(context=tls_context())
        return srv.sock.getpeercert(binary_form=True), "smtp-starttls"
    finally:
        try:
            srv.quit()
        except Exception:
            pass


def fetch_ftp_auth_tls(host, port, timeout):
    s = socket.create_connection((host, port), timeout=timeout)
    s.settimeout(timeout)
    try:
        banner = s.recv(500)
        if not banner.startswith(b"220"):
            raise RuntimeError(f"no FTP banner: {banner[:60]!r}")
        s.sendall(b"AUTH TLS\r\n")
        resp = s.recv(500)
        if not resp.startswith(b"234"):
            raise RuntimeError(f"AUTH TLS refused: {resp[:60]!r}")
        ctx = tls_context()
        try:
            ctx.set_ciphers("ALL@SECLEVEL=0")
        except Exception:
            pass
        with ctx.wrap_socket(s, server_hostname=host) as ss:
            return ss.getpeercert(binary_form=True), "ftp-auth-tls"
    finally:
        try:
            s.close()
        except Exception:
            pass


def fetch_cert(host, port, timeout):
    attempts = [("direct-tls", lambda: fetch_direct(host, port, timeout))]
    if port == SMTP_PORT:
        attempts.append(("smtp-starttls", lambda: fetch_smtp_starttls(host, port, timeout)))
    if port in FTP_PORTS:
        attempts.append(("ftp-auth-tls", lambda: fetch_ftp_auth_tls(host, port, timeout)))

    errors = []
    for label, fn in attempts:
        try:
            der, how = fn()
            if not der:
                errors.append(f"{label}: empty certificate")
                continue
            return der, how, errors
        except Exception as e:
            errors.append(f"{label}: {type(e).__name__}: {e}")
    raise RuntimeError(" | ".join(errors))


def verifying_handshake(host, port, timeout):
    ctx = ssl.create_default_context()
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host):
                return None, True
    except ssl.SSLCertVerificationError as e:
        return getattr(e, "verify_message", None) or str(e), False
    except Exception as e:
        return f"{type(e).__name__}: {e}", False


def pinned_handshake(host, port, version, timeout):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        ctx.minimum_version = version
        ctx.maximum_version = version
    except (ValueError, NotImplementedError):
        return "unsupported-by-tls-stack"
    try:
        ctx.set_ciphers("ALL:@SECLEVEL=0")
    except Exception:
        pass
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host):
                return "enabled"
    except ssl.SSLError:
        return "disabled"
    except Exception as e:
        return f"error:{type(e).__name__}"


def name_match(pattern, fqdn):
    pattern = (pattern or "").lower().rstrip(".")
    fqdn = (fqdn or "").lower().rstrip(".")
    if pattern == fqdn:
        return True
    if pattern.startswith("*."):
        return fqdn.endswith(pattern[1:]) and fqdn.count(".") == pattern.count(".")
    return False


def main(argv):
    if len(argv) < 2:
        print(json.dumps({"status": "error", "error": "Missing target"}))
        return 1
    opts = parse_args(argv[1:])
    host, default_port = split_target(opts["target"])
    if not host:
        print(json.dumps({"status": "error", "error": "Missing target"}))
        return 1
    port = opts["port"] if opts["port"] != 443 else default_port

    try:
        from cryptography import x509
    except ImportError:
        print(json.dumps({"status": "error", "target": host, "port": port,
                          "error": "cryptography library is required to read the certificate"},
                         indent=2))
        return 1

    try:
        der, how, errors = fetch_cert(host, port, opts["timeout"])
    except Exception as e:
        print(json.dumps({"status": "error", "target": host, "port": port,
                          "error": str(e)[:800]}, indent=2))
        return 1

    cert = x509.load_der_x509_certificate(der)
    now = datetime.now(timezone.utc)
    nb = getattr(cert, "not_valid_before_utc", None) or cert.not_valid_before.replace(tzinfo=timezone.utc)
    na = getattr(cert, "not_valid_after_utc", None) or cert.not_valid_after.replace(tzinfo=timezone.utc)
    days_remaining = (na - now).total_seconds() / 86400.0
    validity_days = (na - nb).total_seconds() / 86400.0
    expired = now > na
    not_yet_valid = now < nb
    expiring_soon = (not expired) and days_remaining <= opts["warn_days"]
    over_limit = validity_days > MAX_VALIDITY_DAYS

    def name_list(name):
        try:
            return [a.value for a in name]
        except Exception:
            return []

    try:
        cn = name_list(cert.subject.get_attributes_for_oid(x509.oid.NameOID.COMMON_NAME))
    except Exception:
        cn = [cert.subject.rfc4514_string()]
    try:
        san_ext = cert.extensions.get_extension_for_oid(x509.oid.ExtensionOID.SUBJECT_ALTERNATIVE_NAME).value
        sans = san_ext.get_values_for_type(x509.DNSName)
    except Exception:
        sans = []
    cn_list = list(cn) + list(sans)
    matched = next((n for n in cn_list if name_match(n, host)), None)
    cn_mismatch = matched is None

    self_signed = cert.issuer == cert.subject
    verify_err, verify_ok = verifying_handshake(host, port, opts["timeout"]) if how == "direct-tls" else ("skipped: not direct TLS", None)

    protocols = {}
    if how == "direct-tls":
        for name, ver in (("TLSv1.0", getattr(ssl.TLSVersion, "TLSv1", None)),
                          ("TLSv1.1", getattr(ssl.TLSVersion, "TLSv1_1", None))):
            protocols[name] = pinned_handshake(host, port, ver, opts["timeout"])
    deprecated = [k for k, v in protocols.items() if v == "enabled"]

    fails = []
    if expired:
        fails.append(f"certificate expired {abs(days_remaining):.1f} days ago")
    if over_limit:
        fails.append(f"validity {validity_days:.0f}d exceeds {MAX_VALIDITY_DAYS}d CA/B max")
    if cn_mismatch:
        fails.append(f"CN/SAN {cn_list} do not match hostname '{host}'")
    if verify_ok is False:
        fails.append(f"chain verification failed: {verify_err}")
    elif self_signed:
        fails.append("self-signed (issuer == subject)")
    if deprecated:
        fails.append(f"deprecated protocol(s) enabled: {', '.join(deprecated)}")

    if expired:
        verdict, vulnerable = "Fail", True
    elif fails:
        verdict, vulnerable = "Fail", True
    elif expiring_soon:
        verdict, vulnerable = "Warning", False
    else:
        verdict, vulnerable = "Pass", False

    print(json.dumps({
        "status": "success",
        "target": host,
        "port": port,
        "retrieval": how,
        "verdict": verdict,
        "vulnerable": vulnerable,
        "expired": expired,
        "not_yet_valid": not_yet_valid,
        "expiring_soon": expiring_soon,
        "days_remaining": round(days_remaining, 1),
        "validity_days": round(validity_days, 1),
        "over_398_days": over_limit,
        "not_before": nb.isoformat(),
        "not_after": na.isoformat(),
        "subject": cert.subject.rfc4514_string(),
        "issuer": cert.issuer.rfc4514_string(),
        "common_names": list(cn)[:10],
        "subject_alt_names": sans[:25],
        "hostname_matched": matched,
        "cn_mismatch": cn_mismatch,
        "self_signed": self_signed,
        "verification_error": verify_err,
        "protocols": protocols,
        "deprecated_enabled": deprecated,
        "reason": "; ".join(fails) if fails else (
            f"Certificate expires in {days_remaining:.1f} days" if expiring_soon
            else "TLS posture OK"),
        "errors": errors,
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
