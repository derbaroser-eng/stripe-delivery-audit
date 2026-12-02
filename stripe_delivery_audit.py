#!/usr/bin/env python3
"""stripe-delivery-audit - find payment links that take money and deliver nothing.

The bug this exists for
-----------------------
A Stripe Payment Link has an `after_completion` setting. If it is left at the
default (`hosted_confirmation`), the buyer pays and then sees a receipt page:
no file, no download, no instructions. Stripe did its job; nothing was
delivered. If it is set to `redirect` and the destination rots, the buyer pays
and lands on a 404. Both failures are silent - the payment succeeds, so the
dashboard shows revenue, and the first signal is a refund request or a
chargeback.

This tool enumerates the active Payment Links on an account and resolves, for
every one of them, where a buyer actually ends up after paying. It flags:

  CRITICAL  redirect target is unreachable, returns 4xx/5xx, is not https, or
            is a soft 404 (HTTP 200 with "page not found" content)
  HIGH      hosted_confirmation - the buyer is handed no delivery at all
  OK        redirect target answers with real content

It never needs write access: a restricted key with read permission is enough.
`--fix-template` produces the exact update plan, and `--apply` performs it.

    export STRIPE_SECRET_KEY=rk_live_...
    python stripe_delivery_audit.py
    python stripe_delivery_audit.py --json audit.json
    python stripe_delivery_audit.py --fix-template 'https://shop.example/thanks.html?link={id}' --apply

Exit codes: 0 every link delivers, 1 at least one problem, 2 the audit could not
run (bad key, network, malformed input). Designed to be safe in CI.

Stdlib only. No dependencies, no telemetry, no writes unless --apply.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.stripe.com/v1"
UA = "stripe-delivery-audit/1.0 (+https://github.com/derbaroser-eng/stripe-delivery-audit)"
SOFT_404 = re.compile(
    r"(page\s+not\s+found|404\s*(?:-|:)?\s*not\s+found|not\s+found\s*\(404\)|"
    r"this\s+page\s+(?:could\s+not|cannot)\s+be\s+found|"
    r"error\s*404|nothing\s+(?:was\s+)?found\s+here|seite\s+nicht\s+gefunden|"
    r"page\s+introuvable|pagina\s+non\s+trovata)", re.I)


# --------------------------------------------------------------------------- http
def http_get(url, timeout=20, headers=None, retries=2):
    """GET a URL, follow redirects, return (status, final_url, body, headers).

    Never raises for HTTP status; raises only when the URL cannot be parsed.
    """
    hdrs = {"User-Agent": UA, "Accept": "text/html,application/json;q=0.9,*/*;q=0.8"}
    if headers:
        hdrs.update(headers)
    last = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=hdrs, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read(200_000)
                enc = r.headers.get_content_charset() or "utf-8"
                try:
                    body = raw.decode(enc, "replace")
                except LookupError:
                    body = raw.decode("utf-8", "replace")
                return r.status, r.geturl(), body, dict(r.headers)
        except urllib.error.HTTPError as e:  # real HTTP answer, still evidence
            try:
                body = e.read(200_000).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                body = ""
            return e.code, url, body, dict(e.headers or {})
        except Exception as e:  # noqa: BLE001 - DNS, TLS, timeout
            last = e
            if attempt < retries:
                time.sleep(0.6 * (attempt + 1))
    return 0, url, "", {"error": "%s: %s" % (type(last).__name__, last)}


def stripe_get(key, path, params=None, timeout=30):
    qs = ("?" + urllib.parse.urlencode(params, doseq=True)) if params else ""
    url = "%s%s%s" % (API, path, qs)
    status, _, body, headers = http_get(url, timeout=timeout,
                                        headers={"Authorization": "Bearer %s" % key,
                                                 "Accept": "application/json"}, retries=1)
    if status == 0:
        raise RuntimeError("cannot reach Stripe: %s" % (headers.get("error") or "network"))
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        raise RuntimeError("Stripe returned non-JSON (HTTP %s): %s" % (status, body[:200]))
    if status >= 400:
        msg = (data.get("error") or {}).get("message") or body[:200]
        raise RuntimeError("Stripe HTTP %s: %s" % (status, msg))
    return data


def stripe_post(key, path, params):
    data = urllib.parse.urlencode(params, doseq=True).encode()
    req = urllib.request.Request("%s%s" % (API, path), data=data, method="POST",
                                 headers={"Authorization": "Bearer %s" % key,
                                          "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


# ---------------------------------------------------------------------- fetching
def list_payment_links(key, limit=None):
    """All active Payment Links, following pagination."""
    out, after = [], None
    page = 0
    while True:
        params = {"active": "true", "limit": 100}
        if after:
            params["starting_after"] = after
        data = stripe_get(key, "/payment_links", params)
        batch = data.get("data", [])
        out.extend(batch)
        page += 1
        if limit and len(out) >= limit:
            return out[:limit]
        if not data.get("has_more") or not batch:
            return out
        after = batch[-1]["id"]
        if page > 200:  # defensive: never loop forever on a bad API answer
            return out


def load_links_file(path):
    """Read a saved Payment Link export (API response or a bare list)."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    links = data.get("data") if isinstance(data, dict) else data
    if not isinstance(links, list):
        raise RuntimeError("links file does not contain a list of links")
    return links


