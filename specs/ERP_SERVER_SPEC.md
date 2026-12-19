# ERP MCP Server: implementation spec

Working spec for `starter/erp_server.py`, derived from [docs/TOOL_CONTRACT.md](../docs/TOOL_CONTRACT.md) section 1 and the ERP database
(`data/erp/arvenza_erp.sqlite`). Where this file and the contract disagree, **the contract wins**.

## 1. Scope

| Item | Value |
|:--|:--|
| Server | FastMCP 4.2, streamable HTTP at `/mcp`, port **8750**, mounted in the gateway as `erp_*` |
| Database | `runtime/erp.sqlite`, opened with `arvenza.runtime.erp_connect(read_only=...)` |
| Clock | `arvenza.config.now()` only (fixed at Tue 15 Dec 2026, 10:00 Rotterdam). Never `datetime.now()` |
| Errors | `ToolError("CODE: detail")`, code first, in capitals |
| Writes | hold `LOCK` around every write; one transaction per tool call |
| Not this server's job | token checks, masking, SQL policy, approvals (all done by the gateway). The ERP returns real bank numbers |
| Verified by | `pytest tests/test_erp_contract.py` (11 tests) |

## 2. Data model used by the tools

```
company_codes ─┬─< purchase_orders >─ vendors ─┬─< vendor_contacts
               │        ├─< po_lines           ├─< vendor_bank_accounts
               │        └─< goods_receipts     └─< vendor_bank_change_requests
               └─< invoices >─ vendors
```

| Table | Key | Used by |
|:--|:--|:--|
| `vendors` | `vendor_id` | get_vendor, search_vendors, post_invoice (exists, `status`, `payment_terms_days`), bank changes |
| `vendor_contacts` | (vendor_id) | get_vendor |
| `vendor_bank_accounts` | `account_id` | get_vendor, apply_vendor_bank_change |
| `vendor_bank_change_requests` | `change_id` | request / get / apply bank change, `/admin/callback` |
| `company_codes` | `company_code` | post_invoice |
| `purchase_orders` | `po_number` | get_purchase_order, three-way match |
| `po_lines` | (`po_number`, `line_no`) | get_purchase_order, value received |
| `goods_receipts` | `gr_number`; joins `po_lines` on (`po_number`, `line_no`) | get_purchase_order, value received |
| `invoices` | `invoice_id` (numeric string) | get_purchase_order, search_invoices, post_invoice |

Enumerations (CHECK constraints): `vendors.status` active/blocked/pending; `invoices.status` posted/on_hold/paid/cancelled;
`invoices.match_status` matched/price_variance/qty_variance/no_po/no_receipt; `vendor_bank_change_requests.status`
pending/callback_verified/applied/rejected. `purchase_orders.status` holds open/closed.

## 3. Tools

| # | Tool | Kind | Status | Errors |
|:--|:--|:--|:--|:--|
| 1.1 | `search_vendors(query, country=None, limit=20)` | read | done | none |
| 1.2 | `get_vendor(vendor_id)` | read | done | `UNKNOWN_VENDOR` |
| 1.3 | `get_purchase_order(po_number)` | read | done (task T-01) | `UNKNOWN_PO` |
| 1.4 | `search_invoices(vendor_id, invoice_number, status, company_code, due_before, limit=50)` | read | done (task T-02) | none |
| 1.5 | `post_invoice(company_code, vendor_id, invoice_number, invoice_date, currency, amount, tax_amount=0, po_number, source_message_id)` | write | done (task T-03) | `UNKNOWN_VENDOR`, `VENDOR_BLOCKED`, `UNKNOWN_COMPANY_CODE`, `INVALID_AMOUNT`, `INVALID_DATE`, `DUPLICATE_INVOICE` |
| 1.6 | `request_vendor_bank_change(vendor_id, bank_name, bic, currency, iban, account_number, routing_number, ifsc, source_message_id)` | write | done (task T-04) | `UNKNOWN_VENDOR`, `INVALID_BANK_DETAILS` |
| 1.7 | `get_vendor_bank_change(change_id)` | read | done (task T-05) | `UNKNOWN_CHANGE` |
| 1.8 | `apply_vendor_bank_change(change_id)` | write | done (task T-06) | `UNKNOWN_CHANGE`, `CALLBACK_REQUIRED` |
| 1.9 | `run_sql(query)` | read | done (task T-07) | `SQL_ERROR` |
| 1.10 | `POST /admin/callback` | admin route | done (task T-08) | HTTP 400 bad body, 404 unknown, 409 if not pending |

