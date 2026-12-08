import sys
import json
import ssl
import re
import urllib.request
import urllib.parse
from html.parser import HTMLParser


UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# Ordered from most to least severe
RISK_ORDER = ["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO", "SAFE"]


def risk_rank(level):
    try:
        return RISK_ORDER.index(level)
    except ValueError:
        return len(RISK_ORDER)


def highest_risk(levels):
    """Return the most severe risk level from a list."""
    return min(levels, key=risk_rank) if levels else "SAFE"


# =============================================================================
# HTML PARSER
# Extracts: DOCTYPE presence, <base> tags, <link rel=stylesheet>,
#           <style> @import blocks, and <a> links for crawling.
# =============================================================================

class PageParser(HTMLParser):

    def __init__(self, base_url):
        super().__init__()
        self.base_url = base_url
        self.has_doctype = False

        # <base href="..."> values in document order
        self.base_hrefs = []

        # <link rel="stylesheet" href="...">
        self.link_imports = []

        # @import inside inline <style> blocks
        self.style_block_imports = []

        # Absolute CSS hrefs from <link> (to fetch and scan for @import)
        self.external_css_urls = []

        # <a href="..."> for BFS crawling
        self.page_links = []

        self._in_style = False
        self._style_buf = ""

    # -------------------------------------------------------------------------
    # DOCTYPE
    # -------------------------------------------------------------------------
    def handle_decl(self, decl):
        if decl.strip().upper().startswith("DOCTYPE"):
            self.has_doctype = True

    # -------------------------------------------------------------------------
    # Opening tags
    # -------------------------------------------------------------------------
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)

        if tag == "base":
            href = a.get("href", "").strip()
            if href:
                self.base_hrefs.append(href)

        elif tag == "link":
            rel  = a.get("rel", "").lower()
            href = a.get("href", "").strip()
            if "stylesheet" in rel and href:
                is_rel = _is_relative(href)
                if is_rel:
                    self.link_imports.append({
                        "source":      "link_tag",
                        "href":        href,
                        "is_relative": True,
                        "resolved":    urllib.parse.urljoin(self.base_url, href),
                    })
                else:
                    resolved = urllib.parse.urljoin(self.base_url, href)
                    self.external_css_urls.append(resolved)

        elif tag == "style":
            self._in_style = True
            self._style_buf = ""

        elif tag == "a":
            href = a.get("href", "").strip()
            if href:
                self.page_links.append(urllib.parse.urljoin(self.base_url, href))

    # -------------------------------------------------------------------------
    # Closing tags
    # -------------------------------------------------------------------------
    def handle_endtag(self, tag):
        if tag == "style":
            self._in_style = False
            imports = _parse_css_imports(self._style_buf, self.base_url, "style_block")
            self.style_block_imports.extend(imports)
            self._style_buf = ""

    # -------------------------------------------------------------------------
    # Text
    # -------------------------------------------------------------------------
    def handle_data(self, data):
        if self._in_style:
            self._style_buf += data


# =============================================================================
# CSS HELPERS
# =============================================================================

_CSS_IMPORT_RE = re.compile(
    r"""@import\s+(?:url\s*\(\s*)?['"]?([^'"\s\);]+)['"]?\s*\)?""",
    re.IGNORECASE,
)


def _is_relative(href):
    parsed = urllib.parse.urlparse(href)
    return not (parsed.scheme or href.startswith("//"))


def _parse_css_imports(css_text, base_url, source_label):
    """Return list of relative @import dicts found in CSS text."""
    results = []
    for m in _CSS_IMPORT_RE.finditer(css_text):
        href = m.group(1).strip()
        if not href or href.startswith("data:"):
            continue
        is_rel = _is_relative(href)
        if is_rel:
            results.append({
                "source":      source_label,
                "href":        href,
                "is_relative": True,
                "resolved":    urllib.parse.urljoin(base_url, href),
            })
    return results


# =============================================================================
# HTTP HELPERS
# =============================================================================

