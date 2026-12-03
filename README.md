# stripe-delivery-audit

Find the Stripe Payment Links that take a customer's money and deliver nothing.

A Payment Link has an `after_completion` setting. Left at its default, the buyer
pays and then sees a receipt page: no file, no download, no instructions. Set to
`redirect`, it breaks the moment the destination page moves, and the buyer pays
to land on a 404. Both failures are silent. The payment succeeds, so the
dashboard shows revenue, and the first signal is a refund request, a support
email you cannot answer, or a chargeback.

This script walks every active Payment Link on an account and resolves, for
each one, where a buyer actually ends up after paying.

If you would rather not run it yourself: I audit the account, repair every
link, and send you the before and after evidence. €149 fixed — [have it done
for you](https://buy.stripe.com/5kQcN8daieMEeXfdKg4ko0X).

```
$ python stripe_delivery_audit.py
SEVERITY LINK                 AFTER_PAYMENT      HTTP   WHY
CRITICAL dunning              redirect           404    buyer lands on HTTP 404
CRITICAL contract-extractor   redirect           200    HTTP 200 but the page says it does not exist
HIGH     receipt-processor    hosted_confirmation -      buyer sees Stripe's receipt only - nothing is delivered
OK       art50-conform        redirect           200    delivery page answers

3 links  2 critical  1 high  1 ok
```

## What counts as broken

| Severity | Meaning |
|---|---|
| **CRITICAL** | The redirect target is unreachable, answers 4xx/5xx, is not `https`, is a soft 404 (HTTP 200 with "page not found" content), or returns a near-empty body. The buyer paid and received an error. |
| **HIGH** | `hosted_confirmation` or no `after_completion`: Stripe's receipt is the last thing the buyer sees. Nothing was delivered. |
| **OK** | The redirect target answers with real content. |

Soft-404 detection is the part most link checkers miss: a GitHub Pages site that
loses a file often serves a 200 with a "Page not found" body, so a plain status
check calls it healthy while the customer calls it fraud.

## Install

One file, standard library only, Python 3.8+.

```bash
curl -O https://raw.githubusercontent.com/derbaroser-eng/stripe-delivery-audit/main/stripe_delivery_audit.py
```

## Use

```bash
export STRIPE_SECRET_KEY=rk_live_...      # a read-only restricted key is enough
python stripe_delivery_audit.py                          # human table
python stripe_delivery_audit.py --json audit.json        # machine report
python stripe_delivery_audit.py --expect-text "download"  # also require real content
python stripe_delivery_audit.py --no-check                # offline classification only
python stripe_delivery_audit.py --links-file export.json  # audit a saved export, no key
```

Exit codes are CI-friendly: `0` every link delivers, `1` at least one problem,
`2` the audit could not run.

## Fix mode

`--fix-template` builds the exact update plan; nothing is written unless you add
`--apply`. Working links are never touched, because rewriting a healthy redirect
is how delivery pages get overwritten by accident.

```bash
python stripe_delivery_audit.py \
  --fix-template 'https://shop.example/thanks.html?link={id}' \
  --apply
```

Then run it again with no flags: the audit is the proof that the fix landed.

## Real numbers

Run against a live store on 2 December 2026: **56 active Payment Links**. 43 of
them used `hosted_confirmation` (buyers paid and received nothing) and 11
redirected to pages that returned HTTP 404. All 56 were repaired and re-audited
to `0 critical, 0 high, 56 ok`.

## Tests

```bash
python -m pytest test_audit.py -q     # 19 tests, no network, no key
```

The tests inject HTTP answers, so every rule above - including the soft 404 and
the "expected text" check - is pinned by a failing case first.

## Limits, stated plainly

- It audits **Payment Links**. Checkout Sessions created in code are your
  responsibility at creation time; the same `after_completion` rule applies.
- It fetches destinations from your machine, so a page that is up for you but
  down behind a CDN edge will be reported as healthy. Run it where your buyers
  are if that matters.
- It does not judge whether the page *delivers the right thing*. `--expect-text`
  is the honest hook for that: assert a word that only a real delivery page has.

MIT licensed. Issues and pull requests welcome.

## Done for you

The script is free and stays free. If you want the work done rather than the
tool: I run the audit against your account, repair every Payment Link, re-run
until the report reads `0 critical, 0 high`, and send you the before and after
evidence with the redirect map. €149 fixed, no subscription.

[Start the audit](https://buy.stripe.com/5kQcN8daieMEeXfdKg4ko0X) — questions
to derbaroser@gmail.com.