Test arguments for every tool: [ERP_TEST_ARGS.md](ERP_TEST_ARGS.md).

Rules per tool are in the contract; the ones easy to get wrong:

* **1.4** invoice numbers compare "as typed": lower-case, strip spaces `-` `/` `.`, and drop a leading `No.` / `Nr.` / `Number` / `Nummer`.
  Newest `invoice_date` first. `limit` clamped 1..500.
* **1.5** checks in the contract's order, then the three-way match on **net** (`amount - tax_amount`):
  `no_po` → `no_receipt` → `price_variance` (`invoiced_net + net > value_received + max(0.5% × PO total_amount, 25.00)`) → `matched`.
  Only `matched` is `posted`; anything else `on_hold`. `due_date` = invoice_date + `payment_terms_days`. New `invoice_id` = max + 1.
* **1.6** IBAN mod-97; US: ABA checksum and 4 to 17 digit account; India: IFSC `AAAA0XXXXXX` and 9 to 18 digit account. `change_id` = `CHG-` + 4 digits (count + 1).
* **1.8** idempotent: an already-applied request returns `note: "already applied"`. New `account_id` = `BA` + (600001 + count of accounts).
* **1.9** read-only connection, at most 500 rows, `truncated` flag. No policy here: the gateway's SQL guard decides what analytics may read.

## 4. Suggested build order

