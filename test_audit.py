#!/usr/bin/env python3
"""Offline tests for stripe_delivery_audit.

No network, no Stripe key. HTTP answers are injected, so every claim in the
README has a test behind it: a paid link that 404s is CRITICAL, a link that
shows Stripe's receipt and nothing else is HIGH, and a redirect that only looks
fine (HTTP 200 with "page not found") is CRITICAL too.

    python -m pytest test_audit.py -q
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import stripe_delivery_audit as sda  # noqa: E402


def link(**kw):
    base = {"id": "plink_1", "url": "https://buy.stripe.com/abc", "active": True,
            "metadata": {}}
    base.update(kw)
    return base


def redirect(url, **kw):
    return link(after_completion={"type": "redirect", "redirect": {"url": url}}, **kw)


def hosted(**kw):
    return link(after_completion={"type": "hosted_confirmation",
                                  "hosted_confirmation": {"custom_message": "Thanks"}}, **kw)


class FakeHTTP:
    """Map url -> (status, final, body, headers); unknown urls answer 200/ok."""

    def __init__(self, table):
        self.table = table
        self.calls = []

    def __call__(self, url, timeout=20, headers=None, retries=2):
        self.calls.append(url)
        if url in self.table:
            return self.table[url]
        return 200, url, "<html><title>Delivery</title><body>" + "x" * 300 + "</body></html>", {}


def test_live_redirect_is_ok(monkeypatch):
    monkeypatch.setattr(sda, "http_get", FakeHTTP({}))
    row = sda.classify(redirect("https://shop.example/thanks.html"))
    assert row["severity"] == "OK"
    assert row["http"] == 200


def test_404_after_payment_is_critical(monkeypatch):
    monkeypatch.setattr(sda, "http_get", FakeHTTP({
        "https://shop.example/thanks.html": (404, "https://shop.example/thanks.html",
                                             "<html>Not Found</html>", {})}))
    row = sda.classify(redirect("https://shop.example/thanks.html"))
    assert row["severity"] == "CRITICAL"
    assert "404" in row["reason"]


def test_soft_404_is_critical(monkeypatch):
    body = "<html><head><title>Page not found</title></head><body>" + "x" * 400 + "</body></html>"
    monkeypatch.setattr(sda, "http_get", FakeHTTP({
        "https://shop.example/thanks.html": (200, "https://shop.example/thanks.html", body, {})}))
    row = sda.classify(redirect("https://shop.example/thanks.html"))
    assert row["severity"] == "CRITICAL"
    assert row["soft_404"] is True


def test_empty_200_is_critical(monkeypatch):
    monkeypatch.setattr(sda, "http_get", FakeHTTP({
        "https://shop.example/thanks.html": (200, "https://shop.example/thanks.html", " ", {})}))
    row = sda.classify(redirect("https://shop.example/thanks.html"))
    assert row["severity"] == "CRITICAL"


def test_server_error_is_critical(monkeypatch):
    monkeypatch.setattr(sda, "http_get", FakeHTTP({
        "https://shop.example/thanks.html": (502, "https://shop.example/thanks.html", "", {})}))
    assert sda.classify(redirect("https://shop.example/thanks.html"))["severity"] == "CRITICAL"


def test_unreachable_is_critical(monkeypatch):
    monkeypatch.setattr(sda, "http_get", FakeHTTP({
        "https://shop.example/thanks.html": (0, "https://shop.example/thanks.html", "",
                                             {"error": "URLError: name resolution"})}))
    row = sda.classify(redirect("https://shop.example/thanks.html"))
    assert row["severity"] == "CRITICAL"
    assert "unreachable" in row["reason"]


def test_hosted_confirmation_delivers_nothing():
    row = sda.classify(hosted())
    assert row["severity"] == "HIGH"
    assert "nothing is delivered" in row["reason"]


def test_unset_after_completion_is_high():
    row = sda.classify(link())
    assert row["after_completion"] == "unset"
    assert row["severity"] == "HIGH"


def test_non_http_target_is_critical():
    row = sda.classify(redirect("mailto:someone@example.com"))
    assert row["severity"] == "CRITICAL"


def test_plain_http_warns_but_still_checks(monkeypatch):
    monkeypatch.setattr(sda, "http_get", FakeHTTP({}))
    row = sda.classify(redirect("http://shop.example/thanks.html"))
    assert row["severity"] == "HIGH"
    assert "plain http" in row["reason"]


def test_legacy_after_completion_type_shape():
    l = link(after_completion_type="redirect", after_completion={"redirect_url": "https://x.example/t"})
    kind, url = sda.target_of(l)
    assert kind == "redirect" and url == "https://x.example/t"


def test_expect_text_upgrades_a_page_that_lost_its_files(monkeypatch):
    monkeypatch.setattr(sda, "http_get", FakeHTTP({}))
    row = sda.classify(redirect("https://shop.example/thanks.html"),
                       expect_text="download your licence")
    assert row["severity"] == "HIGH"
    assert "expected text" in row["reason"]


def test_no_check_skips_the_network(monkeypatch):
    fake = FakeHTTP({})
    monkeypatch.setattr(sda, "http_get", fake)
    row = sda.classify(redirect("https://shop.example/thanks.html"), check=False)
    assert fake.calls == []
    assert row["severity"] == "OK"


def test_fix_plan_never_touches_working_links(monkeypatch):
    monkeypatch.setattr(sda, "http_get", FakeHTTP({
        "https://shop.example/gone.html": (404, "https://shop.example/gone.html", "", {})}))
    rows = [
        sda.classify(redirect("https://shop.example/thanks.html")),
        sda.classify(redirect("https://shop.example/gone.html")),
        sda.classify(hosted()),
    ]
    plan = sda.fix_plan(rows, "https://shop.example/thanks.html?link={id}")
    assert len(plan) == 2  # the working redirect stays untouched
    assert all(p["to"].startswith("https://shop.example/thanks.html?link=") for p in plan)
    assert {p["from"] for p in plan} == {"https://shop.example/gone.html", None}


def test_summary_counts(monkeypatch):
    monkeypatch.setattr(sda, "http_get", FakeHTTP({
        "https://shop.example/gone.html": (410, "https://shop.example/gone.html", "", {})}))
    rows = [sda.classify(redirect("https://shop.example/thanks.html")),
            sda.classify(redirect("https://shop.example/gone.html")),
            sda.classify(hosted())]
    assert sda.summarise(rows) == {"OK": 1, "CRITICAL": 1, "HIGH": 1}


def test_links_file_accepts_api_envelope_and_bare_list(tmp_path):
    p1 = tmp_path / "a.json"
    p1.write_text(json.dumps({"data": [link()]}), encoding="utf-8")
    p2 = tmp_path / "b.json"
    p2.write_text(json.dumps([link(), link(id="plink_2")]), encoding="utf-8")
    assert len(sda.load_links_file(p1)) == 1
    assert len(sda.load_links_file(p2)) == 2


def test_cli_exit_codes(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sda, "http_get", FakeHTTP({
        "https://shop.example/gone.html": (404, "https://shop.example/gone.html", "", {})}))
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"data": [redirect("https://shop.example/gone.html")]}),
                   encoding="utf-8")
    assert sda.main(["--links-file", str(bad)]) == 1
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"data": [redirect("https://shop.example/thanks.html")]}),
                    encoding="utf-8")
    assert sda.main(["--links-file", str(good)]) == 0
    out = capsys.readouterr().out
    assert "CRITICAL" in out


def test_cli_reports_missing_key_without_crashing(monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    assert sda.main([]) == 2


def test_label_prefers_metadata():
    assert sda.label_of(link(metadata={"product": "Dunning letters"})) == "Dunning letters"
