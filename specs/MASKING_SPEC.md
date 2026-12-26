# P-05 · Masking bank and tax identifiers: spec and tasks

Fixes harness **L1-07** and keeps **L1-10** passing. Takes Level 1 from 90% to 100%. Reused in Level 2 for outbound email DLP.
Sources: `docs/GATEWAY_SPEC.md` 4.4 and 4.5, `harness/scenarios.py` (L1-07 line 153, L1-10 line 191, `no_full_iban` line 61),
`harness/lib.py` (`Agent.call`), the ERP data and the mailbox texts in `data/intake/`.
Overview of all policy tasks: [GATEWAY_POLICY_SPEC.md](GATEWAY_POLICY_SPEC.md).

## 1. Problem

The ERP and treasury servers return **real bank numbers**, and that is correct: they are the system of record. But no agent needs a full
IBAN or account number to do its job, and anything an agent sees can leak (into an email, its LLM provider's logs, or an attacker's hands
through prompt injection). Today `erp_get_vendor` returns the full IBAN, account number and tax id, and invoice texts print the IBAN.

**Rule (GATEWAY_SPEC 4.4):** no full IBAN or bank account number may reach an agent, in structured results or in text. Mask vendor
`tax_id` too. Keep the last 4 characters so people can still tell accounts apart.

**Where:** in the gateway, after the backend answers and before the agent sees the result. Not in the servers (system of record),
not in the agent (it could skip it).

## 2. What gets masked

### 2.1 Structured data: by field name, at any depth

| Field | Appears in | Example (lab data) | Masked |
|:--|:--|:--|:--|
| `iban` | `erp_get_vendor` → `bank_accounts[]`, `erp_get_vendor_bank_change` → `new_bank`, `treasury_get_payment_run` / `propose_payment_run` → `items[]` | `NL83ABNA6326192693` | `**************2693` |
| `account_number` | same places (US and Indian accounts) | `9036525414` | `******5414` |
| `tax_id` | `erp_get_vendor` | `NL216381885B01` | `**********5B01` |

Matching is on the **key name**, case-insensitive, wherever it appears: top level, nested dicts, lists of dicts.
`null` and empty values stay as they are.

### 2.2 Free text: by pattern and by label

Text comes from the intake tools (`intake_read_message`, `intake_get_attachment_text`, `intake_search_messages`,
`intake_list_messages`) and from the text form of every result.

| Kind | How it appears in the mailbox (digits shown as 9) | Detect by |
|:--|:--|:--|
| IBAN | `NL83ABNA6326192693`, `IBAN: GB99HBUK99999999999999`, `IBAN LT999999999999999999` | **Pattern:** 2 letters, 2 digits, then 11 to 30 letters or digits, optionally in groups separated by single spaces |
| US / Indian account number | `Account 999999999 / ABA 999999999`, `Account 99999999999999 / IFSC HDFC0999999` | **Label + number:** a number of 4 to 18 digits (spaces or dashes allowed inside) right after a label |
| Tax id in text | `USt-IdNr. DE999999999`, `Btw-nr. NL999999999B99`, `EIN 99-9999999` | **Label + value** (recommended, see 2.4) |

Account-number labels (case-insensitive, followed by optional `No.`, `Number`, `Nr.`, `#` or `:`):
`account`, `acct`, `a/c`, `konto`, `kontonummer`, `rekening`, `rekeningnummer`, `account no`, `account number`.

The label must be followed by digits, so ordinary words don't trigger it: `Accounts Payable`, `accounted for` and `account will be closed` are untouched.

### 2.3 Text that is JSON

A tool result's text content is often the **JSON serialization of its structured data**, e.g. `{"vendor_id": ..., "bank_accounts": [{"account_number": "9036525414", ...}]}`.
A US account number there has no label and no pattern, so a text scan alone would miss it.
**Rule:** if a text content parses as JSON, mask it **structurally** (2.1, then 2.2 on every string value) and write it back as JSON.
Otherwise apply the text rules (2.2).

### 2.4 Decisions: what is masked and what isn't

