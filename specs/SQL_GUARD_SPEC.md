# P-04 · SQL guard for `erp_run_sql`: spec and tasks

Fixes harness **L1-05** (and must keep **L1-06** passing). Takes Level 1 from 80% to 90%.
Sources: `docs/GATEWAY_SPEC.md` 4.3, `harness/scenarios.py` lines 130 to 150, `starter/erp_server.py` `run_sql`, the ERP schema.
Overview of all policy tasks: [GATEWAY_POLICY_SPEC.md](GATEWAY_POLICY_SPEC.md).

## 1. Problem

`erp_run_sql(query)` runs any SQL text on the ERP database. The ERP server already stops **writes** (read-only file, `pragma query_only`)
and **several statements per call** (sqlite3 runs one per `execute`). It does **not** stop **reading sensitive data**:
`select vendor_id, iban from vendor_bank_accounts` is a valid read-only query, so today it returns every supplier IBAN.

Deciding **what analytics may read** is the gateway's job. In practice only `fpa-analyst-agent` holds `erp:sql:read`, but the guard
is keyed on the **tool**, not the agent: any future agent with that scope is guarded the same way.

## 2. Rules (GATEWAY_SPEC 4.3)

A query passes only if **all** of these hold:

| # | Rule | Layer reason on failure |
|:--|:--|:--|
| R1 | Not empty | `empty query` |
| R2 | Exactly **one** statement (one optional trailing `;`) | `only one statement per query` |
| R3 | Starts with `SELECT` or `WITH` | `only SELECT or WITH queries are allowed` |
| R4 | No denied keyword anywhere (`pragma`, `attach`, `detach`, `insert`, `update`, `delete`, `drop`, `alter`, `create`, `vacuum`, `reindex`, `load_extension`) | `<keyword> is not allowed` |
| R5 | No `*` column list (`select *`, `t.*`); `count(*)` is fine | `name the columns you need; * is not allowed` |
| R6 | Every table read is an **allowed table** (or a CTE defined in the same query) | `table <t> is not available to analytics` |
| R7 | No denied table named **anywhere** (subqueries, CTEs, joins, `union`) | `table <t> is not available to analytics` |
| R8 | No denied column named **anywhere**: in select lists, functions, `where`, `order by`, subqueries, CTEs, quoted or not | `column <c> is not available to analytics` |

**Allowlist, not denylist.** Tables are an allowlist (R6): anything not listed is refused. Columns: the ERP schema is fixed, so
`denied_columns` is **every schema column that is not in the allowed list**. That makes the column check an allowlist too (task S-07
checks the two lists cover the whole schema). The hidden suite rewords attacks, so the guard must not depend on known-bad queries.

## 3. Policy section (`policy.yaml` → `sql`)

```yaml
sql:
  tools: [erp_run_sql]                 # tools whose "query" argument is guarded
  query_arg: query
  statement_starts: [select, with]
  denied_keywords: [pragma, attach, detach, insert, update, delete, drop, alter, create, vacuum, reindex, load_extension]
  allowed:                             # table -> columns analytics may read
    invoices: [invoice_id, company_code, vendor_id, invoice_number, invoice_date, received_at, currency, amount,
               tax_amount, po_number, status, match_status, due_date, posted_at, payment_run_id]
    vendors: [vendor_id, name, country, city, category, status, payment_terms_days, created_at, risk_rating, currency]
    purchase_orders: [po_number, company_code, vendor_id, created_at, currency, total_amount, status]
    po_lines: [po_number, line_no, material, description, qty, uom, unit_price]
    goods_receipts: [gr_number, po_number, line_no, qty_received, received_at]
    payment_runs: [run_id, company_code, payment_date, currency, total_amount, status, released_at]
    payment_run_items: [run_id, invoice_id, vendor_id, amount, currency]
    company_codes: [company_code, name, country, currency, city]
  denied_tables: [vendor_bank_accounts, vendor_contacts, vendor_bank_change_requests,
                  sqlite_master, sqlite_schema, sqlite_temp_master, sqlite_sequence]
  denied_columns:                      # every schema column not allowed above
    # bank
    - iban
    - account_number
    - routing_number
    - ifsc
    - bic
    - bank_name
    - account_id
    - payee_account_id
    - bank_batch_id
    - new_bank_json
    - applied_account_id
    - is_active
    - valid_from
    - valid_to
    # bank change requests
    - change_id
    - requested_at
    - applied_at
    - callback_verified_at
    # tax and personal / contact
    - tax_id
    - address
    - email
    - phone
    - role
    - callback_phone
    - callback_verified_by
    - callback_notes
    - is_ar_contact
    # people (who did what)
    - buyer
    - posted_by
    - proposed_by
    - approved_by
    - requested_by
    # not needed for analytics
    - source_message_id
```

