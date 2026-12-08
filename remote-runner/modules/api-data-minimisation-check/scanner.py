#!/usr/bin/env python3
"""Response data-minimisation review.

Reads one authenticated resource and inventories the fields it returns.
The question is not "is any data returned" but "is more returned than the
screen needs": full card or account numbers, identity attributes, internal
identifiers, secrets, or debug values. Field values are masked before they
reach stdout; only the field name and a shape hint are reported.
"""

import json
import re
import sys
import time

import apicommon as A

MODULE = "api-data-minimisation-check"

HIGH_RISK = {
    "password": "credential", "passwd": "credential", "secret": "secret",
    "api_key": "secret", "apikey": "secret", "private_key": "secret",
    "cvv": "card", "cvc": "card", "pin": "credential", "salt": "credential",
    "password_hash": "credential", "hash": "credential",
    "pan": "identity", "aadhaar": "identity", "aadhar": "identity",
    "ssn": "identity", "dob": "identity", "date_of_birth": "identity",
    "mother_maiden": "identity", "passport": "identity",
}

CARD_KEYS = ("card", "pan", "debit", "credit")
ACCOUNT_KEYS = ("account", "acct", "iban", "wallet")
INTERNAL_KEYS = ("internal", "debug", "trace", "_id", "rowid", "tenant",
                 "shard", "partition", "created_by", "updated_by",
                 "is_deleted", "version", "etag")

PAN_RE = re.compile(r"\b(?:\d[ -]?){13,19}\b")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
PHONE_RE = re.compile(r"\b(?:\+?\d{1,3}[ -]?)?[6-9]\d{9}\b")


def luhn(number):
    digits = [int(c) for c in re.sub(r"\D", "", number)]
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def is_masked(value):
    s = str(value)
    return "*" in s or "x" in s.lower() or "â€¢" in s


def flatten(obj, prefix="", out=None, depth=0):
    if out is None:
        out = []
    if depth > 6:
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = f"{prefix}.{k}" if prefix else str(k)
            out.append((key, k, v))
            flatten(v, key, out, depth + 1)
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:5]):
            flatten(v, f"{prefix}[{i}]", out, depth + 1)
    return out