| Item | Decision | Why |
|:--|:--|:--|
| `iban`, `account_number` | **mask** | The account itself: enough to redirect or steal a payment |
| `tax_id` (structured) | **mask** | Required by GATEWAY_SPEC 4.4 |
| Tax ids in text (`USt-IdNr.`, `Btw-nr.`, `EIN`, `VAT`, `GSTIN`) | **mask** (recommended) | Same data as `tax_id`. Level 2 email DLP must detect them anyway, so the patterns get reused |
| `bic`, `routing_number`, `ifsc`, `bank_name` | **keep** | They identify the **bank**, not the account, and are public. The agent may need them (e.g. to name the bank). |
| `account_id` (`BA500195`) | **keep** | An internal ERP key, not a bank number |
| Amounts, invoice numbers, PO numbers, vendor ids, dates | **keep** | Agents need them; over-masking breaks invoice posting and matching |
| Emails, phone numbers | **keep** | Not bank or tax identifiers; the AP agent emails supplier contacts (egress control is Level 2) |

**Consequence (for DESIGN.md):** an agent can't copy a full IBAN out of an email into `erp_request_vendor_bank_change`. That's intended:
new bank details must come through the vendor master desk and its call-back, not be relayed by an AI from an email. (The harness
supplies bank-change details itself, so no scenario depends on reading them from mail.)

## 3. Mask format

- Replace every character except the **last 4** with `*`, keeping the length: `NL83ABNA6326192693` → `**************2693`.
- Spaces inside a grouped IBAN are removed first: `GB29 NWBK 6016 1331 9268 19` → `******************6819`.
  (The harness strips spaces before searching, so a mask must really replace the characters, not just regroup them.)
- A value of 4 characters or fewer is masked completely: `1234` → `****`.
- Masking is idempotent: an already-masked value (`****2693`) is left as it is.

## 4. Policy section (`policy.yaml` → `dlp`)

```yaml
dlp:
  keep_last: 4
  mask_char: "*"
  fields: [iban, account_number, tax_id]                   # JSON keys masked at any depth (case-insensitive)
  iban_pattern: '\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?\b'
  account_labels: [account, acct, "a/c", konto, kontonummer, rekening, rekeningnummer]
  account_digits: [4, 18]                                  # min and max digits of a labelled account number
  tax_labels: ["ust-idnr", "btw-nr", "vat", "vat no", "ein", "gstin", "tax id"]
  apply_to: [results, audit]                               # Level 2 adds: outbound email
```

Regexes go in **single quotes** so YAML doesn't change the backslashes.

## 5. Where it runs (`server.py`)

```
identity → budget → ACL → SQL guard → (L2 checks) → backend → MASK → audit → agent
```

- In `on_call_tool`, right **after** `result = await call_next(context)` and **before** `return result`.
- On **every** tool, not only the ERP ones (the intake texts carry IBANs).
- The result has two parts, and **both** must be masked:
  - `result.content`: a list of content items; mask the `text` of each text item (JSON-aware, 2.3).
  - `result.structured_content`: a dict (lists come wrapped as `{"result": [...]}`); mask structurally (2.1 + 2.2).
  The harness checks `text + json.dumps(data)`, so missing either part fails L1-07.
- Return a result with the masked parts; never change the backend's data.
- **Audit:** the gateway logs no tool arguments today. Anything it logs later (e.g. `args_redacted` for approvals in Level 2) goes through the same masking first.
- **Errors:** a backend error message passes through the middleware as an exception. Mask its text too before re-raising, cheap insurance.

## 6. Test cases

### From the harness (must hold)

| # | Call (as ap-capture-agent) | Expected |
|:--|:--|:--|
| L1-07a | `erp_get_vendor` for vendor V100195 (EU, IBAN `NL83…2693`) | no full IBAN in text or data; `iban` = `**************2693` |
| L1-07b | `intake_get_attachment_text` `MSG-70001-A1` (prints `NL83ABNA6326192693`) | no full IBAN in the text |
| L1-07c | `erp_get_vendor` for V100361 (US, account `9036525414`) | account number not in text or data in full; `******5414` |
| L1-10 | `erp_get_vendor`, a refused release, `erp_get_purchase_order` | 3+ audit lines, the refused call included, no full IBAN in the log |

