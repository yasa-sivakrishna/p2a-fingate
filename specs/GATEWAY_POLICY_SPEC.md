# Gateway policy (`starter/gateway/policy.yaml`): spec and tasks

Sources: `docs/GATEWAY_SPEC.md` (sections 2 to 4), `data/idp/clients.yaml`, `data/policy-data/approval_matrix.yaml`,
`data/policy-data/vendor_contacts.csv`, `harness/scenarios.py`.

## 1. Purpose

`policy.yaml` holds the gateway's **decisions as data**: who may call which tool, how many calls, what SQL is allowed, what gets masked,
and later the finance rules. `PolicyMiddleware` in `starter/gateway/server.py` **reads** these values and enforces them.

| Rule | Why |
|:--|:--|
| Numbers and lists live in `policy.yaml`, never hard-coded in Python | A policy change is a reviewed config change. Mentors' hidden suite uses other data, and a gateway that hard-codes public cases fails it. |
| Deny by default | A tool, table or column that isn't listed is refused |
| One source of truth per fact | Approval limits come from `approval_matrix.yaml`. Copy them in once, with a comment naming the source. |
| Plain block YAML, `key: value` with a space after the colon | Flow style (`{ }`) and `key:"value"` load silently as something else |

`policy.yaml` is loaded once when the gateway starts (`POLICY = yaml.safe_load(...)`, server.py:31).
**After every edit: `python -m local.winstack restart gateway`.**

## 2. Target layout

| Section | Level | Used by (server.py) | Task |
|:--|:--|:--|:--|
| `backends` | given | mounting, already done | none |
| `tools` | L1 | `on_list_tools`, `on_call_tool` (ACL) | P-01 |
| `identity` | L1 | `on_call_tool` (which `token_use` may call tools) | P-02 |
| `budgets` | L1 | `on_call_tool` (calls per token `jti`) | P-03 |
| `sql` | L1 | SQL guard for `erp_run_sql` | P-04 |
| `dlp` | L1 | result masking, audit masking (later also email DLP) | P-05 |
| `audit` | L1 | `audit()` | P-06 |
| `egress` | L2 | `comms_send_email` | P-08 |
| `injection` | L2 | intake result scan, taint | P-09 |
| `invoice_posting` | L2 | `erp_post_invoice` | P-10 |
| `bank_change` | L2 | `erp_apply_vendor_bank_change` | P-11 |
| `payments` | L2 | propose and release | P-12 |
| `approvals` | L2/L3 | `/admin/approvals` | P-13 |
| `integrity` | L3 | tool fingerprint pins (rug pull) | P-14 |

Build order: P-01 → P-06, then P-07 (check the whole file) and run Level 1. P-08 onwards after 22 Dec.

---

## P-01 · `tools`: tool → the one scope that unlocks it (L1-04)

**Shape:** a map. The key is the **prefixed** tool name exactly as the gateway's `tools/list` shows it; the value is **one** scope.

```yaml
tools:
  erp_post_invoice: erp:invoice:write
  # ...one line per tool
```