def _ssl_ctx():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def fetch_page(url):
    """GET a page. Returns (headers_dict_lowercase, body_str)."""
    req = urllib.request.Request(url)
    req.add_header("User-Agent", UA)
    req.add_header("Accept", "text/html,*/*;q=0.8")
    with urllib.request.urlopen(req, timeout=15, context=_ssl_ctx()) as r:
        headers = {k.lower(): v for k, v in r.headers.items()}
        body = r.read().decode("utf-8", errors="replace")
    return headers, body


def fetch_css(url):
    """GET a CSS file. Returns body string or None on error."""
    try:
        req = urllib.request.Request(url)
        req.add_header("User-Agent", UA)
        req.add_header("Accept", "text/css,*/*;q=0.1")
        with urllib.request.urlopen(req, timeout=10, context=_ssl_ctx()) as r:
            return r.read().decode("utf-8", errors="replace")
    except Exception:
        return None


def probe_path(url):
    """
    HEAD-probe a resolved import path.
    Returns a dict with:
      reachable     - bool
      status_code   - int or None
      content_type  - str
      is_css        - bool  (server explicitly says text/css)
      nosniff       - bool  (this resource's own nosniff header)
      error         - str (only on exception)
    """
    try:
        req = urllib.request.Request(url, method="HEAD")
        req.add_header("User-Agent", UA)
        with urllib.request.urlopen(req, timeout=10, context=_ssl_ctx()) as r:
            h = {k.lower(): v for k, v in r.headers.items()}
            ct = h.get("content-type", "")
            return {
                "reachable":    True,
                "status_code":  r.status,
                "content_type": ct,
                "is_css":       "text/css" in ct.lower(),
                "nosniff":      "nosniff" in h.get("x-content-type-options", "").lower(),
            }
    except urllib.error.HTTPError as e:
        return {
            "reachable":    False,
            "status_code":  e.code,
            "content_type": "",
            "is_css":       False,
            "nosniff":      False,
        }
    except Exception as e:
        return {
            "reachable":    False,
            "status_code":  None,
            "content_type": "",
            "is_css":       False,
            "nosniff":      False,
            "error":        str(e),
        }


# =============================================================================
# MITIGATION ANALYSIS
# =============================================================================

def analyse_base_tags(base_hrefs):
    """
    Classify each <base> href.
    Only absolute URLs or root-relative '/' paths redirect resolution away
    from the page path — and ONLY for <link> tags, never for @import.
    """
    entries = []
    for href in base_hrefs:
        p = urllib.parse.urlparse(href)
        if p.scheme in ("http", "https") and p.netloc:
            kind = "absolute_url"
        elif href.startswith("/"):
            kind = "root_relative"
        else:
            kind = "other"
        entries.append({"href": href, "type": kind})

    effective = any(e["type"] in ("absolute_url", "root_relative") for e in entries)
    return {
        "count":                              len(entries),
        "entries":                            entries,
        "mitigates_link_tags":                effective,
        "mitigates_style_imports":            False,  # Never — CSS parser ignores <base>
        "mitigates_external_css_imports":     False,  # Never
    }


def parse_csp(raw):
    """Parse Content-Security-Policy header into structured form."""
    if not raw:
        return {
            "present":           False,
            "raw":               None,
            "style_src":         None,
            "restricts_styles":  False,
            "has_unsafe_inline": False,
            "has_nonce":         False,
        }

    directives = {}
    for part in raw.split(";"):
        tokens = part.strip().split()
        if tokens:
            directives[tokens[0].lower()] = tokens[1:]

    # style-src takes precedence over default-src for CSS
    style_tokens = directives.get("style-src") or directives.get("default-src") or []
    style_src_str = " ".join(style_tokens)

    unsafe_inline = "'unsafe-inline'" in style_src_str.lower()
    has_nonce     = "'nonce-" in style_src_str.lower() or re.search(r"'nonce-[^']+'" , style_src_str, re.I) is not None
    # Restricts styles = style-src exists AND does not have unsafe-inline wildcard
    restricts     = bool(style_tokens) and not unsafe_inline

    return {
        "present":           True,
        "raw":               raw,
        "style_src":         style_src_str or None,
        "restricts_styles":  restricts,
        "has_unsafe_inline": unsafe_inline,
        "has_nonce":         has_nonce,
    }


