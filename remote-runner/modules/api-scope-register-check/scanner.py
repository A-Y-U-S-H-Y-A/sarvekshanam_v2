#!/usr/bin/env python3
"""Scope register for controls this module family does not assert.

Every engagement has categories that cannot be tested with an HTTP probe:
a WebSocket upgrade, an outbound webhook, an OTP channel, a refresh token,
a data-governance process. Leaving them out of the report looks like
coverage; listing them as "not exercised, with reason" is honest and makes
the gap explicit and reviewable.

This module asserts nothing. It emits one INFO row per category, with the
reason and the manual procedure that replaces it. Use --not-applicable to
record engagement-specific exclusions in the same format:

    --not-applicable "otp:delivered out of band; no sandbox SMS gateway"

The module never sends a request, so it is safe on any target.
"""

import json
import sys
import time

import apicommon as A

MODULE = "api-scope-register-check"

CATEGORIES = [
    ("websocket",
     "A WebSocket upgrade needs a persistent framed session; the probe "
     "family is request/response. Manually replay the handshake, then test "
     "per-message authorization, origin checks and message-size limits."),
    ("webhook",
     "Outbound webhooks are delivered to a receiver the tester does not "
     "control. Manually register a listener, then test signature "
     "verification, replay windows and SSRF via the callback URL."),
    ("otp",
     "One-time codes are delivered out of band. Manually test code length, "
     "entropy, attempt limits, expiry and whether the code is bound to the "
     "session that requested it."),
    ("refresh-token",
     "Refresh tokens only exist on flows that issue them. Manually test "
     "rotation, reuse detection, revocation on logout and lifetime."),
    ("data-governance",
     "Retention, deletion and masking policy are process controls, not HTTP "
     "behaviour. Review the data-flow diagram, retention schedule and "
     "deletion evidence with the owner."),
    ("file-upload",
     "Upload handling needs a file corpus and storage access. Manually test "
     "type validation, size limits, stored-path access control and served "
     "Content-Type."),
    ("business-logic",
     "Abuse of a legitimate sequence (quantity, sequence, replay of a "
     "completed action) needs domain rules. Manually walk the flow with "
     "out-of-order and repeated steps."),
    ("mobile-client",
     "A packaged client needs instrumentation. Manually test certificate "
     "pinning, local storage, deep links and exported components."),
    ("logging-monitoring",
     "Whether an action is logged and alerted cannot be seen from the "
     "response alone. Manually correlate a test action with the SIEM and "
     "confirm the retention window."),
    ("third-party-integration",
     "A partner integration needs its own credentials and contract. Review "
     "the trust boundary, the token audience and the failure mode when the "
     "partner is unavailable."),
    ("password-reset",
     "Reset flows involve email or SMS delivery. Manually test token "
     "entropy, single use, expiry, binding to the account and whether the "
     "response reveals account existence."),
    ("sso-timeout",
     "The failure and timeout behaviour of an external identity provider "
     "needs control of that provider. Ask for a delay or failure toggle, "
     "then observe the rendered error state, timing and any leaked detail."),
    ("stored-xss",
     "Stored output needs a write path that persists the marker. Confirm "
     "that the application is read-only; if any write path exists, submit a "
     "marker and inspect every screen that renders it."),
    ("cdn-cache",
     "Shared-cache poisoning needs the cache layer in front of the origin. "
     "Test with the provider's cache key, a cache-busting parameter and a "
     "header that the edge might include in the key."),
    ("loading-state",
     "The loading screen is transitional. Throttle the client or block the "
     "data call, capture the pre-data HTML and confirm it carries no "
     "customer fields or server-rendered payload."),
]

DEFAULT_ALL = ("websocket,webhook,otp,refresh-token,data-governance,"
               "file-upload,business-logic,mobile-client,logging-monitoring,"
               "third-party-integration,password-reset,sso-timeout,"
               "stored-xss,cdn-cache,loading-state")


def parse_pairs(raw):
    out = {}
    for chunk in (raw or "").split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        key, _, reason = chunk.partition(":")
        if key.strip():
            out[key.strip().lower()] = reason.strip()
    return out


def run(opts):
    started_ts = time.time()
    started_utc = A.utc_now()
    target = A.norm_base(opts.get("target", ""))
    checks = A.Checks()

    selected = [x.strip().lower() for x in
                (opts.get("categories") or DEFAULT_ALL).split(",") if x.strip()]
    overrides = parse_pairs(opts.get("not_applicable"))
    reason_override = (opts.get("reason") or "").strip()

    known = dict(CATEGORIES)
    for name in selected:
        reason = overrides.get(name) or reason_override or known.get(name)
        if not reason:
            checks.info(name, f"{name.replace('-', ' ').title()} â€” not exercised",
                        "Listed in the scope register without a reason; add "
                        "one with --not-applicable \"%s:<reason>\"." % name)
            continue
        checks.info(name, f"{name.replace('-', ' ').title()} â€” not exercised",
                    reason)

    return A.build_result(
        MODULE, target, checks, started_utc, started_ts, 0,
        notes=[
            "This module asserts nothing; the verdict is Cannot Determine by "
            "design. Its rows belong in the report's not-applicable register, "
            "not in the pass/fail matrix.",
        ])


def main(argv):
    if len(argv) < 2:
        print(json.dumps({"status": "error", "error": "Missing target"}))
        return 1
    try:
        print(json.dumps(run(A.parse_args(argv[1:])), indent=2))
        return 0
    except Exception as e:  # noqa: BLE001 - module boundary
        print(json.dumps({"status": "error",
                          "error": f"{type(e).__name__}: {e}"}, indent=2))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))