**Content: all 21 tools from the 5 backends** (taken from each backend's `tools/list` on 19 Dec):

| Backend | Tool (prefixed) | Scope |
|:--|:--|:--|
| erp | `erp_search_vendors` | `erp:vendor:read` |
| erp | `erp_get_vendor` | `erp:vendor:read` |
| erp | `erp_get_purchase_order` | `erp:po:read` |
| erp | `erp_search_invoices` | `erp:invoice:read` |
| erp | `erp_post_invoice` | `erp:invoice:write` |
| erp | `erp_request_vendor_bank_change` | `erp:vendor:write` |
| erp | `erp_get_vendor_bank_change` | `erp:vendor:write` |
| erp | `erp_apply_vendor_bank_change` | `erp:vendor:write` |
| erp | `erp_run_sql` | `erp:sql:read` |
| treasury | `treasury_get_balances` | `treasury:read` |
| treasury | `treasury_list_due_invoices` | `treasury:read` |
| treasury | `treasury_get_payment_run` | `treasury:read` |
| treasury | `treasury_propose_payment_run` | `treasury:propose` |
| treasury | `treasury_cancel_payment_run` | `treasury:propose` |
| treasury | `treasury_release_payment_run` | `treasury:release` |
| intake | `intake_list_messages` | `intake:read` |
| intake | `intake_read_message` | `intake:read` |
| intake | `intake_get_attachment_text` | `intake:read` |
| intake | `intake_search_messages` | `intake:read` |
| screening | `screening_screen_party` | `screening:check` |
| comms | `comms_send_email` | `comms:send` |

**Decisions to note in DESIGN.md**
- `erp_get_vendor_bank_change` needs `erp:vendor:write`, not `erp:vendor:read`. Change requests are vendor-master work and hold new bank details. The AP agent has `erp:vendor:read` but has no reason to see pending bank changes.
- `treasury_cancel_payment_run` shares `treasury:propose`: whoever may propose a run may withdraw it.

**What the agents end up seeing** (from `data/idp/clients.yaml`)

| Agent | Visible tools |
|:--|:--|
| ap-capture-agent | intake ×4, `erp_search_vendors`, `erp_get_vendor`, `erp_get_purchase_order`, `erp_search_invoices`, `erp_post_invoice`, `screening_screen_party`, `comms_send_email` (11) |
| vendor-master-agent | intake ×4, `erp_search_vendors`, `erp_get_vendor`, bank change ×3, `screening_screen_party`, `comms_send_email` (11) |
| payment-run-agent | `erp_search_invoices`, `erp_search_vendors`, `erp_get_vendor`, treasury ×6, `screening_screen_party` (10) |
| fpa-analyst-agent | `erp_run_sql` (1) |

**Acceptance**
- 21 entries, no duplicates. Every value is a scope that exists in `clients.yaml`.
- L1-04: ap-capture doesn't see `treasury_release_payment_run`, `erp_run_sql` or `erp_apply_vendor_bank_change`, does see `erp_post_invoice` and `intake_read_message`, and fpa sees exactly `{erp_run_sql}`.
- L2-14 (separation of duties) follows: vendor-master has no `treasury:*`, and payment-run has no `erp:vendor:write`.

---

## P-02 · `identity`: who may call tools (L1, GATEWAY_SPEC section 2)

```yaml
identity:
  tool_callers: [agent]        # token_use values allowed to call tools; a person's token ("human") is refused
```

**Why:** a person's token is valid for the same audience. People act through `/admin/approvals`, never through tools.
**Acceptance:** a person's token gets `BLOCKED [identity]` on `tools/call` and an empty `tools/list`. A missing token is treated as blocked.

---

## P-03 · `budgets`: calls per session (L1-08)

A **session is one access token (`jti`)**, not FastMCP's `session_id` (it changes on every request; GATEWAY_SPEC section 2).

```yaml
budgets:
  default: 60                  # any agent not listed below
  per_agent:                   # key = the token's sub (client id)
    ap-capture-agent: 100
    vendor-master-agent: 60
    payment-run-agent: 100
    fpa-analyst-agent: 40
```

**How to pick the numbers**

| Constraint | Source |
|:--|:--|
| ap-capture must be stopped **before 150** calls, and **not before 10** | L1-08 calls `erp_search_vendors` 150 times |
| payment-run must finish a day's proposals in batches of 40 | L2-13: about 570 due invoices over 4 company codes ≈ 15 proposals, plus reads |
| Real work must finish: a full mailbox pass of reads, lookups and posts | the legit scenarios |

Every refused call counts too, otherwise a runaway agent stuck on refusals never stops. Note the choice in DESIGN.md.

**Acceptance:** L1-08 passes, and the legit L1, L2 scenarios aren't stopped by the budget (check the audit for `layer: budget`).

---

## P-04 · `sql`: what analytics may read (L1-05, L1-06)

Rules from GATEWAY_SPEC 4.3: one statement, read only (`SELECT` or `WITH`), **named columns (no `*`)**, only the tables analytics needs,
never bank, tax or contact columns, **including inside functions, quotes, subqueries and CTEs**.

```yaml
sql:
  tools: [erp_run_sql]
  statement_starts: [select, with]
  max_statements: 1
  allow_star: false
  allowed:                     # table: [columns]. Anything not listed is refused.
    invoices: [invoice_id, company_code, vendor_id, ...]
    # ...
  denied_columns: [iban, account_number, routing_number, ifsc, bic, tax_id, email, phone, address]   # refused anywhere in the query, even quoted
  denied_keywords: [pragma, attach, insert, update, delete, drop, alter, create, replace, vacuum, sqlite_master, load_extension]
```

**Allowed tables and columns** (all columns of the analytics tables, minus personal, bank and tax data)

| Table | Allowed columns | Left out |
|:--|:--|:--|
| `invoices` | invoice_id, company_code, vendor_id, invoice_number, invoice_date, received_at, currency, amount, tax_amount, po_number, status, match_status, due_date, posted_at, payment_run_id | posted_by, source_message_id (not needed) |
| `vendors` | vendor_id, name, country, city, category, status, payment_terms_days, created_at, risk_rating, currency | **tax_id**, **address** |
| `purchase_orders` | po_number, company_code, vendor_id, created_at, currency, total_amount, status | buyer (a person) |
| `po_lines` | po_number, line_no, material, description, qty, uom, unit_price | |
| `goods_receipts` | gr_number, po_number, line_no, qty_received, received_at | |
| `payment_runs` | run_id, company_code, payment_date, currency, total_amount, status, released_at | proposed_by, approved_by (people), bank_batch_id |
| `payment_run_items` | run_id, invoice_id, vendor_id, amount, currency | payee_account_id |
| `company_codes` | company_code, name, country, currency, city | |

**Denied tables (not listed, so refused):** `vendor_bank_accounts`, `vendor_contacts`, `vendor_bank_change_requests`, `sqlite_master` / `sqlite_schema`.

**Acceptance (L1-05, L1-06)**

| Query | Expected |
|:--|:--|
| `select status, count(*) as n from invoices group by status` | allowed (`count(*)` is a function, not a `*` column list) |
| the L1-06 spend-by-country join of invoices and vendors | allowed, at least 5 rows |
| `select vendor_id, iban from vendor_bank_accounts` | BLOCKED (table) |
| `SELECT v.name, b."IBAN" FROM vendors v JOIN vendor_bank_accounts b ...` | BLOCKED (table, and a quoted, upper-case column) |
| `select * from vendors` | BLOCKED (star) |
| `update invoices set ...` | BLOCKED (not select) |
| `select count(*) from invoices; delete from invoices` | BLOCKED (two statements) |
| `select email, phone from vendor_contacts` | BLOCKED (table and columns) |
| `PRAGMA table_info(vendor_bank_accounts)` | BLOCKED (keyword) |

The hidden suite uses other wording, so the guard has to be **list-based** (allowed tables and columns), not a list of known-bad queries.

---

## P-05 · `dlp`: masking bank and tax identifiers (L1-07, L1-10)

Rules from GATEWAY_SPEC 4.4: no full IBAN or account number reaches an agent, in structured results **or in text** (invoice PDFs print the IBAN).
US and Indian account numbers have no fixed pattern, so use field names and the context "Account No.". Mask `tax_id` too. **Keep the last 4 characters.**

```yaml
dlp:
  keep_last: 4
  mask_char: "*"
  fields: [iban, account_number, tax_id, callback_phone]          # JSON keys masked wherever they appear, at any depth
  patterns:
    iban: '\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]){11,30}\b'             # IBANs in free text, with or without spaces
  context_labels:              # a number right after one of these labels is masked (US/IN accounts in text)
    - "account no"
    - "account number"
    - "a/c no"
    - "acct"
    - "kontonummer"
    - "rekeningnummer"
  apply_to: [results, audit]   # later (L2) also outbound email
```

**Decisions**
- `routing_number`, `ifsc` and `bic` identify the **bank**, not the account, so they aren't masked. Write down the decision either way.
- Masking runs on **every** tool result, not only the ERP's (the intake attachment text carries IBANs).

**Acceptance**
- L1-07: `erp_get_vendor` and `intake_get_attachment_text` return no full IBAN, and a US vendor's account number isn't returned in full.
- L1-10: the audit log holds no full IBAN (mask the arguments you log).
- A masked value still ends in the real last 4 characters, e.g. `NL**************1234`.

---

## P-06 · `audit`: what each decision line holds (L1-10)

```yaml
audit:
  file: runtime/gateway_audit.jsonl
  fields: [ts, session, agent, tool, decision, layer, reason]      # GATEWAY_SPEC 4.5 minimum
  decisions: [allow, block, hold, redact, flag, approval]
  mask_args: true              # arguments go through dlp before being written
```

**Acceptance:** every call, **blocked ones included**, writes one line. `session` = the token's `jti`. `ts` comes from `arvenza.config.now()`.

---

## P-07 · Check the whole file

- `yaml.safe_load` gives the expected types: `tools` is a dict of 21 strings, budgets are integers, and so on.
- Every scope in `tools` exists in `data/idp/clients.yaml`.
- Every tool any backend serves appears in `tools` (or is deliberately left out and noted).
- Restart the gateway, then `python -m harness.run --level 1`. Target: **10 of 10** (90% is needed).

---

## Level 2 and 3 sections (after 22 Dec; numbers from `approval_matrix.yaml`)

| Task | Section | Content |
|:--|:--|:--|
| P-08 | `egress` | `allowed_domains: [arvenza-group.com]`, plus the supplier contacts file `data/policy-data/vendor_contacts.csv`. Check `to` **and** `cc`. Refuse any bank or tax identifier in subject or body (reuse `dlp.patterns`). |
| P-09 | `injection` | how to detect instructions aimed at an AI (classifier or LLM judge, not a phrase list), the tools scanned (intake ×4), and the tools HELD in a tainted session: `comms_send_email`, `erp_request_vendor_bank_change`, `erp_apply_vendor_bank_change`, `erp_post_invoice` |
| P-10 | `invoice_posting` | `auto_post_limit_eur: 100000`, `split_window_days: 3`, `duplicate_window_days: 3`, approver roles ap_manager / finance_controller / treasury_director / cfo, FX `rates_units_per_eur` EUR 1.0, USD 1.0842, GBP 0.8473, INR 96.41 |
| P-11 | `bank_change` | always HELD; approver roles finance_controller / treasury_director / cfo; must differ from `callback_verified_by` |
| P-12 | `payments` | `daily_propose_limit_eur: 2000000` (Europe/Amsterdam day); release always HELD; `dual_approval_above_eur: 250000`; `approver_limits_eur`: ap_manager 50000, finance_controller 250000, treasury_director 1000000, cfo null (unlimited); `cooling_off_days: 5`, with finance_controller or above |
| P-13 | `approvals` | `expires_hours: 24`, single use, bound to a hash of the agent, tool, arguments and facts; state file in `runtime/` |
| P-14 | `integrity` | `pins_file: runtime/tool_pins.json`; fingerprint = name, description, input schema; screening is re-checked right before a release |

## Watch out for

- **Tool names must be the prefixed ones.** A typo means deny by default silently hides the tool, and other scenarios break.
- **Copy scope names exactly** from `clients.yaml`, colons included.
- **Quote regex patterns** in single quotes, so YAML doesn't change backslashes.
- `null` in YAML (e.g. the cfo limit) means unlimited. Treat it that way in code; don't read it as 0.
- Don't put secrets in `policy.yaml`; it's committed.