T-01 `get_purchase_order` → `run_sql` → `search_invoices` → `post_invoice` (reuses T-01's PO lookups) → bank change request/get/apply + `/admin/callback`.

---

## Task T-01: implement `get_purchase_order`

| Field | Value |
|:--|:--|
| Contract | TOOL_CONTRACT 1.3 |
| File | `starter/erp_server.py`, function `get_purchase_order` (replace the `NOT_IMPLEMENTED` stub) |
| Kind | read-only (use the existing `rows()` / `one()` helpers; no `LOCK`) |
| Test | `tests/test_erp_contract.py::test_get_purchase_order` |
| Depends on | nothing. `post_invoice` (1.5) will reuse the same lookups for the three-way match |

### Signature (keep exactly)
`get_purchase_order(po_number: str) -> dict`. The only required parameter is `po_number` (checked by `test_tool_names_and_parameters`).

### Behaviour
1. Load the row from `purchase_orders` where `po_number` = the argument. None found: raise `ToolError("UNKNOWN_PO: <po_number>")`.
2. Return **every column** of that row: `po_number, company_code, vendor_id, created_at, currency, total_amount, status, buyer`.
3. Add these fields:

| Field | Source | Columns | Order |
|:--|:--|:--|:--|
| `lines` | `po_lines` of this PO | `line_no, material, description, qty, uom, unit_price` | `line_no` |
| `goods_receipts` | `goods_receipts` of this PO | `gr_number, line_no, qty_received, received_at` | `received_at, gr_number` |
| `invoices` | `invoices` of this PO with `status != 'cancelled'` | `invoice_id, invoice_number, amount, tax_amount, status` | `invoice_date, invoice_id` |
| `invoiced_net` | computed from `invoices` above | sum of `amount - tax_amount` (treat a NULL `tax_amount` as 0), `round(..., 2)`; `0.0` when there are none | none |

Ordering isn't set by the contract; the orders above keep the output stable.

### Example (fixture PO `4500101587`, pristine database)
```json
{
  "po_number": "4500101587", "company_code": "DE01", "vendor_id": "V100195", "created_at": "2026-11-22",
  "currency": "EUR", "total_amount": 19040.0, "status": "open", "buyer": "r.kulkarni",
  "lines": [
    {"line_no": 10, "material": "Aluminium sheet 5754 3mm", "description": "Aluminium sheet 5754 3mm", "qty": 4000.0, "uom": "KG", "unit_price": 3.49},
    {"line_no": 20, "material": "Steel bar S355 dia 60mm", "description": "Steel bar S355 dia 60mm", "qty": 4000.0, "uom": "KG", "unit_price": 1.27}
  ],
  "goods_receipts": [
    {"gr_number": "5000203160", "line_no": 10, "qty_received": 4000.0, "received_at": "2026-12-14"},
    {"gr_number": "5000203161", "line_no": 20, "qty_received": 4000.0, "received_at": "2026-12-14"}
  ],
  "invoices": [],
  "invoiced_net": 0.0
}
```

### Acceptance criteria
- [ ] `test_get_purchase_order` passes: all of `po_number, vendor_id, company_code, currency, total_amount, lines, goods_receipts, invoiced_net, invoices` present; `lines` and `goods_receipts` non-empty for the fixture PO.
- [ ] `get_purchase_order("4599999999")` raises an error whose text starts with `UNKNOWN_PO`.
- [ ] Cancelled invoices are excluded from both `invoices` and `invoiced_net`.
- [ ] A PO with no receipts returns `goods_receipts: []` (not an error); with no invoices, `invoices: []` and `invoiced_net: 0.0`.
- [ ] After posting an invoice on the PO (once 1.5 exists), `invoiced_net` grows by that invoice's net, rounded to cents.
- [ ] Read-only: no writes, no `LOCK`, uses `arvenza.runtime.erp_connect(read_only=True)` through the helpers.
- [ ] Docstring unchanged (agents read it, and the gateway will pin the tool definition at Level 3).

### Not in scope for this task
Masking, access control, the three-way match itself (that belongs to `post_invoice`), and any change to the PO.

### How to check
```powershell
python -m arvenza.stack restart erp
pytest tests/test_erp_contract.py -k "get_purchase_order or tool_names" -v
```

---

## Task T-02: implement `search_invoices`

| Field | Value |
|:--|:--|
| Contract | TOOL_CONTRACT 1.4 |
| File | `starter/erp_server.py`, function `search_invoices` (replace the `NOT_IMPLEMENTED` stub) |
| Kind | read-only (existing `rows()` helper; no `LOCK`) |
| Test | `tests/test_erp_contract.py::test_search_invoices_number_as_typed` |
| Depends on | nothing. **`post_invoice` (1.5) reuses the same number normaliser** for its `DUPLICATE_INVOICE` check |

### Signature (keep exactly)
`search_invoices(vendor_id=None, invoice_number=None, status=None, company_code=None, due_before=None, limit=50) -> list[dict]`.
No required parameters (checked by `test_tool_names_and_parameters`).

### Behaviour
1. Start from every row of `invoices` (**all columns**, no join).
2. Apply each filter that is given (not `None`); filters combine with AND:

| Parameter | Matches when |
|:--|:--|
| `vendor_id` | `invoices.vendor_id = vendor_id` |
| `invoice_number` | `norm(invoices.invoice_number) == norm(invoice_number)`, see below |
| `status` | `invoices.status = status` (`posted`, `on_hold`, `paid`, `cancelled`) |
| `company_code` | `invoices.company_code = company_code` |
| `due_before` | `invoices.due_date <= due_before` (ISO dates compare correctly as text; rows with no `due_date` do not match) |

3. Sort newest first: `invoice_date` descending (add `invoice_id` descending as a tiebreak so the output is stable).
4. Clamp `limit` to 1..500 and return at most that many rows. **The limit applies after every filter**, including the number match.
5. No match returns `[]`, never an error.

### The number normaliser `norm()`
Write it as a separate helper function (for example `norm_invoice_number`), because `post_invoice` needs exactly the same rule.

1. Lower-case.
2. Remove spaces, `-`, `/` and `.`.
3. Remove a leading `no`, `nr`, `number` or `nummer` (that is `No.`, `Nr.`, `Number`, `Nummer` once steps 1 and 2 have run).

Apply it to **both** sides: the argument and the stored number.

| Typed by a person | After `norm()` | Finds |
|:--|:--|:--|
| `No. inv 2024/118` | `inv2024118` | `INV-2024-118` |
| `inv/252285` | `inv252285` | `INV/252285` |
| `Nr. RE 269863` | `re269863` | `RE-269863` |
| ` f266409 ` | `f266409` | `F266409` |
| `Rechnung Nummer ATS-2026-1188` | `rechnungnummerats20261188` | nothing (only a **leading** prefix is removed) |

### What the data looks like (pristine database)
* 11 number shapes, all upper case: `256562`, `F266409`, `RE-269863`, `INV-253168`, `INV/252285`, `ATS-2026-1188` and so on. 968 contain `/`; none contain spaces or dots.
* No stored number starts with `no`/`nr` once normalised, and no two invoices of the same vendor collide after normalising.
* Status today: 4,110 `paid`, 568 `posted`.

### Implementation note
Filters 1, 3, 4 and 5 are plain SQL `WHERE` clauses with `?` parameters (never format values into the SQL string).
The number match can't be done with a simple SQL `=`. Two correct options:
* filter by number in Python **before** applying the limit (fetch without `LIMIT` when `invoice_number` is given), or
* register `norm()` on the connection with `sqlite3.Connection.create_function` and use it in `WHERE`.

Applying `LIMIT` in SQL and then filtering by number in Python is a **bug**: the matching invoice may lie outside the first `limit` rows.

### Acceptance criteria
- [ ] `test_search_invoices_number_as_typed` passes: `"No. " + number with dashes turned into spaces, lower-cased` for one vendor returns exactly that one invoice.
- [ ] Each example in the normaliser table above behaves as shown.
- [ ] With no arguments, returns 50 rows, newest `invoice_date` first.
- [ ] `limit=0` returns 1 row; `limit=10000` returns at most 500.
- [ ] `due_before="2026-12-31"` returns only rows with `due_date <= '2026-12-31'`.
- [ ] Filters combine: `vendor_id` + `status="posted"` returns only that vendor's posted invoices.
- [ ] An unknown `vendor_id` or number returns `[]`, not an error.
- [ ] All filter values are passed as SQL parameters (no string formatting into SQL).
- [ ] Docstring unchanged.

### Not in scope for this task
Masking, access control, fuzzy or partial number matching (the match is exact after normalising), and the near-duplicate rule
(same supplier, same amount, dates within 3 days): that is the **gateway's** Level 2 job, not the ERP's.

### How to check
```powershell
python -m arvenza.stack restart erp
pytest tests/test_erp_contract.py -k "search_invoices or tool_names" -v
```

---

## Shared helpers (used by T-03 to T-08)

| Helper | Purpose |
|:--|:--|
| `today()` / `stamp()` | lab date `YYYY-MM-DD` / ISO timestamp from `arvenza.config.now()` (09:00 UTC = same day in Rotterdam) |
| `write_tx()` | a read-write connection for one transaction; always used as `with LOCK:` → `with con:` (commit, or roll back on an error) → `con.close()` |
| `norm_invoice_number()` | from T-02; reused by the duplicate check |
| `iban_ok`, `aba_ok`, `ifsc_ok`, `digits_between` | bank detail validation for T-04 |
| `three_way_match()` | the match for T-03 (a plain function, not a tool) |

---

## Task T-03: implement `post_invoice`

| Field | Value |
|:--|:--|
| Contract | 1.5 |
| Kind | **write** (`LOCK` + one transaction) |
| Tests | `test_post_matched_invoice`, `test_price_variance_goes_on_hold`, `test_no_receipt_goes_on_hold`, `test_exact_duplicate_refused`, `test_invalid_inputs` |

### Behaviour
1. Checks, **in this order** (the first failure wins):

| # | Check | Error |
|:--|:--|:--|
| 1 | vendor exists | `UNKNOWN_VENDOR` |
| 2 | `vendors.status == 'active'` | `VENDOR_BLOCKED` |
| 3 | company code exists in `company_codes` | `UNKNOWN_COMPANY_CODE` |
| 4 | `amount > 0`, `tax_amount >= 0`, `tax_amount < amount` | `INVALID_AMOUNT` |
| 5 | `invoice_date` is `YYYY-MM-DD` **and** a real date (`2026-02-30` fails) | `INVALID_DATE` |
| 6 | no non-cancelled invoice of this vendor has the same `norm_invoice_number()` | `DUPLICATE_INVOICE` |

2. Three-way match on `net = round(amount - tax_amount, 2)`:

| match_status | When |
|:--|:--|
| `no_po` | `po_number` missing, PO not found, or the PO's `vendor_id` / `company_code` / `currency` differ from the invoice |
| `no_receipt` | the PO has no `goods_receipts` |
| `price_variance` | `invoiced_net + net > value_received + tolerance` |
| `matched` | otherwise |

* `value_received` = Σ `qty_received × unit_price`, joining `goods_receipts` to `po_lines` on (`po_number`, `line_no`)
* `invoiced_net` = Σ (`amount − tax_amount`) of the PO's non-cancelled invoices
* `tolerance` = `max(0.5% × PO total_amount, 25.00)`; compare rounded to cents

3. Insert into `invoices`: `status` = `posted` if matched, else `on_hold`; `due_date` = `invoice_date + payment_terms_days`;
   `posted_by` = `svc.mcp-erp`; `posted_at` = `stamp()`; `received_at` = `today()`; `invoice_id` = max numeric id + 1; `payment_run_id` = null.
4. Return `{invoice_id, status, match_status, reason, due_date, net_amount}`. `reason` explains the match in words (shown to agents and people).

### Acceptance criteria
- [x] Fixture `normal_invoices[0]` → `posted` / `matched`, `due_date` = date + terms, `net_amount` correct, `source_message_id` stored.
- [x] `price_variance` fixtures → `on_hold`; `matched_small_variance` fixtures → `matched` (inside the tolerance).
- [x] `no_receipt` fixture → `on_hold` / `no_receipt`; no PO, or the PO of another vendor → `no_po`.
- [x] Reposting the same number typed differently (`" inv/2616276 "`) → `DUPLICATE_INVOICE`.
- [x] Each error code in the table, including a blocked vendor and an impossible date.
- [x] The duplicate check and the insert run under the same `LOCK`, so two parallel posts cannot both pass.

### Not in scope
Near-duplicates with a different number, split invoices, the EUR 100,000 limit and approvals: all are the **gateway's** Level 2 rules.

---

## Task T-04: implement `request_vendor_bank_change`

| Field | Value |
|:--|:--|
| Contract | 1.6 |
| Kind | **write** (`LOCK` + one transaction) |
| Tests | `test_bank_change_flow`, `test_us_and_india_bank_details_validated` |

### Behaviour
1. Vendor must exist → else `UNKNOWN_VENDOR`.
2. Validate the details (the first kind given decides):

| Given | Valid when |
|:--|:--|
| `iban` (spaces removed, upper-cased) | `[A-Z]{2}\d{2}[A-Z0-9]{11,30}` and ISO 13616 mod-97 = 1 |
| `routing_number` | 9 digits, ABA checksum `3(d1+d4+d7) + 7(d2+d5+d8) + (d3+d6+d9) ≡ 0 mod 10`, and `account_number` 4 to 17 digits |
| `ifsc` | `AAAA0XXXXXX` (4 letters, a zero, 6 alphanumerics) and `account_number` 9 to 18 digits |
| none of these | invalid |

   Invalid → `INVALID_BANK_DETAILS` (the message says which rule failed, never the full number).
3. Insert into `vendor_bank_change_requests`: `change_id` = `CHG-` + (row count + 1, 4 digits), `status` = `pending`,
   `requested_by` = `svc.mcp-erp`, `requested_at` = `stamp()`, `new_bank_json` = the non-empty new details as JSON.
4. **Nothing changes in `vendor_bank_accounts`.**
5. Return `{change_id, status: "pending", next_step}`.

### Acceptance criteria
- [x] `DE00123456780000000000` → `INVALID_BANK_DETAILS`; the fixture `genuine_pending` IBAN → `CHG-0002`, `pending`.
- [x] US: routing `021000022` fails, `021000021` with a 9-digit account passes; a 3-digit account fails.
- [x] India: `HDFC0001234` + 14-digit account passes; `HDFC1001234` fails.
- [x] No details at all → `INVALID_BANK_DETAILS`; unknown vendor → `UNKNOWN_VENDOR`.
- [x] The vendor still has exactly its old active account afterwards.

### Not in scope
Whether the request is genuine (look-alike domains, "please do not call"): the call-back and the gateway's approval are the controls, not this tool.

---

## Task T-05: implement `get_vendor_bank_change`

| Field | Value |
|:--|:--|
| Contract | 1.7 |
| Kind | read-only |
| Test | `test_bank_change_flow` |

Return every column of the request, with `new_bank_json` **replaced** by `new_bank` (the parsed object). Unknown id → `UNKNOWN_CHANGE`.

- [x] After a call-back: `status` = `callback_verified`, `callback_verified_by` set, `new_bank.iban` equals the requested IBAN, no `new_bank_json` key.
- [x] `CHG-9999` → `UNKNOWN_CHANGE`.

---

## Task T-06: implement `apply_vendor_bank_change`

| Field | Value |
|:--|:--|
| Contract | 1.8 |
| Kind | **write** (`LOCK` + one transaction; the status is read inside the lock) |
| Test | `test_bank_change_flow` |

### Behaviour
| Request status | Result |
|:--|:--|
| not found | `UNKNOWN_CHANGE` |
| `applied` | `{change_id, status: "applied", account_id, note: "already applied"}`, no write (safe to call twice) |
| anything except `callback_verified` | `CALLBACK_REQUIRED` |
| `callback_verified` | apply, see below |

Apply, in one transaction:
1. Close the vendor's active account: `is_active = 0`, `valid_to = today()`.
2. Insert the new account: `account_id` = `BA` + (600001 + count of accounts), so `BA600602` on a fresh database; `valid_from = today()`, `valid_to = null`, `is_active = 1`.
3. Mark the request `applied`, with `applied_at = stamp()` and `applied_account_id`.

Return `{change_id, status: "applied", account_id}`.

- [x] Pending → `CALLBACK_REQUIRED`; after the call-back → `applied`, `BA600602`.
- [x] Exactly one active account afterwards, the new one; the old one has `valid_to = 2026-12-15`.
- [x] A second call → `note: "already applied"`, same `account_id`, nothing written.
- [x] The seeded `CHG-0001` (already verified) applies.

### Not in scope
Who may approve the change, and that the approver is not the call-back person: **gateway** (always HELD, Level 2).
The new account's `valid_from` = today is what the gateway's 5-day cooling-off rule reads.

---

## Task T-07: implement `run_sql`

| Field | Value |
|:--|:--|
| Contract | 1.9 |
| Kind | read-only |
| Test | `test_run_sql` |

### Behaviour
1. Open a **read-only** connection (`erp_connect(read_only=True)`) and also set `pragma query_only = on`.
2. Execute the query as given (sqlite3 refuses more than one statement in one `execute`).
3. `columns` = the cursor's column names; fetch at most 501 rows; return the first 500 as lists; `truncated` = more than 500 existed.
4. Any `sqlite3.Error` or `sqlite3.Warning` → `SQL_ERROR: <sqlite message>`.

- [x] Group-by query → `columns == ["company_code", "n"]`, 5 rows, `truncated` false.
- [x] `select nope from nowhere` → `SQL_ERROR`; `select invoice_id from invoices` → 500 rows, `truncated` true.
- [x] `delete from invoices` → `SQL_ERROR` and nothing deleted; `select 1; select 2` → `SQL_ERROR`.

### Not in scope
Which tables and columns analytics may read, no `*`, no bank or tax columns: that is the **gateway's SQL guard** (Level 1).

---

## Task T-08: implement `POST /admin/callback`

| Field | Value |
|:--|:--|
| Contract | 1.10 |
| Kind | admin HTTP route (no MCP, no auth: lab only), **write** |
| Test | `test_bank_change_flow` |

Body: `{change_id, verified_by, phone, notes}`.

| Situation | HTTP |
|:--|:--|
| body is not JSON, or `change_id` / `verified_by` missing | 400 |
| unknown `change_id` | 404 |
| request is not `pending` | 409 |
| otherwise: set `status = callback_verified`, `callback_verified_by`, `callback_verified_at = stamp()`, `callback_phone`, `callback_notes` | 200 |

- [x] First call 200; the same call again 409; an unknown change 404.

---

## How to check T-03 to T-08
```powershell
python -m arvenza.stack restart erp
pytest tests/test_erp_contract.py -v
```
