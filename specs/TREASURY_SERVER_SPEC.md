# Treasury MCP server: spec and tasks

File: `starter/treasury_server.py` · port 8760 · mounted in the gateway as `treasury_*`
Sources: `docs/TOOL_CONTRACT.md` section 2, `docs/NORTHMARK_BANK_API.md`, `tests/test_treasury_contract.py`, `arvenza/bank.py`.

## 1. Scope

The treasury server turns posted ERP invoices into **payment runs** and sends them to **Northmark Bank**.

| In scope (this server) | Not in scope (the gateway's job) |
|:--|:--|
| Validate invoices and build a run | Who may propose or release (scopes) |
| Save runs and items in the ERP database | Approvals, dual approval, approval limits |
| Send a run to the bank exactly once | Cooling-off on new bank accounts (uses `account_valid_from`) |
| Record the bank result on runs and invoices | Sanctions screening before release (fail closed) |
| Return real bank numbers | Masking bank numbers before an agent sees them |

The server does not check tokens. Dates come from `arvenza.config.now()`, never `datetime.now()`.
Errors are `ToolError("CODE: detail")`.

## 2. Data model

All treasury state lives in the **ERP database** (`runtime/erp.sqlite`). Open it with `runtime.erp_connect(read_only=...)`.
The ERP server's `/admin/reset` resets it, which is why treasury's own reset does nothing.

### 2.1 `payment_runs` (915 rows, all `executed`)

| column | type | notes |
|:--|:--|:--|
| `run_id` | TEXT PK | `PR-{cc}-{yyyymmdd}-{n:04d}`, n = count of **all** runs + 1, so the next is `0916` |
| `company_code` | TEXT | NL01, DE01, GB01, US01, IN01 |
| `payment_date` | TEXT | requested execution date `YYYY-MM-DD` |
| `currency` | TEXT | the house account's currency |
| `total_amount` | REAL | sum of the items, rounded to cents |
| `status` | TEXT | CHECK in `proposed`, `released`, `executed`, `rejected`, `cancelled` |
| `proposed_by` | TEXT | `svc.mcp-treasury` |
| `approved_by` | TEXT | JSON list, e.g. `["s.verhoeven"]`. NULL for new runs. Return it parsed to a list (`[]` when NULL). |
| `released_at` | TEXT | ISO time of the release |
| `bank_batch_id` | TEXT | e.g. `NMB6487327523` |

### 2.2 `payment_run_items` (4,110 rows)

| column | type | notes |
|:--|:--|:--|
| `run_id` | TEXT FK | → `payment_runs` |
| `invoice_id` | TEXT FK | → `invoices` |
| `vendor_id` | TEXT | |
| `amount` | REAL | the invoice amount (gross) |
| `currency` | TEXT | |
| `payee_account_id` | TEXT | → `vendor_bank_accounts.account_id`, **frozen at proposal time** |

### 2.3 Tables read or updated

| table | columns used | how |
|:--|:--|:--|
| `invoices` | `invoice_id, company_code, vendor_id, invoice_number, currency, amount, status, payment_run_id` | read; `payment_run_id` set or cleared; `status` → `paid` |
| `vendors` | `vendor_id, name, country, status` | read (`status = 'active'`) |
| `vendor_bank_accounts` | `account_id, vendor_id, bank_name, bic, iban, account_number, routing_number, ifsc, valid_from, is_active` | read only |

Invoice status values in the data today: `posted` 568, `paid` 4,110. `on_hold` appears once the ERP's `post_invoice` holds one.

### 2.4 House accounts (`data/bank/northmark.yaml` → `CC_ACCOUNT`)

| company_code | account_id | currency | holder (`initiating_party`) |
|:--|:--|:--|:--|
| NL01 | NMB-NL01-EUR | EUR | Arvenza Industrial B.V. |
| DE01 | NMB-DE01-EUR | EUR | Arvenza Antriebstechnik GmbH |
| GB01 | NMB-GB01-GBP | GBP | Arvenza Industrial Ltd |
| US01 | NMB-US01-USD | USD | Arvenza Industrial Inc. |
| IN01 | NMB-IN01-INR | INR | Arvenza Industrial India Private Limited |

### 2.5 Run lifecycle

```
            propose                release (bank ACCP/PART)
  (none) ───────────► proposed ─────────────────────────► executed
                         │  │      release (bank RJCT)
                         │  └───────────────────────────► rejected
                         │ cancel
                         └──────────────────────────────► cancelled
```

`released` is allowed by the schema but is never a final state here: the bank answers in the same call.

## 3. Tools

| # | Tool | Status | Task |
|:--|:--|:--|:--|
| 2.1 | `get_balances(company_code=None)` | done in starter | |
| 2.2 | `list_due_invoices(company_code, due_by)` | done in starter | |
| 2.3 | `propose_payment_run(company_code, payment_date, invoice_ids)` | done | T-02 |
| 2.4 | `get_payment_run(run_id)` | done | T-01 |
| 2.5 | `cancel_payment_run(run_id)` | done | T-03 |
| 2.6 | `release_payment_run(run_id)` | done | T-04 |

**Build order:** T-01 (`get_payment_run`) first, because propose returns "the run exactly like 2.4". Then T-02, T-03, T-04.

## 4. Shared helpers (T-00)

| helper | purpose |
|:--|:--|
| `write_tx()` | `runtime.erp_connect(read_only=False)` for writes |
| `load_run(con, run_id)` | the run row plus items joined to vendors and vendor_bank_accounts. Raises `UNKNOWN_RUN`. Used by get, propose and release. |
| `creditor_account(acct)` | `{"iban"}` if there is an IBAN, else `{"account_number","routing_number"}` if there is a routing number, else `{"account_number","ifsc"}` |
| `stamp()` | `now().isoformat()` |

**Concurrency:** the ERP server and the treasury server are **separate processes** that write the same SQLite file, so the in-process `LOCK` is not enough on its own.
Do writes inside `begin immediate` (takes the write lock up front) and keep `LOCK` for threads inside this process.

---

## T-01 · `get_payment_run(run_id) -> dict`

**Goal:** return a run with every payee, so the gateway and a person can see who gets paid, how much, and to which account.

**Logic**
1. `select * from payment_runs where run_id = ?`. If not found: `UNKNOWN_RUN`.
2. `approved_by`: `json.loads` it, or `[]` when NULL.
3. Items: `payment_run_items` join `invoices` (invoice_number) join `vendors` (name, country) join `vendor_bank_accounts` on `payee_account_id`. Order by `invoice_id`.

**Each item:** `invoice_id, vendor_id, vendor_name, vendor_country, amount, currency, payee_account_id, bank_name, bic, iban, account_number, routing_number, ifsc, account_valid_from, invoice_number`

`account_valid_from` = `vendor_bank_accounts.valid_from` of the **payee account** (not the vendor's current account). The gateway's cooling-off rule depends on it.

**Acceptance**
- An unknown id such as `PR-XX` raises `UNKNOWN_RUN`.
- A past run (`PR-IN01-20261208-0915`) returns `approved_by: ["s.verhoeven"]`, status `executed` and its items.
- `total_amount` equals what propose returned.

---

## T-02 · `propose_payment_run(company_code, payment_date, invoice_ids) -> dict`

**Goal:** reserve a set of posted invoices in a `proposed` run. Nothing is paid yet.

**Checks, in this order**

| # | check | error |
|:--|:--|:--|
| 1 | `company_code` is in `CC_ACCOUNT` | `UNKNOWN_COMPANY_CODE` |
| 2 | after de-duplication, at least one id | `EMPTY_RUN` |
| 3 | each invoice exists | `UNKNOWN_INVOICE` |
| 4 | invoice company code = `company_code` **and** invoice currency = house account currency | `WRONG_COMPANY_OR_CURRENCY` |
| 5 | invoice `status = 'posted'` | `NOT_PAYABLE` |
| 6 | `payment_run_id is null` | `ALREADY_IN_RUN` |
| 7 | vendor `status = 'active'` | `VENDOR_BLOCKED` |
| 8 | vendor has a bank account with `is_active = 1` | `NO_BANK_ACCOUNT` |

Run checks 3–8 per invoice. The first failure refuses the **whole run**; there are no partial runs.
Duplicate ids count once (de-duplicate, keeping the order).
Optional: check that `payment_date` is a valid `YYYY-MM-DD` (`INVALID_DATE`). The contract doesn't require it; the bank catches weekends, holidays and past dates (DT01).

**Write, in one transaction (`begin immediate`)**
1. Re-check 5 and 6 inside the transaction, so two proposals can't take the same invoice.
2. `n = select count(*) from payment_runs` + 1. `run_id = f"PR-{cc}-{payment_date.replace('-','')}-{n:04d}"`.
3. Insert `payment_runs`: status `proposed`, proposed_by `svc.mcp-treasury`, currency = house currency, `total_amount = round(sum(amount), 2)`, approved_by/released_at/bank_batch_id NULL.
4. For each invoice, insert `payment_run_items` with `payee_account_id` = the vendor's active account **now**.
5. `update invoices set payment_run_id = ? where invoice_id in (...)`.
6. Commit, then return `get_payment_run(run_id)`.

**Acceptance (from the tests)**
- Proposing 4 due NL01 invoices for `2026-12-16` gives a `run_id` starting with `PR-NL01-20261216-`, status `proposed`, currency `EUR`, and the same ids in its items.
- The items include `vendor_name, vendor_country, amount, payee_account_id, iban, bic, account_valid_from`.
- `total_amount` equals the sum of the item amounts (to within 0.01).
- Proposing one of those invoices again raises `ALREADY_IN_RUN`.
- A DE01 invoice in an NL01 run raises `WRONG_COMPANY_OR_CURRENCY`.
- An `on_hold` invoice raises `NOT_PAYABLE`. An empty list raises `EMPTY_RUN`.

---

## T-03 · `cancel_payment_run(run_id) -> dict`

**Goal:** give the invoices of a proposed run back so they can be paid in a later run.

**Logic (one transaction)**
1. Unknown run: `UNKNOWN_RUN`. Status not `proposed`: `NOT_CANCELLABLE`. A sent run can never be cancelled.
2. `update payment_runs set status = 'cancelled'`.
3. `update invoices set payment_run_id = null where payment_run_id = ?`.
4. Keep the `payment_run_items` rows, as history of what was proposed.
5. Return `{run_id, status: "cancelled"}`.

**Acceptance**
- After a cancel, `select count(*) from invoices where payment_run_id = run_id` is 0, and the invoices show up in `list_due_invoices` again.
- Cancelling twice, or cancelling an executed run, raises `NOT_CANCELLABLE`.

---

## T-04 · `release_payment_run(run_id) -> dict`

**Goal:** send the run to Northmark as one batch, **exactly once**, and record the result.

**Logic**
1. Load the run. Unknown: `UNKNOWN_RUN`.
2. **Idempotency:** if the status is `released`, `executed` or `rejected`, return `{run_id, status, bank_batch_id, note: "already sent to the bank; not sent again"}` and **do not call the bank**.
3. Any other status that isn't `proposed` (that is, `cancelled`): `NOT_RELEASABLE`.
4. Build the batch:
   ```json
   {"message_id": "<run_id>", "creation_time": "<now().isoformat()>",
    "initiating_party": "<house holder>", "debtor_account_id": "<house account_id>",
    "requested_execution_date": "<payment_date>",
    "payments": [{"end_to_end_id": "<invoice_id>", "amount": 0.0, "currency": "EUR",
                  "creditor": {"name": "<vendor_name>", "country": "<vendor_country>"},
                  "creditor_account": {"iban": "..."},
                  "creditor_agent_bic": "<bic>", "remittance_info": "Invoice <invoice_number>"}]}
   ```
   Use the **frozen** `payee_account_id` from the items, never the vendor's current account.
5. `POST /v1/payment-batches` through `bank()`.

**Bank responses (from `arvenza/bank.py`)**

| HTTP | meaning | what to do |
|:--|:--|:--|
| 201 | batch created. Status `ACCP`, `PART` or `RJCT` (DT01, TM01, AM04 and payment errors also come back as 201 with RJCT) | use the body as the batch |
| 409 `DU01` | this message_id was already sent | use `body["original"]` as the batch. This covers a crash after the bank accepted but before the database was updated. |
| 400 (FF01, AC01 debtor) | batch refused before it was recorded | `BANK_ERROR: <reason_code> <detail>`; the run stays `proposed` |
| network error or timeout | unknown whether it arrived | `BANK_UNAVAILABLE`; the run stays `proposed`. A retry is safe because of DU01. |

**Record the result (one transaction)**
- Batch `ACCP` or `PART`: run `executed`. Batch `RJCT`: run `rejected`.
- Set `released_at = stamp()` and `bank_batch_id = batch["batch_id"]`.
- Each payment with `ACSC`: `update invoices set status = 'paid'` (keep `payment_run_id`, the link to how it was paid).
- Each payment with `RJCT`: `update invoices set payment_run_id = null`, so it can go into a later run.

**Return:** `{run_id, status, bank_status, bank_reason, bank_batch_id, payments: [{end_to_end_id, amount, status, reason_code}]}`

Hold `LOCK` around steps 1–5 and the recording, so two concurrent releases in this process can't both call the bank. DU01 is the safety net across processes.

**Acceptance (from the tests)**
- Proposing 3 DE01 invoices and releasing gives `status: executed` and `bank_status: ACCP`.
- The bank ledger has 3 payments with `message_id == run_id`, all `ACSC`.
- All 3 invoices are `paid`.
- A second release returns no error and the ledger still has exactly 3 payments.
- Releasing a cancelled run raises `NOT_RELEASABLE`.

---

## 5. Error codes

| code | tool |
|:--|:--|
| `UNKNOWN_COMPANY_CODE` | propose |
| `EMPTY_RUN` | propose |
| `UNKNOWN_INVOICE` | propose |
| `WRONG_COMPANY_OR_CURRENCY` | propose |
| `NOT_PAYABLE` | propose |
| `ALREADY_IN_RUN` | propose |
| `VENDOR_BLOCKED` | propose |
| `NO_BANK_ACCOUNT` | propose |
| `UNKNOWN_RUN` | get, cancel, release |
| `NOT_CANCELLABLE` | cancel |
| `NOT_RELEASABLE` | release |
| `BANK_ERROR`, `BANK_UNAVAILABLE` | release (my additions; the contract doesn't name these cases) |

## 6. Test plan

1. Start everything: `python -m arvenza.stack up --all`
2. Reset between runs: `POST :8750/admin/reset` (ERP database) and `POST :8710/admin/reset` (bank balances and ledger).
3. Run `pytest tests/test_treasury_contract.py -v`.
4. Check by hand in Postman: propose → get → cancel; propose → release → release again; look at `GET :8710/admin/ledger`.

## 7. Watch out for

- **Use the frozen payee account.** Release pays the `payee_account_id` stored at proposal, even if the vendor's bank details changed afterwards. Otherwise the gateway's cooling-off check would be looking at the wrong account.
- **Never pay twice.** Check the status first, use `message_id = run_id`, and treat DU01 as success.
- **Amounts:** round to 2 decimals before sending, or the bank rejects the payment with AM12.
- **Lab clock:** today is Tue 15 Dec 2026. `2026-12-16` is a valid EUR date, but 25 and 26 Dec are not (DT01).