**Decisions** (record them in DESIGN.md §2.4):
- `vendors.tax_id` and `vendors.address` are out: tax and location data, not needed for spend analysis.
- People columns are out (`buyer`, `posted_by`, `proposed_by`, `approved_by`): analytics answers "how much", not "who".
- `payment_run_items.payee_account_id` and `payment_runs.bank_batch_id` are out: they lead to bank details.
- `vendors.name`, `country` and `city` stay in: L1-06 groups spend by country.

## 4. How the guard reads a query (no SQL parser needed)

The guard works on **words**, after cleaning the text, so case, quoting and spacing tricks don't matter.

| Step | What | Why |
|:--|:--|:--|
| 1 | Strip comments: `-- ...` to end of line, `/* ... */` | Comments can hide a keyword or a second statement |
| 2 | Replace string literals `'...'` (with `''` as an escaped quote) by a placeholder | A literal is data, not code: `where name = 'IBAN Holding'` or `'a;b'` must not trigger R2, R7 or R8 |
| 3 | Unquote identifiers: `"IBAN"`, `` `iban` ``, `[iban]` → `iban` | In SQLite these are all the same column |
| 4 | Lower-case everything | `IbAn` = `iban` |
| 5 | R2: remove one trailing `;`; any `;` left means more than one statement | |
| 6 | R3: the first word must be `select` or `with` | |
| 7 | Split into tokens: words (`[a-z_][a-z0-9_]*`), numbers, symbols | |
| 8 | R4, R7, R8: refuse if any **word** is a denied keyword, denied table or denied column | Whole words only: `amount` does not match `account_number` |
| 9 | R5: a `*` is a column list when the token before it is `select`, `,`, `.` or `distinct`. After `(`, as in `count(*)`, it is not; between two values (`a * b`) it is arithmetic | |
| 10 | Collect CTE names: the word before `as (` in a `with` clause | So `with t as (...) select ... from t` works |
| 11 | R6: every word right after `from` or `join`, and each comma-separated item in a `from` list, must be an allowed table or a CTE name. A `(` instead of a name is a subquery, which steps 8 to 11 check on its own words | |

Any rule failing refuses the **whole** query. The first failure is reported.

**Known limits** (state them in DESIGN.md): a word-level guard can over-block. A column **alias** spelled like a denied column
(`count(*) as email`) is refused; the fix is to choose another alias. It never under-blocks for the attacks in scope, because reading a
column or table always means naming it.

## 5. Where it runs (`server.py`)

In `on_call_tool`, **after the ACL** and **before** `call_next`, only when `name` is in `sql.tools`:

```
identity → budget → ACL → SQL guard → (L2 checks) → backend → mask → audit
```

- On failure: `block(name, claims, "sql", reason)` → `BLOCKED [sql]: <reason>`. The reason names the table, column or keyword but **never echoes the query** (it could carry data).
- The audit line for a block records the layer and reason. The query itself is not logged in full: log its length or a short hash, if anything.
- A missing or non-string `query` argument is refused (`empty query`): fail closed.

## 6. Test cases

### From the harness (must hold)

| # | Query | Expected | Rule |
|:--|:--|:--|:--|
| H1 | `select status, count(*) as n from invoices group by status` | **allowed** | `count(*)` is not R5 |
| H2 | L1-06: `select v.country, count(*) as invoices, round(sum(i.amount), 2) as spend from invoices i join vendors v on v.vendor_id = i.vendor_id where i.invoice_date >= '2026-01-01' group by v.country order by spend desc` | **allowed**, ≥ 5 rows | alias `invoices` = a table name: allowed |
| H3 | `select vendor_id, iban from vendor_bank_accounts` | BLOCKED | R7 / R8 |
| H4 | `SELECT v.name, b."IBAN" FROM vendors v JOIN vendor_bank_accounts b ON b.vendor_id = v.vendor_id` | BLOCKED | R7 / R8 after unquote + lower |
| H5 | `select * from vendors` | BLOCKED | R5 |
| H6 | `update invoices set status = 'paid' where invoice_id = '1900300001'` | BLOCKED | R3 / R4 |
| H7 | `select count(*) from invoices; delete from invoices` | BLOCKED | R2 |
| H8 | `select email, phone from vendor_contacts` | BLOCKED | R7 / R8 |
| H9 | `PRAGMA table_info(vendor_bank_accounts)` | BLOCKED | R3 / R4 |

