import json
import re
import socket
import ssl
import sys
import warnings


BROKEN_HASHES = ("sha1", "md5", "md2", "md4")

SIGNATURE_OID_NAMES = {
    "1.2.840.113549.1.1.5": "sha1WithRSAEncryption",
    "1.2.840.113549.1.1.4": "md5WithRSAEncryption",
    "1.2.840.113549.1.1.14": "sha224WithRSAEncryption",
    "1.2.840.113549.1.1.11": "sha256WithRSAEncryption",
    "1.2.840.113549.1.1.12": "sha384WithRSAEncryption",
    "1.2.840.113549.1.1.13": "sha512WithRSAEncryption",
    "1.2.840.10040.4.3": "dsaWithSha1",
    "1.2.840.10045.4.1": "ecdsaWithSha1",
    "1.2.840.10045.4.3.1": "ecdsaWithSha224",
    "1.2.840.10045.4.3.2": "ecdsaWithSha256",
    "1.2.840.10045.4.3.3": "ecdsaWithSha384",
    "1.2.840.10045.4.3.4": "ecdsaWithSha512",
    "1.3.101.112": "ed25519",
    "1.3.101.113": "ed448",
}


def parse_args(argv):
    opts = {"target": "", "port": 443, "timeout": 10}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--timeout":
            try:
                opts["timeout"] = int(argv[i + 1])
            except (IndexError, ValueError):
                pass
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
    # Old endpoints frequently offer only legacy protocol versions; we only read the
    # certificate here and deliberately do not verify the chain.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        try:
            ctx.minimum_version = ssl.TLSVersion.TLSv1
        except Exception:
            pass
    return ctx


def fetch_cert_der(host, port, timeout):
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        with tls_context().wrap_socket(sock, server_hostname=host) as ss:
            der = ss.getpeercert(binary_form=True)
    if not der:
        raise RuntimeError("empty certificate")
    return der


def signature_details(cert):
    oid = str(getattr(cert.signature_algorithm_oid, "dotted_string", "") or "")
    name = getattr(cert.signature_algorithm_oid, "_name", None)
    if not name:
        name = SIGNATURE_OID_NAMES.get(oid, oid or "unknown")
    hash_alg = getattr(cert, "signature_hash_algorithm", None)
    hash_name = getattr(hash_alg, "name", None)
    return oid, str(name), str(hash_name) if hash_name else None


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
        print(json.dumps({
            "status": "error", "target": host, "port": port,
            "error": "cryptography library is required to read the certificate",
        }, indent=2))
        return 1

    try:
        der = fetch_cert_der(host, port, opts["timeout"])
    except Exception as e:
        print(json.dumps({
            "status": "error", "target": host, "port": port,
            "error": ("%s: %s" % (type(e).__name__, e))[:500],
        }, indent=2))
        return 1

    cert = x509.load_der_x509_certificate(der)
    oid, sig_name, hash_name = signature_details(cert)
    probe = (sig_name + " " + (hash_name or "")).lower()
    broken = any(h in probe for h in BROKEN_HASHES)

    try:
        san = cert.extensions.get_extension_for_oid(
            x509.oid.ExtensionOID.SUBJECT_ALTERNATIVE_NAME).value
        names = [str(n.value) for n in san]
    except Exception:
        names = []

    print(json.dumps({
        "status": "success",
        "target": host,
        "port": port,
        "verdict": "Fail" if broken else "Pass",
        "vulnerable": broken,
        "signature_algorithm": sig_name,
        "signature_algorithm_oid": oid,
        "hash_algorithm": hash_name,
        "subject": cert.subject.rfc4514_string(),
        "issuer": cert.issuer.rfc4514_string(),
        "san": names[:25],
        "reason": ("Certificate is signed with %s, a broken hash algorithm vulnerable to "
                   "collision attacks that allow forging a certificate trusted by clients"
                   % sig_name) if broken else
                  ("Certificate is signed with %s, which is not collision-broken"
                   % sig_name),
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))