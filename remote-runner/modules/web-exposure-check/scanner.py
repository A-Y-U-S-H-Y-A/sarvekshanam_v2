import json
import re
import sys

import requests

import vv_common

DIR_MARKERS = [r"<title>\s*Index of /", r"Index of /[^<]{0,200}</h1>",
               r"<title>\s*Directory listing for", r"<h1>Directory listing for",
               r"Directory Listing[^<]{0,80}-\s*[^<]+</title>",
               r"\[To Parent Directory\]", r"<a href=\"\?C=N;O=D\">",
               r"Parent Directory</a>"]
DIR_RE = [re.compile(m, re.IGNORECASE) for m in DIR_MARKERS]
METRIC_RE = re.compile(r"^#\s+(HELP|TYPE)\s+\S+", re.MULTILINE)
SAMPLE_RE = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*(\{[^}]*\})?\s+-?\d", re.MULTILINE)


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
    return u.rstrip("/")


def fetch(url, timeout, insecure):
    # fail-fast existence check: one direct GET (no retries), CERT_NONE for
    # content checks; if http is blackholed from this network, try https sibling.
    for u in ([url] + (["https://" + url[len("http://"):]]
                       if url.lower().startswith("http://") else [])):
        try:
            return requests.get(u, timeout=min(timeout, 6), verify=False,
                                headers={"User-Agent": vv_common.UA,
                                         "Accept": vv_common.ACCEPT})
        except Exception:
            continue
    return None


def check_directory(url, timeout, insecure):
    r = fetch(url + "/", timeout, insecure)
    if r is None:
        return {"verdict": "Cannot Determine", "vulnerable": False}
    body = (r.text or "")[:200000]
    hits = [m.pattern for m in DIR_RE if m.search(body)]
    return {"http_status": r.status_code, "markers_matched": hits,
            "verdict": "Fail" if hits else "Pass", "vulnerable": bool(hits)}


def check_git(url, timeout, insecure):
    evidence = []
    head = fetch(url + "/.git/HEAD", timeout, insecure)
    if head is not None and head.status_code == 200:
        body = (head.text or "").strip()
        if body.lower().startswith("ref:") and re.search(r"refs/(heads|tags|remotes)/", body):
            evidence.append({"path": "/.git/HEAD", "evidence": body[:80]})
    cfg = fetch(url + "/.git/config", timeout, insecure)
    if cfg is not None and cfg.status_code == 200:
        body = cfg.text or ""
        if "[core]" in body and ("repositoryformatversion" in body or "remote" in body):
            evidence.append({"path": "/.git/config", "evidence": "[core] section present"})
    return {"evidence": evidence,
            "verdict": "Fail" if evidence else "Pass", "vulnerable": bool(evidence)}


def check_prometheus(url, timeout, insecure):
    hits = []
    for p in ("/metrics", "/metrics/", "/prometheus/metrics"):
        r = fetch(url + p, timeout, insecure)
        if r is None or r.status_code != 200:
            continue
        body = (r.text or "")[:400000]
        if METRIC_RE.search(body) and SAMPLE_RE.search(body):
            hits.append({"path": p, "metric_lines": len(SAMPLE_RE.findall(body))})
    return {"metrics_endpoints": hits,
            "verdict": "Fail" if hits else "Pass", "vulnerable": bool(hits)}


def main(argv):
    if len(argv) < 2:
        print(json.dumps({"status": "error", "error": "Missing target"}))
        return 1
    opts = parse_args(argv[1:])
    url = normalise_url(opts["target"])
    try:
        directory = check_directory(url, opts["timeout"], opts["insecure"])
        git = check_git(url, opts["timeout"], opts["insecure"])
        prom = check_prometheus(url, opts["timeout"], opts["insecure"])
        fails = [name for name, sub in (("directory_listing", directory),
                                        ("git_exposure", git),
                                        ("prometheus_metrics", prom))
                 if sub.get("vulnerable")]
        print(json.dumps({
            "status": "success",
            "target": url,
            "directory_listing": directory,
            "git_exposure": git,
            "prometheus_metrics": prom,
            "vulnerable": bool(fails),
            "verdict": "Fail" if fails else "Pass",
            "reason": f"Exposed: {', '.join(fails)}" if fails
                      else "No .git / directory-listing / /metrics exposure",
        }, indent=2))
        return 0
    except Exception as e:
        print(json.dumps({"status": "error", "target": url,
                          "error": str(e)}, indent=2))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