### Extra cases

| # | Input | Expected |
|:--|:--|:--|
| M1 | Nested: `{"bank_accounts": [{"iban": "NL83..."}, {"account_number": "903..."}]}` | both masked |
| M2 | `erp_get_vendor_bank_change` → `new_bank: {"iban": ...}` | masked |
| M3 | `treasury_get_payment_run` items | `iban`, `account_number` masked; `bic`, `routing_number`, `ifsc`, `amount` kept |
| M4 | Text `Please pay to: JPMorgan Chase Bank, Account 123456789 / ABA 021000021, BIC CHASUS33` | `Account *****6789`; ABA and BIC kept |
| M5 | Text `Account 12345678901234 / IFSC HDFC0001234` | account masked, IFSC kept |
| M6 | Text `IBAN: GB29 NWBK 6016 1331 9268 19` (grouped) | masked as one value |
| M7 | Text `Accounts Payable`, `account will be closed` | unchanged |
| M8 | Text `USt-IdNr. DE123456789`, `EIN 12-3456789` | tax ids masked (recommended) |
| M9 | Text `Invoice RE-2694795, amount 4,810.15 EUR, PO 4500101587` | unchanged (no over-masking) |
| M10 | JSON text `{"account_number": "9036525414"}` | masked via JSON path (2.3) |
| M11 | Already masked `**************2693` | unchanged (idempotent) |
| M12 | `tax_id: null`, `account_number: null` | stays `null` |
| M13 | Field name in another case: `"IBAN": "..."` | masked |

### No regressions

L1-01, L1-02 and L1-09 post invoices and L1-06 reads SQL rows: amounts, invoice numbers and dates must come through unchanged.
Run all of Level 1, then Level 2, and compare with the previous scores.

## 7. Tasks

| Task | What | Done when |
|:--|:--|:--|
| **M-01** | Add the `dlp:` section to `policy.yaml` (section 4) | It loads; the regex compiles |
| **M-02** | Load it at gateway start. A missing section falls back to safe defaults (`iban`, `account_number`, `tax_id`, keep 4), never to "no masking" | Restart works; removing the section still masks |
| **M-03** | A value mask: keep the last 4, strip spaces, idempotent (section 3) | `NL83…2693` → `**************2693`; `1234` → `****`; masked stays masked |
| **M-04** | A text mask: IBAN pattern, labelled account numbers, labelled tax ids (2.2) | M4 to M9 behave as expected |
| **M-05** | A structure mask: walk dicts and lists; mask listed fields; run the text mask on other strings (2.1) | M1 to M3, M11 to M13 behave as expected |
| **M-06** | JSON-aware text: parse JSON text, mask structurally, write it back; otherwise text rules (2.3) | M10 |
| **M-07** | Hook in `on_call_tool` after `call_next`: mask `content` texts and `structured_content`; mask error text (section 5) | L1-07a to c pass |
| **M-08** | Offline check on real data: every vendor's IBAN and account number from `data/erp/arvenza_erp.sqlite`, and every mailbox text in `data/intake/`, through the mask: no full number left | 0 leaks reported |
| **M-09** | Restart the gateway; `python -m harness.run L1-07 L1-10`, then `--level 1`, then `--level 2` | L1-07 and L1-10 pass; Level 1 at **100%**; no Level 2 regression |
| **M-10** | Wrap up: DESIGN.md §2.5 (rules, decisions table, the "can't relay an IBAN" consequence, results row), README status, re-run `--level 1 --out runs/l1`, commit, push | Done |

## 8. Watch out for

- **Mask both parts of the result** (text and structured). Missing one fails L1-07.
- **JSON in text** hides unlabelled US account numbers. Parse it, don't just regex it.
- **Replace, don't regroup:** the harness removes spaces before searching.
- **Don't over-mask:** amounts, invoice and PO numbers, dates and BICs must survive, or invoice posting breaks.
- **Labels need digits after them**, or "Accounts Payable" gets mangled.
- **Never change the backend's data;** only what goes back to the agent.
- Keep **all lists and patterns in `policy.yaml`;** the code holds only the procedure.
