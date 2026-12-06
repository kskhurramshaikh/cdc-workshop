---
name: brokerage-reconciler
description: Match UC3 brokerage-bill figures against the BOAS "Payment to Broker" report, build the brokerage reconciliation file (step 3) and hand zero-difference rows to the FMS uploader (step 4). Follows brokerage-bill-reader.md.
---

# Brokerage Reconciler (UC3)

## When to use this

After `brokerage-bill-reader.md` has given you, for every bill, a
`{bill_id, broker_name, fund, bill_amount}` record and the full list of
`get_payment_to_broker_report()` rows. This skill is UC3's step 2–4:
reconcile bill vs BOAS, build the reconciliation file, and prepare the
zero-difference rows for FMS upload — the same overall shape as
`broker-bill-reconciler.md` (UC1), against BOAS instead of a liability
export.

## Step 2 — reconcile

Match each bill record to its BOAS row by `(broker_name, fund)` token
pair (both come from the same `ContextMap`, so compare tokens directly
— never compare on a guessed real name). Compute:

```
difference = bill_amount − boas_brokerage_amount   (round to 2dp)
match = abs(difference) < 1   # whole-rupee tolerance, same convention as UC1/UC2
```

A `< 1` (not `== 0`) tolerance exists because bill PDFs occasionally
round differently than BOAS by a paisa or two — a difference of
exactly 0.00–0.99 is still "reconciled" for this process's purposes; a
difference of 1.00 or more is a genuine mismatch to flag, not round
away.

**If a bill has no matching BOAS row, or a BOAS row has no matching
bill** (shouldn't normally happen — every BOAS row implies a bill was
received — but the real Oct 2026 data did include one Foundation
Securities reissue-timing discrepancy): report it as a separate
unmatched item, don't silently drop it and don't force a match.

**Never recompute SST/WHT/SST-withheld/Net from a blanket
15%/12%/20% formula** — always take `sst_amount`, `wht_amount`,
`sst_withheld_amount`, `net_brokerage` straight from the matched BOAS
row (`get_payment_to_broker_report()`), passed through unchanged. BOAS
is the authority on these; the manual process reconciles the
**Brokerage Amount** only, not the downstream tax math. Two brokers in
the real corpus (Rafi Securities, Sakarwala Capital Securities) are
withheld at 100% of SST instead of the usual 20% — this is a genuine
broker-specific sales-tax-registration exception BOAS already applies
correctly; don't "fix" it toward 20%.

## Step 3 — build the reconciliation file

Call `write_brokerage_reconciliation_file(entries, filename=None)` with
one entry per bill/BOAS pair:

```json
{
  "payment_period": "01/10/2026 - 31/10/2026",
  "fund_name": "[FUND_002]",
  "broker_name": "[BROKER_002]",
  "brokerage_amount": "654.00",
  "sst_amount": "98.00",
  "wht_amount": "-90",
  "sst_withheld_amount": "-20",
  "net_amount": "642.00",
  "bill_amount": "653.61",
  "boas_amount": "654.00",
  "difference": "0.39",
  "match": true
}
```

- `brokerage_amount`/`sst_amount`/`wht_amount`/`sst_withheld_amount`/
  `net_amount` — straight from the matched BOAS row (`brokerage_amount`,
  `sst_amount`, `wht_amount`, `sst_withheld_amount`, `net_brokerage`
  respectively).
- `bill_amount` — from the bill (`brokerage-bill-reader.md`).
- `boas_amount` — the same figure as `brokerage_amount` above, included
  separately so the written file shows bill vs. BOAS side by side.
- `difference` — `bill_amount − boas_amount`, as a signed string.
- `match` — boolean; the tool renders it as `Y`/`N` in the output file.

The tool de-redacts every field, writes one `.csv` with proper
quoting, and refuses (returning `{"error": ...}` instead of writing)
if any field still contains an unresolved pseudonym token — treat
that error as a bug to report, not something to patch around.
`sign convention`: `wht_amount`/`sst_withheld_amount` are negative in
the output file, mirroring BOAS's own "amount in parentheses = a
deduction" convention — don't flip their sign.

Call it once with every bill's entry — one reconciliation file per
run, not one per bill.

## Step 4 — FMS uploader for zero-difference rows only

Filter to `match == true` rows. For each, build an FMS entry and call
`write_fms_payment_file` (documented in `fms-upload-formatter.md`),
reusing that same tool unchanged — UC3 doesn't need its own FMS writer.
Use `net_amount` (or `total_payment` from the matched BOAS row — they
are the same figure) as the payment amount, and a description such as
`"Brokerage Payment - <broker> - <fund>"`.

**Non-zero-difference rows never go to FMS** — they stay in the
reconciliation file as a flag for manual follow-up (step 5, the actual
FMS upload into the FMS system for execution, remains a manual action
outside this tool's scope, same as UC1).

## Output

Two files per run:
- The reconciliation `.csv` (all rows, matched and unmatched).
- The FMS `.txt` (zero-difference rows only).

Report back: total bills processed, how many reconciled cleanly, how
many differences found (with the broker/fund token and the amount, so
the user can look them up), and the paths of both written files.