# ---------------------------------------------------------------------- analysis
def target_of(link):
    """Return (kind, url) where kind is 'redirect', 'hosted_confirmation' or 'unset'.

    Stripe sends `after_completion` as an object; older or hand-made exports may
    carry only `after_completion_type`. Both shapes are handled.
    """
    ac = link.get("after_completion") or {}
    kind = ac.get("type") or link.get("after_completion_type") or "unset"
    if kind == "redirect":
        url = (ac.get("redirect") or {}).get("url") or ac.get("redirect_url") or ""
        return "redirect", url
    return kind, None


def classify(link, check=True, expect_text=None, timeout=20):
    """One audit row. `check=False` skips the network fetch of the destination."""
    kind, url = target_of(link)
    row = {
        "id": link.get("id"),
        "url": link.get("url"),
        "active": link.get("active"),
        "name": label_of(link),
        "after_completion": kind,
        "target": url,
        "severity": "OK",
        "reason": "",
        "http": None,
        "final_url": None,
        "soft_404": None,
        "title": None,
    }
    if kind == "redirect":
        if not url:
            row.update(severity="CRITICAL", reason="redirect configured with no URL")
            return row
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https"):
            row.update(severity="CRITICAL", reason="target is not http(s): %s" % parsed.scheme)
            return row
        if parsed.scheme != "https":
            row.update(severity="HIGH", reason="target is plain http - browsers warn and it can be downgraded")
        if not check:
            return row
        status, final, body, headers = http_get(url, timeout=timeout)
        row["http"] = status
        row["final_url"] = final
        title = re.search(r"<title[^>]*>(.*?)</title>", body or "", re.I | re.S)
        row["title"] = (title.group(1).strip()[:120] if title else None)
        if status == 0:
            row.update(severity="CRITICAL",
                       reason="unreachable: %s" % (headers.get("error") or "no answer"))
            return row
        if status in (404, 410):
            row.update(severity="CRITICAL", reason="buyer lands on HTTP %s" % status)
            return row
        if 400 <= status < 500:
            row.update(severity="CRITICAL", reason="buyer lands on HTTP %s" % status)
            return row
        if status >= 500:
            row.update(severity="CRITICAL", reason="delivery server error HTTP %s" % status)
            return row
        head = (body or "")[:4000]
        if SOFT_404.search(head):
            row.update(severity="CRITICAL", soft_404=True,
                       reason="HTTP 200 but the page says it does not exist")
            return row
        if len((body or "").strip()) < 120:
            row.update(severity="CRITICAL",
                       reason="HTTP 200 with an empty/near-empty body (%d bytes)" % len(body or ""))
            return row
        if expect_text and expect_text.lower() not in (body or "").lower():
            row.update(severity="HIGH",
                       reason="page does not contain the expected text %r" % expect_text)
            return row
        if row["severity"] == "OK":
            row["reason"] = "delivery page answers"
        return row
    if kind == "hosted_confirmation":
        row.update(severity="HIGH",
                   reason="buyer sees Stripe's receipt only - nothing is delivered")
        return row
    row.update(severity="HIGH", reason="no after_completion configured")
    return row


def label_of(link):
    """Best available human label without extra API calls."""
    meta = link.get("metadata") or {}
    for k in ("product", "name", "title", "item"):
        if meta.get(k):
            return str(meta[k])[:80]
    custom = ((link.get("custom_text") or {}).get("submit") or {})
    if isinstance(custom, dict) and custom.get("message"):
        return custom["message"][:80]
    return (link.get("url") or link.get("id") or "")[-40:]


def audit(links, check=True, expect_text=None, delay=0.1, timeout=20):
    rows = []
    for i, link in enumerate(links):
        rows.append(classify(link, check=check, expect_text=expect_text, timeout=timeout))
        if check and i + 1 < len(links):
            time.sleep(delay)  # be a good citizen: no hammering a shop
    return rows