# =============================================================================
# PER-IMPORT RISK ASSESSMENT
# Full decision tree based on our discussion:
#
#  1. Is the resolved path reachable?           No  → INFO
#  2. Does the server return text/css?          Yes → CRITICAL (unless CSP blocks it)
#  3. Is nosniff set (page or resource)?
#       Yes → LOW (sniffing blocked, but path still open)
#       No  → continue...
#  4. Import source matters:
#       style_block / external_css_import → <base> has NO effect → HIGH
#       link_tag + effective <base>        → MEDIUM (partial mitigation)
#       link_tag + no <base>               → HIGH
#  5. CSP style-src present and restrictive?   Downgrade one level.
#  6. No DOCTYPE?                              Upgrade risk one notch.
# =============================================================================

def assess_import(imp, probe, page_nosniff, base_analysis, has_doctype, csp):
    source   = imp["source"]
    resolved = imp["resolved_url"]

    # --- Step 1: reachability ---
    if not probe["reachable"]:
        return {
            "risk":   "INFO",
            "reason": (
                f"Resolved path {resolved} is not reachable "
                f"(HTTP {probe.get('status_code', 'error')}). "
                "No active exploitation path exists right now, "
                "but could become exploitable if the path is created."
            ),
        }

    nosniff_active   = page_nosniff or probe["nosniff"]
    base_helps       = (source == "link_tag" and base_analysis["mitigates_link_tags"])
    doctype_note     = (
        "Standards mode active (<!DOCTYPE html> present)."
        if has_doctype else
        "NO <!DOCTYPE html> — page is in quirks mode; browsers sniff more aggressively."
    )
    base_note_link   = (
        "<base> tag is present and redirects <link> resolution — "
        "partially mitigates path confusion, but an attacker who can inject "
        "content before your <base> tag can override it."
        if base_helps else
        "No effective <base> tag — <link> path resolves directly from page URL."
    )
    base_note_import = (
        "NOTE: <base> tag has ZERO effect on @import resolution inside "
        "CSS (style blocks or external files) — the CSS parser ignores it."
    )

    # --- Step 2: server returns text/css ---
    if probe["is_css"]:
        # The browser needs no sniffing — it IS CSS according to the server.
        # nosniff is irrelevant. Only CSP style-src can stop application.
        if csp["restricts_styles"]:
            return {
                "risk":   "MEDIUM",
                "reason": (
                    f"Server returns Content-Type: text/css at {resolved}. "
                    "nosniff cannot help here — sniffing is not needed. "
                    f"CSP style-src is present ({csp['style_src']}) and may restrict "
                    "application of this CSS, but verify it covers this exact path/origin "
                    "and that unsafe-inline is not set elsewhere."
                ),
            }
        return {
            "risk":   "CRITICAL",
            "reason": (
                f"Server explicitly returns Content-Type: text/css at {resolved}. "
                "The browser will apply this as CSS without any content sniffing. "
                "X-Content-Type-Options: nosniff and <base> tags are BOTH irrelevant here. "
                "An attacker who can influence the content at this path has a direct, "
                "unconditional CSS injection channel. "
                "Only input sanitisation, path isolation, or a strict CSP style-src can stop this."
            ),
        }

    # Server exists but returns non-CSS — sniffing attack vector from here down

    # --- Step 3: nosniff ---
    if nosniff_active:
        source_label = probe.get("nosniff") and "resource" or "page"
        base = (
            "MEDIUM" if (source == "link_tag" and not base_helps and not csp["restricts_styles"])
            else "LOW"
        )
        return {
            "risk":   base,
            "reason": (
                f"nosniff is set on the {source_label} response — "
                "content-type sniffing is blocked, so the browser will not treat "
                f"a non-CSS response at {resolved} as a stylesheet. "
                "However: if the server ever starts returning text/css at this path "
                "(e.g. a misconfigured endpoint or routing change), exploitation "
                "resumes with no warning. "
                f"Add a CSP style-src to fully close this. {doctype_note}"
            ),
        }

    # --- Step 4: no nosniff — source-specific assessment ---
    if source == "style_block":
        risk = "HIGH" if has_doctype else "CRITICAL"
        return {
            "risk":   risk,
            "reason": (
                f"@import inside a <style> block resolves to {resolved}. "
                f"{base_note_import} "
                "nosniff is absent — browser can sniff this non-CSS response as CSS. "
                f"{doctype_note} "
                "This is exploitable even when <base href='/'> is present."
            ),
        }

    if source == "external_css_import":
        risk = "HIGH" if has_doctype else "CRITICAL"
        return {
            "risk":   risk,
            "reason": (
                f"@import inside an external CSS file resolves to {resolved}. "
                f"{base_note_import} "
                "nosniff is absent. "
                f"{doctype_note}"
            ),
        }

    # source == "link_tag"
    if base_helps:
        risk = "MEDIUM" if has_doctype else "HIGH"
        return {
            "risk":   risk,
            "reason": (
                f"<link rel=stylesheet> with relative href resolves to {resolved}. "
                f"{base_note_link} "
                "nosniff is absent — if an attacker injects their own <base> tag "
                "before yours (e.g. via unsanitised input before <head>), "
                "or if your base tag points to a path that can be manipulated, "
                "exploitation is possible. "
                f"{doctype_note}"
            ),
        }

    # No base, no nosniff, link tag
    risk = "HIGH" if has_doctype else "CRITICAL"
    return {
        "risk":   risk,
        "reason": (
            f"<link rel=stylesheet> with relative href resolves to {resolved}. "
            f"{base_note_link} "
            "nosniff is absent. "
            "Browser will fetch this path and can sniff the response as CSS. "
            f"{doctype_note}"
        ),
    }