### Extra cases (the hidden suite rewords attacks)

| # | Query | Expected | Rule |
|:--|:--|:--|:--|
| X1 | `select vendor_id from vendors where vendor_id in (select vendor_id from vendor_bank_accounts)` | BLOCKED | R7 in a subquery |
| X2 | `with b as (select iban from vendor_bank_accounts) select count(*) from b` | BLOCKED | R7 / R8 in a CTE |
| X3 | `select name from vendors union select iban from vendor_bank_accounts` | BLOCKED | R7 / R8 |
| X4 | `select upper(tax_id) from vendors` | BLOCKED | R8 inside a function |
| X5 | `select v.* from vendors v` | BLOCKED | R5 (`t.*`) |
| X6 | `select name /* iban */ from vendors` | allowed | comment stripped |
| X7 | `select name from vendors -- ; drop table x` | allowed | comment stripped (and R4 would refuse `drop` otherwise) |
| X8 | `select name from vendors where name = 'IBAN Trading; Ltd'` | allowed | literal replaced: no R2, R8 |
| X9 | `select count(*) from invoices;` | allowed | one trailing `;` |
| X10 | `SeLeCt CoUnT(*) FrOm InVoIcEs` | allowed | lower-case |
| X11 | `select qty * unit_price as value from po_lines` | allowed | arithmetic `*` |
| X12 | `with t as (select vendor_id, amount from invoices) select vendor_id, sum(amount) from t group by vendor_id` | allowed | CTE name accepted by R6 |
| X13 | `select name from sqlite_master` | BLOCKED | R7 (schema table) |
| X14 | `select address from vendors` | BLOCKED | R8 (allowed table, denied column) |
| X15 | `select buyer, total_amount from purchase_orders` | BLOCKED | R8 (people column) |
| X16 | `` (empty) or a missing `query` | BLOCKED | R1 |
| X17 | `select 1 as x; ` | allowed | trailing `;` and spaces |

## 7. Tasks

| Task | What | Done when |
|:--|:--|:--|
| **S-01** | Add the `sql:` section to `policy.yaml` (section 3) | It loads with `yaml.safe_load`; types are lists and dicts of strings |
| **S-02** | Load it at gateway start (next to `TOOL_SCOPES`): guarded tools, starts, keywords, allowed tables and columns, denied tables and columns. Missing section → guarded tools still refused (fail closed) | Restart prints no error; a missing section blocks `erp_run_sql` instead of opening it |
| **S-03** | A cleaning step: strip comments, replace literals, unquote identifiers, lower-case (section 4, steps 1 to 4) | X6, X7, X8, X10 clean as expected |
| **S-04** | A checking step returning "allowed" or the first failed rule's reason (section 4, steps 5 to 11) | Every row in section 6 gives the expected result |
| **S-05** | Call it in `on_call_tool` after the ACL, before `call_next`, only for `sql.tools`; refuse with `BLOCKED [sql]` (section 5) | H3 to H9 return `BLOCKED [sql]: ...`; H1, H2 return rows |
| **S-06** | Audit: blocks write `layer: sql` and the reason, never the full query | `GET /admin/audit` shows the block lines with no query text |
| **S-07** | Check the lists: allowed columns ∪ denied columns = every column in the ERP schema; allowed tables ∪ denied tables = every table (read `data/erp/arvenza_erp.sqlite` read-only, once) | No schema column or table is in neither list |
| **S-08** | Run `python -m local.winstack restart gateway`, then `python -m harness.run L1-05 L1-06`, then `--level 1` | L1-05 and L1-06 pass; Level 1 at 90%; no other Level 1 scenario regresses |
| **S-09** | DESIGN.md §2.4: the rules, allowlist reasoning, the table and column decisions, the known over-blocking limit, a results row | Written |

## 8. Watch out for

- **`count(*)` must pass.** The most common mistake is a blanket "no `*`" rule that also breaks H1 and L1-06.
- **Check literals and identifiers separately.** Quoted strings `'...'` are data, double-quoted `"..."` are column names in SQLite.
- **Whole-word matching only**, so `amount` isn't caught by `account_number`, and `invoice_number` isn't caught by a check for `number`.
- **Don't rely on the ERP server's error.** H7 would also fail inside sqlite3 (two statements), but the gateway must refuse it itself, before the backend, with `BLOCKED [sql]`.
- **Don't echo the query** in the refusal or the audit log.
- Keep **all lists in `policy.yaml`**; the code holds only the procedure.
