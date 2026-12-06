---
name: brokerage-bill-reader
description: Extract the Brokerage Amount from a redacted UC3 brokerage bill PDF, across its ~4 real layout variants, and read the BOAS "Payment to Broker Instruction" report (the authoritative withholding/accrual source). First step in UC3 — feeds brokerage-reconciler.md.
---

# Brokerage Bill Reader (UC3)

## When to use this

The user wants October-2026-style brokerage bills read for UC3 — the
third use case, after UC1 (broker bill payments against a liability
export) and UC2 (bank reconciliation). This is the same general job as
`broker-bill-reader.md`, against a real, larger, messier corpus: 53
broker/fund bills across 4 funds, ~22 distinct real brokers, with no
single universal layout.

## What you're reading

Call `list_brokerage_bills()`:

```json
{"bill_id": "UC3-LIDYF-001", "broker_name": "[BROKER_002]", "fund": "[FUND_002]", "period": "2026-10"}
```

Same pseudonym-token convention as UC1/UC2 — `broker_name`/`fund` are
opaque tokens, carry them through unchanged. Call `read_brokerage_bill(bill_id)`
for the full redacted text of one bill.

**If `read_brokerage_bill` returns a string starting with `ERROR:`** —
either an unknown `bill_id`, or (for a handful of bills in this corpus,
e.g. the Chase Securities bills in every fund) a scanned/image-only PDF
with no text layer the server couldn't extract text from at all. Don't
try to extract anything from an error string — flag that bill_id for
manual handling/OCR and move on; don't guess a Brokerage Amount for it.

## Four layout variants seen in the real corpus — recognise each

**Variant 1 — bare numeric total row** (e.g. Al Habib Capital Markets):

```
   Trade      Settlement     Brokerage            15% SST        WHT on       Net Amount
   Date          Date                                               Sale

15-10-2026 16-10-2026               653.61             98.04                         751.65

                                    653.61             98.04                         751.65
```

The **last all-numeric line** (no trade date) is the grand total. First
number = Brokerage Amount.

**Variant 2 — "Total :" row** (e.g. Arif Habib Limited):

```
            TradeDate            SettlementDate              Brokerage                15.00 % SST               % SSt With Held                     Net Amount
            07/10/2026              08/10/2026               15,000.00                  2,250.00
            ...
                                                 Total :     96,142.38                  14,421.35                                                    110,563.73
```

First number after `Total :` = Brokerage Amount.

**Variant 3 — "Total:" row with a CVT column** (e.g. BMA Capital
Management):

```
S No.         Trade            Settlement             Commission                    SST              CVT                Total
   1       01/10/2026           02/10/2026                 1,745.33              261.80              0.00            2,007.13
                                      Total:               1,745.33              261.80              0.00            2,007.13
```

Here the column is labelled "Commission", not "Brokerage" — same thing.
First number after `Total:` = Brokerage Amount.

**Variant 4 — "Client Total :" row** (e.g. JS Global Capital — note the
column order is different: CVT/WHT/SST come *before* Buy/Sell/Brokerage,
not after):

```
Item     Trade Date   Buy Qty.   Sell Qty.   CVT Amt.   WHT Amt.    SST Amt.    BUY Amount          Sell Amount         Brok. Amt.            Total Amount
...
Client Total :                      0     45,900         0.00       0.00    3,497.69           0.00        15,544,959.16         23,317.94               26,815.63
```

The column explicitly labelled **"Brok. Amt."** in the header is the
Brokerage Amount (here the 2nd-to-last number on the Client Total row,
*not* the first) — always match by the column header's own label, never
by position alone, since Variant 4's column order differs from the
other three.

## What to extract per bill

| Field | Source |
|---|---|
| `bill_id` | from `list_brokerage_bills()` |
| `broker_name` | pseudonym token, carry through |
| `fund` | pseudonym token, carry through |
| `bill_amount` | the Brokerage/Commission/Brok. Amt. total, per the variant above — strip commas, keep as a plain decimal string |

Don't try to extract SST/WHT/Net from the bill itself for the
reconciliation file — those come from BOAS (see below), since the
withholding rate varies by broker and the bill is only the bill-side
Brokerage Amount check.

## The BOAS side — `get_payment_to_broker_report()`

This is the other half of the reconciliation: CDC's BOAS "Payment to
Broker Instruction" report, already created in BOAS (step 1 of the
manual process — external/manual, not something this skill does).
Each row:

```json
{
  "fund": "[FUND_002]",
  "fund_acct": "[ACCOUNT_NO_100]",
  "actual_payment_date": "10/11/2026",
  "payment_period": "01/10/2026 - 31/10/2026",
  "broker_name": "[BROKER_002]",
  "brokerage_amount": "654.00",
  "sst_amount": "98.00",
  "wht_amount": "-90",
  "sst_withheld_amount": "-20",
  "net_brokerage": "642.00",
  "total_payment": "642.00"
}
```

`wht_amount`/`sst_withheld_amount` are already signed negative (BOAS's
own convention — they're deductions from Brokerage + SST). **Use these
numbers as-is in the reconciliation file — never recompute them from a
blanket 12%/20% formula.** The real Oct 2026 report has two brokers
(Rafi Securities, Sakarwala Capital Securities) withheld at 100% of SST
instead of the usual 20% — that's a genuine broker-specific
tax-registration difference BOAS already accounts for, not a bug to
"correct." `brokerage_amount` here is the BOAS-side figure to reconcile
each bill's `bill_amount` against — see `brokerage-reconciler.md`.

`broker_name`/`fund` are the **same pseudonym tokens** as
`list_brokerage_bills()` — one shared `ContextMap` for the session, so
match rows by token equality, never by guessing the real name.

## Output

One record per bill, ready for `brokerage-reconciler.md`:

```json
{
  "bill_id": "UC3-LIDYF-001",
  "broker_name": "[BROKER_002]",
  "fund": "[FUND_002]",
  "bill_amount": "653.61"
}
```

## Edge cases to watch for (seen in the real corpus)

- A few bills (Foundation Securities, Spectrum Securities, in addition
  to every Chase Securities bill) are scanned/image-only — expect
  `read_brokerage_bill` to return an `ERROR:` string for these; don't
  fabricate a number.
- The same broker can appear in several funds with genuinely different
  totals each time — always key off `(bill_id)` → `(broker_name, fund)`
  from `list_brokerage_bills()`, never assume one broker's amount
  carries across funds.
- Variant 4's column order is reversed relative to the other three —
  double-check you're reading "Brok. Amt.", not "Sell Amount" or "Total
  Amount", on every Client Total row.