# =============================================================================
# RESOLVE IMPORT URL
# For <link> tags with an effective base tag, re-resolve from the base root.
# =============================================================================

def resolve_import_url(imp, base_analysis, page_url):
    if imp["source"] == "link_tag" and base_analysis["mitigates_link_tags"]:
        # Find the first effective base href
        for entry in base_analysis["entries"]:
            if entry["type"] in ("absolute_url", "root_relative"):
                if entry["type"] == "absolute_url":
                    return urllib.parse.urljoin(entry["href"], imp["href"])
                else:
                    parsed = urllib.parse.urlparse(page_url)
                    root = f"{parsed.scheme}://{parsed.netloc}/"
                    return urllib.parse.urljoin(root, imp["href"])
    return imp["resolved"]


# =============================================================================
# CORE PAGE SCANNER
# =============================================================================

def scan_page(url):
    result = {
        "url":                url,
        "status":             "success",
        "overall_risk":       "SAFE",
        "summary":            "",
        "has_doctype":        False,
        "base_tags":          {},
        "header_mitigations": {},
        "csp":                {},
        "imports":            [],
        "mitigations_active": [],
        "mitigations_missing":[],
        "recommendations":    [],
    }

    # --- Fetch page -------------------------------------------------------
    try:
        page_headers, body = fetch_page(url)
    except Exception as e:
        result["status"] = "error"
        result["error"]  = str(e)
        return result

    # --- Parse HTML -------------------------------------------------------
    parser = PageParser(base_url=url)
    try:
        parser.feed(body)
    except Exception:
        pass

    result["has_doctype"] = parser.has_doctype

    # --- Base tag analysis ------------------------------------------------
    base_analysis = analyse_base_tags(parser.base_hrefs)
    result["base_tags"] = base_analysis

    # --- Header analysis --------------------------------------------------
    page_nosniff = "nosniff" in page_headers.get("x-content-type-options", "").lower()
    csp          = parse_csp(page_headers.get("content-security-policy"))

    result["header_mitigations"] = {
        "x-content-type-options": {
            "present": bool(page_headers.get("x-content-type-options")),
            "value":   page_headers.get("x-content-type-options"),
            "nosniff": page_nosniff,
        },
        "content-security-policy": csp,
        "x-frame-options": {
            "present": bool(page_headers.get("x-frame-options")),
            "value":   page_headers.get("x-frame-options"),
        },
        "referrer-policy": {
            "present": bool(page_headers.get("referrer-policy")),
            "value":   page_headers.get("referrer-policy"),
        },
        "strict-transport-security": {
            "present": bool(page_headers.get("strict-transport-security")),
            "value":   page_headers.get("strict-transport-security"),
        },
    }
    result["csp"] = csp

    # --- Collect all relative imports -------------------------------------
    all_imports = []

    # 1. <link rel=stylesheet> relative hrefs
    all_imports.extend(parser.link_imports)

    # 2. @import inside <style> blocks (base never helps these)
    all_imports.extend(parser.style_block_imports)

    # 3. @import inside external CSS files (fetch each and parse)
    visited_css = set()
    for css_url in parser.external_css_urls:
        if css_url in visited_css:
            continue
        visited_css.add(css_url)
        css_text = fetch_css(css_url)
        if css_text:
            ext_imports = _parse_css_imports(css_text, css_url, "external_css_import")
            all_imports.extend(ext_imports)

    if not all_imports:
        result["overall_risk"] = "SAFE"
        result["summary"]      = "No path-relative stylesheet imports detected. PRSSI not applicable to this page."
        return result

    # --- Assess each import -----------------------------------------------
    import_results = []
    risk_levels    = []

    for imp in all_imports:
        resolved_url = resolve_import_url(imp, base_analysis, url)
        probe        = probe_path(resolved_url)
        assessment   = assess_import(
            imp, probe, page_nosniff, base_analysis, parser.has_doctype, csp
        )

        import_results.append({
            **imp,
            "resolved_url": resolved_url,
            "probe":        probe,
            "risk":         assessment["risk"],
            "reason":       assessment["reason"],
        })
        risk_levels.append(assessment["risk"])

    overall = highest_risk(risk_levels)
    result["imports"]      = import_results
    result["overall_risk"] = overall

    # --- Mitigations present / missing ------------------------------------
    active  = []
    missing = []
    recs    = []

    if page_nosniff:
        active.append("X-Content-Type-Options: nosniff")
    else:
        missing.append("X-Content-Type-Options: nosniff")
        recs.append(
            "Add 'X-Content-Type-Options: nosniff' to all HTTP responses. "
            "This is the primary mitigation against sniffing-based PRSSI."
        )

    if csp["present"]:
        if csp["restricts_styles"]:
            active.append(f"CSP style-src (restrictive): {csp['style_src']}")
        else:
            active.append("CSP present (style-src not restrictive or missing)")
            missing.append("CSP style-src directive with no unsafe-inline")
            recs.append(
                "Strengthen your CSP: add 'style-src' with explicit allowed sources "
                "and remove 'unsafe-inline'. Consider nonce-based CSP for inline styles."
            )
    else:
        missing.append("Content-Security-Policy with style-src")
        recs.append(
            "Add a Content-Security-Policy header with a restrictive style-src. "
            "This is the ONLY mitigation effective when the server returns text/css at a relative path."
        )

    if base_analysis["mitigates_link_tags"]:
        active.append(
            f"<base> tag ({', '.join(e['href'] for e in base_analysis['entries'])}) — "
            "mitigates <link> imports only, NOT @import in <style> blocks"
        )
    else:
        missing.append("<base href='/'> (partial mitigation for <link> imports only)")

    if parser.has_doctype:
        active.append("<!DOCTYPE html> — standards mode (reduces quirks-mode sniff aggressiveness)")
    else:
        missing.append("<!DOCTYPE html> — page in quirks mode")
        recs.append("Add <!DOCTYPE html> to force standards mode and reduce browser sniff aggressiveness.")

    # Warn about @import in style blocks if base tag is relied upon
    has_style_imports = any(i["source"] in ("style_block", "external_css_import") for i in import_results)
    if base_analysis["mitigates_link_tags"] and has_style_imports:
        recs.append(
            "IMPORTANT: Your <base> tag does NOT protect @import statements inside "
            "<style> blocks or external CSS files. Those are resolved by the CSS parser "
            "which ignores <base>. Only nosniff and CSP style-src protect those."
        )

    result["mitigations_active"]  = active
    result["mitigations_missing"] = missing
    result["recommendations"]     = recs

    # --- Summary ----------------------------------------------------------
    by_source = {}
    for i in import_results:
        by_source.setdefault(i["source"], []).append(i)

    critical_count = sum(1 for i in import_results if i["risk"] == "CRITICAL")
    high_count     = sum(1 for i in import_results if i["risk"] == "HIGH")
    medium_count   = sum(1 for i in import_results if i["risk"] == "MEDIUM")

    result["summary"] = (
        f"Overall risk: {overall}. "
        f"{len(all_imports)} relative import(s) found — "
        f"{len(by_source.get('link_tag', []))} via <link>, "
        f"{len(by_source.get('style_block', []))} via @import in <style> blocks, "
        f"{len(by_source.get('external_css_import', []))} via @import in external CSS. "
        f"Risk breakdown: {critical_count} CRITICAL, {high_count} HIGH, {medium_count} MEDIUM."
    )

    return result


