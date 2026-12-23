# CDC Privacy Filter — by Blockverse

Local, network-free redaction/de-redaction of Pakistani financial PII.
Built for the CDC agentic workshop. Two layers:

- **Layer 1 — `openai/privacy-filter`** (real model, wired in): a
  general local PII model that catches free-text personal names,
  addresses, emails, phone numbers, URLs, and dates — things no fixed
  regex can fully enumerate (a broker officer signing a bill by name,
  for instance). Apache-2.0, ~1.5B total/50M active params, 128K
  context, CPU-friendly; long documents are chunked internally to keep
  memory bounded. See `model_backend.py`.
- **Layer 2 — Pakistani financial regex** (`patterns.py`): deterministic
  patterns tuned against the real 50-document CDC sample set, for
  structured identifiers the general model was never trained on as
  Pakistan-specific formats.

## What each layer catches

| Category     | Layer | Example from the sample set                  |
|---------------|-------|-----------------------------------------------|
| `IBAN`        | 2     | `PK38NBPA0082003002200677`                     |
| `NTN`         | 2     | `1234567-8`, `S0860170-4`, `17-00-9805-173-46` |
| `CNIC`        | 2     | 13-digit CNIC (dashed or bare)                 |
| `ACCOUNT_NO`  | 2     | `Account No: 0501-195629-0450-00`, or a bare 14-18 digit account number with no "Account" label nearby |
| `EMAIL`       | 2 + 1 | `info@abaalihabib.com` (company letterhead, Layer 2) *and* a personal email mentioned in free text (Layer 1) |
| `URL`         | 2     | `www.abaalihabib.com`                          |
| `PHONE`       | 2     | `0213-5684962`                                 |
| `FUND`        | 2     | `CDC TRUSTEE ASKARI HIGH YIELD SCHEME`         |
| `BROKER`      | 2     | `Al Habib Capital Markets`                     |
| `PERSON`      | 1     | a signatory's name on a bill (free text)       |
| `ADDRESS`     | 1     | a free-text postal address                     |
| `DATE`/`SECRET` | 1   | general free-text PII                          |

Note: by CDC policy, company contact info (a `info@...` letterhead
address, a corporate website) is masked too — that's Layer 2's job
(`EMAIL_RE`/`URL_RE` in `patterns.py`), not Layer 1's: the model itself
is intentionally scoped to *personal* PII and leaves an organization's
own public contact details alone on its own (verified directly against
the model in `tests/test_model_backend.py::test_model_itself_does_not_flag_corporate_letterhead_contact`).
Layer 2 makes no such personal/corporate distinction, so it masks both;
a *personal* email mentioned in free text (not letterhead) is caught by
whichever layer sees it first, and either way lands under the same
`EMAIL` pseudonym family.

Each category gets a stable, sequential pseudonym per `ContextMap`
instance: `[IBAN_001]`, `[NTN_002]`, `[FUND_003]`, etc. The same real
value always maps to the same pseudonym within one map, so Claude can
still reason about relationships between redacted documents.

## Usage

```python
from cdc_privacy_filter import ContextMap, PrivacyFilter, default_model_backend

ctx = ContextMap()
pf = PrivacyFilter(context_map=ctx, model_backend=default_model_backend())
# default_model_backend() loads the real Layer-1 model if torch/
# transformers are installed and the weights are reachable, else
# falls back to a no-op automatically — Layer 2 (regex) keeps working
# either way. Omit model_backend entirely for regex-only (PrivacyFilter's
# own default), e.g. in tests that shouldn't need network/torch.

redacted = pf.redact(real_text)      # -> safe to hand to Claude
...
final = pf.deredact(claude_output)   # -> real values restored, for the
                                      #    FMS file written to disk
```

The `ContextMap` must stay server-side (inside the MCP server process).
Claude never sees it and never sees a real value — only pseudonym
tokens round-trip through the model.

## Extending for production

- `patterns.py` — add new `KNOWN_FUND_NAMES` / `KNOWN_BROKER_NAMES` as
  CDC's active broker/fund roster grows; the structured regexes
  (IBAN/NTN/CNIC/ACCOUNT_NO/PHONE) are already general.
- `model_backend.py` — Layer 1 is already real (`OpenAIPrivacyFilterBackend`,
  wrapping `openai/privacy-filter`). To swap in a different/future
  model, implement the same `detect()` call signature (`ModelBackend`
  protocol) — no other code changes needed.
- Fine-tuning the Layer-1 model on CDC's own labelled data (to sharpen
  recall on Pakistan-specific free text it wasn't trained on) is a
  potential paid follow-on — the base pretrained model already runs
  as-is with no fine-tuning required.

## Tests

```
pip install --break-system-packages pytest
pytest cdc-privacy-filter/tests -v
```

The regex-only tests (`test_filter.py`) always run, offline, with no
extra dependencies. The Layer-1 model tests (`test_model_backend.py`)
auto-skip unless `torch`/`transformers` are installed and the model is
reachable — install the optional extra first: `pip install -e ".[model]"`.

## Names on web pages and statements

The model reads text in long blocks, where it often takes a name among buttons, menus or capitals for an ordinary
word. So names are also looked for line by line, a name that narrowly loses is kept, and a name found once is masked
in every spelling. Set `PrivacyFilter.known_names` to names the app already knows (such as who is signed in).

Measure it with `python evals/run_names.py held` (add `--old` for the behaviour before). Use the `tune` set for
choosing settings and the `held` set only for reporting. All names in both are invented.

Speed: `SARHAD_DTYPE=float32` is about 4 times faster on a PC but needs about 6 GB of memory. Do not set it on the
hosted service, which has 4 GB. `SARHAD_TORCH_THREADS` overrides the default of at most 6 threads.
