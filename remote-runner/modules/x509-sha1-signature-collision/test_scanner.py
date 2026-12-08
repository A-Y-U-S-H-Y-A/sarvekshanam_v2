"""Self-check: signature algorithm classification. Run: python test_scanner.py"""
import sys

import scanner


def main():
    from cryptography.x509.oid import SignatureAlgorithmOID as S

    expect_broken = ["RSA_WITH_SHA1", "ECDSA_WITH_SHA1", "DSA_WITH_SHA1", "RSA_WITH_MD5"]
    expect_ok = ["RSA_WITH_SHA256", "RSA_WITH_SHA384", "RSA_WITH_SHA512",
                 "ECDSA_WITH_SHA256", "ED25519", "RSASSA_PSS"]

    class FakeCert:
        def __init__(self, oid):
            self.signature_algorithm_oid = oid

    def is_broken(attr):
        _oid, name, _hash = scanner.signature_details(FakeCert(getattr(S, attr)))
        probe = (name + " ").lower()
        return any(h in probe for h in scanner.BROKEN_HASHES)

    failures = [a for a in expect_broken if not is_broken(a)]
    failures += [a for a in expect_ok if is_broken(a)]

    host, port = scanner.split_target("https://example.com:8443/path")
    assert (host, port) == ("example.com", 8443), (host, port)
    assert scanner.split_target("example.com") == ("example.com", 443)

    opts = scanner.parse_args(["10.0.0.1", "990", "--timeout", "5"])
    assert opts == {"target": "10.0.0.1", "port": 990, "timeout": 5}, opts

    if failures:
        print("FAIL: misclassified %s" % ", ".join(failures))
        return 1
    print("OK: %d algorithms classified, arg parsing correct"
          % (len(expect_broken) + len(expect_ok)))
    return 0


if __name__ == "__main__":
    sys.exit(main())