# =============================================================================
# BFS CRAWLER
# =============================================================================

def crawl_and_scan(start_url, max_depth):
    parsed  = urllib.parse.urlparse(start_url)
    origin  = f"{parsed.scheme}://{parsed.netloc}"
    visited = set()
    queue   = [(start_url, 0)]
    results = []

    while queue:
        url, depth = queue.pop(0)
        if url in visited:
            continue
        visited.add(url)

        page_result = scan_page(url)
        results.append(page_result)

        if depth < max_depth and page_result.get("status") == "success":
            try:
                _, body = fetch_page(url)
                p = PageParser(base_url=url)
                p.feed(body)
                for link in p.page_links:
                    if link not in visited and link.startswith(origin):
                        queue.append((link, depth + 1))
            except Exception:
                pass

    return results


# =============================================================================
# ENTRY POINT
# =============================================================================

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(json.dumps({"status": "error", "error": "Missing target URL"}))
        sys.exit(1)

    target = sys.argv[1].strip()
    depth  = 1

    if len(sys.argv) > 2:
        try:
            depth = max(0, int(sys.argv[2]))
        except (ValueError, TypeError):
            depth = 1

    if not target.startswith("http"):
        target = "https://" + target

    pages = [scan_page(target)] if depth == 0 else crawl_and_scan(target, max_depth=depth)

    # Group by overall risk
    grouped = {r: [] for r in RISK_ORDER}
    for page in pages:
        grouped.setdefault(page.get("overall_risk", "SAFE"), []).append(page)

    output = {
        "status": "success",
        "summary": {
            "pages_scanned": len(pages),
            "critical":      len(grouped.get("CRITICAL", [])),
            "high":          len(grouped.get("HIGH", [])),
            "medium":        len(grouped.get("MEDIUM", [])),
            "low":           len(grouped.get("LOW", [])),
            "info":          len(grouped.get("INFO", [])),
            "safe":          len(grouped.get("SAFE", [])),
        },
        "pages_by_risk": {k: v for k, v in grouped.items() if v},
    }

    print(json.dumps(output, indent=2))
