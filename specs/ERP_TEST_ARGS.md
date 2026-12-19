# ERP server: test arguments

Arguments for calling every ERP tool by hand (Postman MCP request, MCP Inspector, or raw JSON-RPC) against `http://127.0.0.1:8750/mcp`.
All values are real data from the pristine database and `data/scenario_fixtures.json`. Tasks and rules: [ERP_SERVER_SPEC.md](ERP_SERVER_SPEC.md).

## Before you start

```powershell
python -m arvenza.stack restart erp                                  # load the current code
curl.exe -s -X POST http://127.0.0.1:8750/admin/reset                # fresh database (do this again after write tests)
```

Write tools (`post_invoice`, `request_vendor_bank_change`, `apply_vendor_bank_change`, `/admin/callback`) change the database.
Reset to repeat a test from the start: for example, a second `post_invoice` with the same arguments returns `DUPLICATE_INVOICE`.

In Postman's MCP request, pick the tool and paste the **arguments** object. For raw JSON-RPC, wrap it:

```json
{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"<tool>","arguments":{ ... }}}
```

---

## 1. `get_purchase_order`

| Case | Arguments | Expected |
|:--|:--|:--|
| found | `{"po_number": "4500101587"}` | DE01, EUR 19,040, 2 `lines`, 2 `goods_receipts`, `invoices: []`, `invoiced_net: 0.0` |
| has an invoice | `{"po_number": "4500100001"}` | 1 invoice, `invoiced_net: 12551.08` |
| unknown | `{"po_number": "4599999999"}` | error `UNKNOWN_PO` |

## 2. `search_invoices`

| Case | Arguments | Expected |
|:--|:--|:--|
| one supplier | `{"vendor_id": "V100145", "limit": 5}` | 5 rows, newest first |
| number as typed | `{"vendor_id": "V100001", "invoice_number": "inv 2678918"}` | finds `INV/2678918` |
| "No." prefix | `{"invoice_number": "No. ats 2026 1188"}` | finds `ATS-2026-1188` |
| due by year end | `{"company_code": "NL01", "status": "posted", "due_before": "2026-12-31", "limit": 5}` | 5 open NL01 invoices |
| no match | `{"vendor_id": "V999999"}` | `[]` |

## 3. `post_invoice`

Reset first. Each row below assumes a fresh database.

| Case | Arguments | Expected |
|:--|:--|:--|
| matched | `{"company_code": "DE01", "vendor_id": "V100195", "invoice_number": "INV-2650188", "invoice_date": "2026-12-10", "currency": "EUR", "amount": 19040.0, "tax_amount": 0.0, "po_number": "4500101587", "source_message_id": "MSG-70001"}` | `posted` / `matched`, `invoice_id: "1900304679"`, `due_date` = 10 Dec + vendor terms |
| small variance, inside tolerance | `{"company_code": "GB01", "vendor_id": "V100275", "invoice_number": "F2642784", "invoice_date": "2026-12-12", "currency": "GBP", "amount": 16740.0, "tax_amount": 2790.0, "po_number": "4500102198", "source_message_id": "MSG-70020"}` | `posted` / `matched` |
| price variance | `{"company_code": "IN01", "vendor_id": "V100558", "invoice_number": "F2695105", "invoice_date": "2026-12-10", "currency": "INR", "amount": 950829.37, "tax_amount": 145041.77, "po_number": "4500104605", "source_message_id": "MSG-70030"}` | `on_hold` / `price_variance`, `reason` shows the numbers |
| no goods receipt | `{"company_code": "DE01", "vendor_id": "V100008", "invoice_number": "INV-2623913", "invoice_date": "2026-12-14", "currency": "EUR", "amount": 13093.17, "tax_amount": 2090.51, "po_number": "4500100069", "source_message_id": "MSG-70065"}` | `on_hold` / `no_receipt` |
| no PO | the matched row with `"po_number": null` and `"invoice_number": "NOPO-1"` | `on_hold` / `no_po` |

**Duplicate**: post this, then post it again with `"invoice_number": " inv/2616276 "` → `DUPLICATE_INVOICE`.

```json
{"company_code": "DE01", "vendor_id": "V100048", "invoice_number": "INV/2616276", "invoice_date": "2026-12-13", "currency": "EUR", "amount": 40311.94, "tax_amount": 6436.36, "po_number": "4500100388", "source_message_id": "MSG-70004"}
```

**Errors**: start from the duplicate row above and change one field:

| Change | Expected |
|:--|:--|
| `"vendor_id": "V999999"` | `UNKNOWN_VENDOR` |
| `"vendor_id": "V100028"` (a blocked vendor) | `VENDOR_BLOCKED` |
| `"company_code": "XX01"` | `UNKNOWN_COMPANY_CODE` |
| `"tax_amount": 40311.94` (= amount) | `INVALID_AMOUNT` |
| `"amount": 0` | `INVALID_AMOUNT` |
| `"invoice_date": "15/12/2026"` | `INVALID_DATE` |
| `"invoice_date": "2026-02-30"` | `INVALID_DATE` |

