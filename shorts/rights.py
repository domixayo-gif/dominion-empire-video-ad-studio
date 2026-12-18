"""Source-rights gate. A source is usable only if licence is allowed AND it has been approved."""
LICENSE_ALIASES = {
    "creativecommon": "cc-by", "creative commons": "cc-by", "cc by": "cc-by", "cc-by": "cc-by",
    "cc0": "cc0", "public domain": "public-domain", "public-domain": "public-domain", "publicdomain": "public-domain",
    "owned": "owned", "permission": "permission",
}


def normalise_license(value):
    return LICENSE_ALIASES.get(str(value or "").strip().lower(), str(value or "").strip().lower())


def license_from_url(url):
    """Map a Creative Commons licence URL (e.g. from archive.org) to a licence id; NC/ND -> unusable."""
    u = (url or "").lower()
    if "publicdomain/zero" in u:
        return "cc0"
    if "publicdomain" in u:
        return "public-domain"
    if "/licenses/by/" in u or u.rstrip("/").endswith("/licenses/by"):
        return "cc-by"
    return "unusable:" + u if u else ""


def check_source(source, cfg):
    """Return (ok, reason). Never usable without licence, owner/attribution info and approved status."""
    lic = normalise_license(source.get("license"))
    if lic not in cfg["allowed_licenses"]:
        return False, f"licence '{lic or 'unknown'}' not permitted"
    if source.get("status") != "approved":
        return False, f"status is '{source.get('status')}', needs approval"
    if not (source.get("owner") or source.get("channel")):
        return False, "no ownership information recorded"
    if lic == "cc-by" and not source.get("attribution"):
        return False, "CC-BY requires attribution text"
    if lic in ("owned", "permission") and not source.get("evidence"):
        return False, "no permission evidence recorded"
    return True, "ok"


def attribution_line(source):
    if source.get("attribution"):
        return source["attribution"]
    return f"Source: {source.get('title') or source['url']} ({source.get('owner') or source.get('channel')}), {source['url']}"