def summarise(rows):
    counts = {"CRITICAL": 0, "HIGH": 0, "OK": 0}
    for r in rows:
        counts[r["severity"]] = counts.get(r["severity"], 0) + 1
    return counts


def fix_plan(rows, template, base_url=None):
    """Exact updates needed so every audited link delivers something.

    Only broken links are touched. A link whose redirect already works is left
    alone - rewrites are how delivery pages get overwritten by accident.
    """
    plan = []
    for r in rows:
        if r["severity"] == "OK":
            continue
        # Anything not OK needs a delivery page: a rotted redirect, a plain-http
        # redirect, or - the common case - no redirect at all.
        url = template.format(id=r["id"] or "", link=r["url"] or "",
                              name=urllib.parse.quote_plus(r["name"] or ""))
        plan.append({"id": r["id"], "from": r["target"], "to": url,
                     "why": r["reason"]})
    return plan


def apply_plan(key, plan):
    results = []
    for step in plan:
        try:
            stripe_post(key, "/payment_links/%s" % step["id"],
                        {"after_completion[type]": "redirect",
                         "after_completion[redirect][url]": step["to"]})
            results.append({"id": step["id"], "ok": True})
        except Exception as e:  # noqa: BLE001
            results.append({"id": step["id"], "ok": False, "error": str(e)[:200]})
    return results


# ---------------------------------------------------------------------- printing
def print_table(rows, stream=None):
    stream = stream or sys.stdout
    w = max([len(r["name"] or "") for r in rows] + [4])
    stream.write("%-8s %-*s %-18s %-6s %s\n" % ("SEVERITY", w, "LINK", "AFTER_PAYMENT", "HTTP", "WHY"))
    for r in rows:
        stream.write("%-8s %-*s %-18s %-6s %s\n" % (
            r["severity"], w, (r["name"] or "")[:w], r["after_completion"],
            r["http"] if r["http"] is not None else "-", r["reason"]))


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Audit Stripe Payment Links for buyers who pay and receive nothing.")
    ap.add_argument("--key", default=os.environ.get("STRIPE_SECRET_KEY"),
                    help="Stripe secret or restricted key (default: $STRIPE_SECRET_KEY)")
    ap.add_argument("--links-file", help="audit a saved /v1/payment_links export instead of the API")
    ap.add_argument("--json", dest="json_out", help="write the full report as JSON")
    ap.add_argument("--no-check", action="store_true",
                    help="do not fetch destinations (offline classification only)")
    ap.add_argument("--expect-text", help="require this text on the delivery page")
    ap.add_argument("--limit", type=int, help="audit at most N links")
    ap.add_argument("--timeout", type=float, default=20.0)
    ap.add_argument("--fix-template",
                    help="URL template for broken links; {id}, {link}, {name} are substituted")
    ap.add_argument("--apply", action="store_true",
                    help="actually write the fix plan to Stripe (default: print it)")
    a = ap.parse_args(argv)

    try:
        if a.links_file:
            links = load_links_file(a.links_file)
        else:
            if not a.key:
                raise RuntimeError("no Stripe key: pass --key, set STRIPE_SECRET_KEY, "
                                   "or audit an export with --links-file")
            links = list_payment_links(a.key, limit=a.limit)
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("audit could not run: %s\n" % e)
        return 2

    rows = audit(links, check=not a.no_check, expect_text=a.expect_text, timeout=a.timeout)
    counts = summarise(rows)
    print_table(rows)
    print("\n%d links  %d critical  %d high  %d ok" %
          (len(rows), counts["CRITICAL"], counts["HIGH"], counts["OK"]))

    report = {"generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "checked": not a.no_check, "counts": counts, "links": rows}
    if a.fix_template:
        plan = fix_plan(rows, a.fix_template)
        report["fix_plan"] = plan
        if not plan:
            print("nothing to fix: every link already delivers")
        else:
            print("\nfix plan (%d links):" % len(plan))
            for step in plan:
                print("  %s -> %s" % (step["id"], step["to"]))
            if a.apply:
                if not a.key:
                    sys.stderr.write("--apply needs a Stripe key\n")
                    return 2
                res = apply_plan(a.key, plan)
                report["applied"] = res
                bad = [r for r in res if not r["ok"]]
                print("applied %d, failed %d" % (len(res) - len(bad), len(bad)))
    if a.json_out:
        with open(a.json_out, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=1)
        print("report: %s" % a.json_out)
    return 0 if counts["CRITICAL"] == 0 and counts["HIGH"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