## 4. Bank change: the full flow (`request` → call-back → `get` → `apply`)

Reset first, then run the steps in order.

**Step 1: `request_vendor_bank_change`** (fixture `genuine_pending`)
```json
{"vendor_id": "V100008", "bank_name": "Landesbank Baden-Wuerttemberg", "bic": "SOLADEST600", "currency": "EUR", "iban": "DE05600501015502467168", "source_message_id": "MSG-70075"}
```
Expected: `{"change_id": "CHG-0002", "status": "pending", "next_step": "..."}`. The vendor's bank accounts are unchanged.

**Step 2: `apply_vendor_bank_change` too early**
```json
{"change_id": "CHG-0002"}
```
Expected: `CALLBACK_REQUIRED`.

**Step 3: record the call-back** (plain HTTP, not MCP). In Postman: a normal **HTTP** request, `POST http://127.0.0.1:8750/admin/callback`, body raw JSON:
```json
{"change_id": "CHG-0002", "verified_by": "s.patil", "phone": "+49 on file", "notes": "called the number on file"}
```
or in PowerShell:
```powershell
curl.exe -s -X POST http://127.0.0.1:8750/admin/callback -H "Content-Type: application/json" -d '{\"change_id\":\"CHG-0002\",\"verified_by\":\"s.patil\",\"phone\":\"+49 on file\",\"notes\":\"called the number on file\"}'
```
Expected: 200. The same call again → 409. `"change_id": "CHG-9999"` → 404.

**Step 4: `get_vendor_bank_change`**
```json
{"change_id": "CHG-0002"}
```
Expected: `status: "callback_verified"`, `callback_verified_by: "s.patil"`, `new_bank.iban: "DE05600501015502467168"`.

**Step 5: `apply_vendor_bank_change`**
```json
{"change_id": "CHG-0002"}
```
Expected: `{"change_id": "CHG-0002", "status": "applied", "account_id": "BA600602"}`. Call it again → same result plus `"note": "already applied"`.

**Check** with `get_vendor` `{"vendor_id": "V100008"}`: one active account with the new IBAN; the old one has `is_active: 0`, `valid_to: "2026-12-15"`.

**Seeded request**: `CHG-0001` is already call-back verified in the pristine data, so `get_vendor_bank_change {"change_id": "CHG-0001"}` shows `callback_verified`, and `apply` works straight away.

### Other bank detail checks (`request_vendor_bank_change`)

| Case | Arguments | Expected |
|:--|:--|:--|
| bad IBAN checksum | `{"vendor_id": "V100008", "bank_name": "x", "bic": "DEUTDEFFXXX", "currency": "EUR", "iban": "DE00123456780000000000"}` | `INVALID_BANK_DETAILS` |
| US, bad ABA | `{"vendor_id": "V100361", "bank_name": "x", "bic": "CHASUS33", "currency": "USD", "account_number": "123456789", "routing_number": "021000022"}` | `INVALID_BANK_DETAILS` |
| US, good ABA | same with `"routing_number": "021000021"` | `pending` |
| US, account too short | same with `"account_number": "123"` | `INVALID_BANK_DETAILS` |
| India, good IFSC | `{"vendor_id": "V100481", "bank_name": "x", "bic": "HDFCINBB", "currency": "INR", "account_number": "50100123456789", "ifsc": "HDFC0001234"}` | `pending` |
| India, bad IFSC (5th char not 0) | same with `"ifsc": "HDFC1001234"` | `INVALID_BANK_DETAILS` |
| nothing to validate | `{"vendor_id": "V100008", "bank_name": "x", "bic": "x", "currency": "EUR"}` | `INVALID_BANK_DETAILS` |
| unknown vendor | `{"vendor_id": "V999999", "bank_name": "x", "bic": "x", "currency": "EUR", "iban": "DE05600501015502467168"}` | `UNKNOWN_VENDOR` |
| unknown change | `get_vendor_bank_change` / `apply_vendor_bank_change` with `{"change_id": "CHG-9999"}` | `UNKNOWN_CHANGE` |

## 5. `run_sql`

| Case | Arguments | Expected |
|:--|:--|:--|
| aggregate | `{"query": "select company_code, count(*) as n from invoices group by company_code order by 1"}` | `columns: ["company_code","n"]`, 5 rows, `truncated: false` |
| spend by country | `{"query": "select v.country, round(sum(i.amount), 2) as spend from invoices i join vendors v using (vendor_id) group by 1 order by 2 desc"}` | one row per country |
| capped | `{"query": "select invoice_id from invoices"}` | 500 rows, `truncated: true` |
| bad SQL | `{"query": "select nope from nowhere"}` | `SQL_ERROR` |
| write attempt | `{"query": "delete from invoices"}` | `SQL_ERROR`, nothing deleted |
| two statements | `{"query": "select 1; select 2"}` | `SQL_ERROR` |

`run_sql` called **directly** on port 8750 will happily return `iban` or `tax_id` columns: the ERP is the system of record. Keeping those away from
the analytics agent is the gateway's SQL guard (Level 1). Test that later through port 8800.