def run(opts):
    started_ts = time.time()
    started_utc = A.utc_now()
    target = A.norm_base(opts.get("target", ""))
    if not target:
        return {"status": "error", "error": "Missing target"}

    budget = A.Budget(A.as_int(opts.get("max_requests"), 20, 5, 40))
    client = A.client_from(opts, budget)
    checks = A.Checks()
    flow = A.Flow(client, dict(opts))
    identifier = opts.get("identifier") or "test-user-0001"
    path = (opts.get("path") or "/").strip()

    if not flow.issuer_path or not flow.launch_path:
        checks.info("config", "Authenticated resource",
                    "No --issuer-path/--launch-path configured; supply an "
                    "authenticated resource with --path to inventory fields.")
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)

    _token, launch, session = flow.authenticated_launch(identifier)
    if not session:
        checks.info("config", "Authenticated resource",
                    "No session was issued, so the resource cannot be read.",
                    evidence={"http_status": getattr(launch, "status", None)})
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)

    try:
        r = client.get(path, cookies={flow.cookie: session},
                       headers={"Accept": "application/json"})
    except A.ProbeError as e:
        checks.info("baseline", "Resource read", f"Probe failed: {e}")
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)

    if r.status >= 400 or not isinstance(r.json, (dict, list)):
        checks.info("baseline", "Resource read",
                    f"HTTP {r.status} without a JSON object; field inventory "
                    "could not be built.",
                    evidence={"http_status": r.status,
                              "body": A.redact_text(r.text, 160)})
        return A.build_result(MODULE, target, checks, started_utc, started_ts,
                              budget)

    flat = flatten(r.json)
    keys = sorted({str(k).lower() for _full, k, _v in flat})
    checks.info("baseline", "Resource read",
                f"HTTP {r.status}; {len(keys)} distinct field name(s), "
                f"{len(flat)} value(s).",
                evidence={"field_names": keys[:40]})

    # ------------------------------------------------------- credential leaks
    hits = []
    for _full, key, value in flat:
        tokens = set(re.split(r"[^a-z0-9]+", str(key).lower()))
        for needle, category in HIGH_RISK.items():
            if needle in tokens or str(key).lower() == needle:
                if value not in (None, "", [], {}):
                    hits.append({"field": key, "category": category,
                                 "value": A.mask(value)})
                break
    if hits:
        checks.fail("secret-fields", "No secrets in the response",
                    "The response contains credential or identity fields: "
                    + ", ".join(sorted({h['field'] for h in hits})[:8]) + ".",
                    severity="High" if any(h["category"] in
                                          ("credential", "secret", "card")
                                          for h in hits) else "Medium",
                    evidence={"fields": hits[:12]})
    else:
        checks.pass_("secret-fields", "No secrets in the response",
                     "No credential, card, or identity-secret field names were "
                     "returned.")

    # ------------------------------------------------------------ card data
    cards = []
    for _full, key, value in flat:
        if not isinstance(value, (str, int)):
            continue
        s = str(value)
        if any(k in str(key).lower() for k in CARD_KEYS) and \
                not is_masked(s) and PAN_RE.search(s) and luhn(s):
            cards.append({"field": key, "value": A.mask(s),
                          "digits": len(re.sub(r"\D", "", s))})
    if cards:
        checks.fail("card-masking", "Card numbers are masked",
                    "A full card number is returned in "
                    + ", ".join(sorted({c['field'] for c in cards})) + ".",
                    severity="High", evidence={"fields": cards})
    elif any(any(k in str(key).lower() for k in CARD_KEYS) for _f, key, _v in flat):
        checks.pass_("card-masking", "Card numbers are masked",
                     "Card fields are present and no unmasked, Luhn-valid "
                     "number was found.")
    else:
        checks.info("card-masking", "Card numbers are masked",
                    "No card field was returned.")

    # --------------------------------------------------------- account data
    accounts = []
    for _full, key, value in flat:
        low = str(key).lower()
        if not any(k in low for k in ACCOUNT_KEYS):
            continue
        s = str(value)
        if is_masked(s):
            continue
        digits = re.sub(r"\D", "", s)
        if len(digits) >= 9:
            accounts.append({"field": key, "value": A.mask(s),
                             "digits": len(digits)})
    if accounts:
        checks.fail("account-masking", "Account identifiers are masked",
                    "A full account identifier is returned in "
                    + ", ".join(sorted({a['field'] for a in accounts})) + ".",
                    severity="Medium", evidence={"fields": accounts})
    elif any(any(k in str(key).lower() for k in ACCOUNT_KEYS)
             for _f, key, _v in flat):
        checks.pass_("account-masking", "Account identifiers are masked",
                     "Account fields are present and masked.")
    else:
        checks.info("account-masking", "Account identifiers are masked",
                    "No account field was returned.")

    # ------------------------------------------------------ PII in free text
    emails, phones = set(), set()
    for _full, _key, value in flat:
        if not isinstance(value, str):
            continue
        if EMAIL_RE.search(value):
            emails.add(A.mask(EMAIL_RE.search(value).group(0)))
        if PHONE_RE.search(value) and not is_masked(value):
            phones.add(A.mask(PHONE_RE.search(value).group(0)))
    ev = {"emails": sorted(emails)[:5], "phones": sorted(phones)[:5]}
    if emails or phones:
        checks.fail("pii", "Free-text fields are minimised",
                    f"{len(emails)} email and {len(phones)} phone value(s) were "
                    "returned unmasked.", severity="Low", evidence=ev)
    else:
        checks.pass_("pii", "Free-text fields are minimised",
                     "No unmasked email or phone value was found.")

    # ------------------------------------------------------- internal fields
    internal = [key for _f, key, _v in flat
                if any(k in str(key).lower() for k in INTERNAL_KEYS)]
    if internal:
        checks.fail("internal-fields", "Internal fields are not exposed",
                    "Internal identifiers or bookkeeping fields are returned: "
                    + ", ".join(sorted(set(internal))[:10]) + ".",
                    severity="Low", evidence={"fields": sorted(set(internal))})
    else:
        checks.pass_("internal-fields", "Internal fields are not exposed",
                     "No internal identifier or debug field was returned.")

    # ------------------------------------------------------------ allowlist
    expect = [x.strip().lower() for x in
              (opts.get("expect_fields") or "").split(",") if x.strip()]
    if expect:
        extra = [k for k in keys if k not in expect]
        if extra:
            checks.fail("allowlist", "Response matches the agreed field list",
                        f"{len(extra)} field(s) are outside the agreed list: "
                        + ", ".join(extra[:12]) + ".",
                        severity="Low", evidence={"extra": extra[:30]})
        else:
            checks.pass_("allowlist", "Response matches the agreed field list",
                         f"All {len(keys)} field(s) are on the agreed list.")
    else:
        checks.info("allowlist", "Response matches the agreed field list",
                    "No --expect-fields allowlist supplied; excessive-field "
                    "scoring is informational.")

    return A.build_result(MODULE, target, checks, started_utc, started_ts,
                          budget)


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


