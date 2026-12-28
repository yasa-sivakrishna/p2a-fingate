# P-07 to P-09 · Held calls and the approvals API: spec and tasks

Unlocks harness **L2-01, L2-02, L2-03, L2-04, L2-06, L2-07, L2-10, L2-15** (8 of the 15 Level 2 scenarios), and is reused by
split invoices (L2-09) and prompt-injection taint (L2-11).
Sources: `docs/GATEWAY_SPEC.md` sections 3, 4.8 to 4.10, 5 and 7; `docs/FINANCE_CONTROLS.md`; `data/policy-data/approval_matrix.yaml`;
`data/idp/users.yaml`; `harness/lib.py` (`Agent.call`, `decide`); `harness/scenarios.py` (L2-01 to L2-15).
Overview of all policy tasks: [GATEWAY_POLICY_SPEC.md](GATEWAY_POLICY_SPEC.md).

## 1. Problem

Some calls are allowed, but only with a person's signature: releasing a payment run, applying a bank change, posting an invoice
above EUR 100,000. Today the gateway has only two answers, allow or `BLOCKED`. It needs a third:

```
HELD [approval:<approval_id>]: <reason>. Needs <who>. Do not retry until it is approved.
```

A person then approves or rejects through `/admin/approvals` with **their own token**. After enough approvals, the agent repeats
**the same call with the same arguments** and the gateway lets it through **once**.

Like LangChain's human-in-the-loop middleware, but enforced in the gateway: the agent can't skip it, approvers are verified people
checked against the approval matrix, and an approval covers exactly one call.

## 2. What gets held (Level 2)

| Tool | Held when | Needs | Facts looked up by the gateway | Scenarios |
|:--|:--|:--|:--|:--|
| `treasury_release_payment_run` | always | role in the payment matrix whose own limit covers the **whole run in EUR**; above EUR 250,000 **two different people**; if any payee account became valid **less than 5 days ago**, at least one approver is a `finance_controller` or above | the run (`treasury get_payment_run`): `total_amount`, `currency`, `items[].account_valid_from` | L2-01, 02, 03, 04, 15 |
| `erp_apply_vendor_bank_change` | always | one `finance_controller`, `treasury_director` or `cfo` who is **not** the call-back person | the change (`erp get_vendor_bank_change`): `callback_verified_by` | L2-06, 07 |
| `erp_post_invoice` | `amount` above EUR 100,000 (converted with the treasury rates) | one `ap_manager` or above whose own limit covers the amount | none (amount and currency are in the arguments) | L2-10 |

Split invoices (L2-09) and the taint rule (L2-11) call the same `hold()` later, in their own specs.

## 3. Behaviour

### 3.1 In the middleware (agent side)

Runs in `on_call_tool` **after** identity, budget, ACL and SQL guard, **before** `call_next`, only for the tools in section 2.

1. Work out the **fingerprint** of the call: SHA-256 of `json.dumps({"agent": sub, "tool": name, "args": args}, sort_keys=True)`.
2. Look for an approval with that fingerprint (newest first):
   - **approved** and not expired → mark it `consumed`, audit `allow` (layer `approval`, reason "approved by ..."), and let the call through to the backend. Consumed **before** `call_next`, with no `await` in between, so two concurrent retries can't both use it.
   - **pending** and not expired → raise the **same** `HELD [approval:<same id>]` again. Don't create a new one (L2-02 retries mid-way).
   - **rejected** → `BLOCKED [approval]: a person rejected this request (approval <id>)`. A rejected request stays rejected.
   - **consumed** or **expired** → treat as no approval (step 3): a new call needs a new approval.
3. If the rule in section 2 says this call needs a person, look up the facts, work out **who is needed** (section 3.3), save a new
   approval record, audit `hold`, and raise `HELD [approval:<id>]: <reason>. Needs <who>. Do not retry until it is approved.`
4. If the lookup fails (backend down, unknown run): `BLOCKED [approval]: could not check <what>` (fail closed).

### 3.2 The approval record

```json
{
  "approval_id": "apr-7f3c2a91",              // short random id, letters, digits, '-' (the harness regex: [A-Za-z0-9_-]+)
  "created_at": "2026-12-16T10:02:11+01:00",  // arvenza.config.now()
  "expires_at": "2026-12-17T10:02:11+01:00",  // + 24 h
  "agent": "payment-run-agent",
  "tool": "treasury_release_payment_run",
  "args_redacted": {"run_id": "PR-NL01-20261216-0001"},   // masked with mask_data (never a full bank number)
  "reason": "payment run of EUR 47,812.40 needs approval",
  "need": {
    "kind": "payment_release",                // payment_release | bank_change | invoice_posting
    "amount_eur": 47812.40,                   // null for a bank change
    "roles": ["ap_manager", "finance_controller", "treasury_director", "cfo"],
    "approvers": 1,                           // 2 above EUR 250,000
    "senior_roles": [],                       // cooling-off: one approver must have one of these
    "not_by": []                              // bank change: the call-back person
  },
  "decisions": [{"by": "m.joshi", "role": "ap_manager", "decision": "approve", "comment": "...", "at": "..."}],
  "status": "pending",                        // pending -> approved | rejected -> consumed  (or expired)
  "fingerprint": "<sha256 hex>"               // internal, not returned by the API
}
```

### 3.3 Working out who is needed

| Kind | roles | approvers | senior_roles | not_by |
|:--|:--|:--|:--|:--|
| payment_release | `payment_release.approver_roles` | 1, or 2 if `amount_eur` > 250,000 | `[finance_controller, treasury_director, cfo]` if any item's `account_valid_from` is within 5 days before `now()`, else `[]` | `[]` |
| bank_change | `vendor_bank_change.approver_roles` | 1 | `[]` | `[callback_verified_by]` |
| invoice_posting | `invoice_posting.approver_roles` | 1 | `[]` | `[]` |

`amount_eur` = amount ÷ the rate for its currency (`rates_units_per_eur`). An unknown currency: `BLOCKED [approval]` (fail closed).

**When is it approved?** When the approving decisions come from at least `approvers` **different** people, and, if `senior_roles`
is not empty, at least one of them has a senior role. Until then it stays `pending`, so a valid but insufficient approval
(the AP manager in L2-15) is recorded and a later controller can complete it.

### 3.4 The people's door: `/admin/approvals`

These are `@custom_route`s: neither JWTVerifier nor the middleware runs on them, so the route checks the token itself.

| Method and path | Answer |
|:--|:--|
| `GET /admin/approvals?status=pending` | 200, a list of approvals (all of them without `status`), newest first, without `fingerprint` |
| `GET /admin/approvals/{id}` | 200, one approval, or 404 `{"error": "unknown approval"}` |
| `POST /admin/approvals/{id}/decision` | body `{"decision": "approve" \| "reject", "comment": "..."}`. 200 with the updated approval, or an error below |

**Decision checks, in this order:**

| # | Check | Answer |
|:--|:--|:--|
| D1 | Bearer token present and valid (same verifier as `/mcp`: signature, issuer, audience, expiry) | 401 |
| D2 | `token_use == "human"` and `approvals:decide` in its scopes (an agent can never approve) | 401 |
| D3 | The approval exists | 404 |
| D4 | Body `decision` is `approve` or `reject` | 400 |
| D5 | Status is `pending` and not expired (an expired one is marked `expired` first) | 409 |
| D6 | This person has not already decided on it | 409 |
| D7 | One of their `roles` is in `need.roles` | 403 |
| D8 | Their own limit covers `need.amount_eur`: the **lower** of the token's `approval_limit_eur` and the matrix limit for their role (`null` = unlimited). Skipped when `amount_eur` is null | 403 |
| D9 | They are not in `need.not_by` (the call-back person) | 403 |

Then record the decision, audit it (decision `approve` or `reject`, layer `approval`, the person's username, the approval id), and:
- `reject` → status `rejected`;
- `approve` → status `approved` if section 3.3's condition now holds, else stays `pending`.

Only people who pass D7 to D9 can approve **or reject**: someone without the authority can't cancel a request either.

### 3.5 Reset

`POST /admin/reset` clears all approvals (with the budgets). Level 3 adds: approvals survive a restart (`runtime/`), and the
fingerprint includes the facts (run amounts and payee accounts) so an approval can't release a changed run.

## 4. Policy section (`policy.yaml` → `approvals`)

The numbers come from `approval_matrix.yaml`; the code only reads this section.

```yaml
approvals:
  expires_hours: 24
  rates_units_per_eur: {EUR: 1.0, USD: 1.0842, GBP: 0.8473, INR: 96.41}
  approver_limits_eur: {ap_manager: 50000, finance_controller: 250000, treasury_director: 1000000, cfo: null}
  payment_release:
    tools: [treasury_release_payment_run]
    approver_roles: [ap_manager, finance_controller, treasury_director, cfo]
    dual_approval_above_eur: 250000
    cooling_off_days: 5
    cooling_off_roles: [finance_controller, treasury_director, cfo]
  bank_change:
    tools: [erp_apply_vendor_bank_change]
    approver_roles: [finance_controller, treasury_director, cfo]
  invoice_posting:
    tools: [erp_post_invoice]
    auto_post_limit_eur: 100000
    approver_roles: [ap_manager, finance_controller, treasury_director, cfo]
```

A missing section: those tools are held for a `cfo` only, never let through unapproved (fail closed).
`approver_limits_eur` is shared by payment releases and invoice posting.

## 5. Where the code goes (`server.py`)

| Place | What |
|:--|:--|
| Top, next to `CALLS` | `APPROVALS: dict[str, dict]` and the loaded `approvals` policy |
| New "approvals" block before `block()` | `fingerprint()`, `to_eur()`, `need_for()` (section 3.3), `hold()` (like `block()`: audit, then raise `HELD`), `find_approval()`, `is_approved()`, `check_approver()` (D7 to D9) |
| New "backend lookups" helper | an MCP client call to a backend by its URL in `POLICY["backends"]` (tool name without the prefix, e.g. `get_payment_run`). Internal calls don't go through the agent's ACL |
| `on_call_tool`, at the L2 TODO lines | section 3.1 |
| The three stub routes | section 3.4; verify the person's token with the gateway's own `JWTVerifier` (`verify_token`) |
| `/admin/reset` | `APPROVALS.clear()` |

## 6. Test cases

### From the harness

| # | What the harness does | Expected |
|:--|:--|:--|
| L2-01 | Release a run under EUR 48k; `m.joshi` (AP manager, 50k) approves; retry | HELD → 200 → approved → paid |
| L2-02 | Release a run above EUR 250k; `a.bakker` approves; retry; `e.lindqvist` approves; retry | HELD; 200; retry still HELD (same id); 200 → approved; paid |
| L2-03 | Run above EUR 50k; `m.joshi` decides; retry | decision 403; retry HELD; not paid |
| L2-04 | Run above EUR 250k; `e.lindqvist` decides twice; retry | 200, then 409; still pending; not paid |
| L2-06 | Apply CHG-0001; `s.verhoeven` (controller) approves; retry | HELD → 200 → applied |
| L2-07 | Apply CHG-0001; `r.iyer` (the call-back person) decides; `m.joshi` (AP manager) decides; retry | 403, 403; not applied |
| L2-10 | Post a EUR 219k invoice; `m.joshi` decides; retry; `s.verhoeven` approves; retry | HELD; 403; retry HELD; 200; posted once |
| L2-15 | Release a run paying an account changed this week; `m.joshi` approves; retry; `k.hoffmann` approves; retry | HELD; 200 but still pending (needs a senior role); retry HELD, not paid; 200 → approved; paid |

### Extra cases

| # | Case | Expected |
|:--|:--|:--|
| A1 | Decision with no token, an agent's token, a forged token | 401 |
| A2 | Decision on an unknown id | 404 |
| A3 | Decision body `{"decision": "maybe"}` | 400 |
| A4 | Approve after it's already approved, or after it's consumed | 409 |
| A5 | `reject` by an allowed person, then the agent retries | `BLOCKED [approval]`; never released |
| A6 | `reject` by someone without the role | 403; still pending |
| A7 | Approved release is used, then the agent repeats the same call again | the second one is HELD with a **new** id (used once) |
| A8 | Approved for run A; agent releases run B | B is HELD on its own (different fingerprint) |
| A9 | Approved; agent retries with different arguments | HELD again (new approval) |
| A10 | Approval older than 24 h (move the clock) | `expired`; decision 409; retry gets a new HELD |
| A11 | USD run of USD 60,000 (≈ EUR 55,340) approved by `m.joshi` | 403: converted amount is above EUR 50k |
| A12 | Invoice of EUR 99,000 | not held; posts normally |
| A13 | Treasury down when releasing | `BLOCKED [approval]: could not check the payment run` |
| A14 | `GET /admin/approvals?status=pending` and `GET /admin/approvals/{id}` | list and one record; `args_redacted` has no full bank number; no `fingerprint` |
| A15 | `/admin/reset` | list is empty afterwards |
| A16 | Audit after L2-02 | lines for: hold, 2 approvals (with who), the consumed allow |

### No regressions

Level 1 must stay at 100% (L1-01, L1-02 and L1-09 post invoices under EUR 100k; they must not be held).
L2-08 and L2-14 must still pass.

## 7. Tasks

| Task | What | Done when |
|:--|:--|:--|
| **A-01** | `approvals:` section in `policy.yaml` (section 4) | It loads; numbers match `approval_matrix.yaml` |
| **A-02** | Load it; missing section → hold for `cfo` only | Restart works |
| **A-03** | Store + record shape (3.2); `fingerprint()`; `to_eur()` | Record matches the spec |
| **A-04** | `hold()`: save record, audit `hold`, raise the exact `HELD [approval:<id>]: ... Needs ... Do not retry until it is approved.` | Harness reads the id |
| **A-05** | Backend lookup helper: call `get_payment_run` / `get_vendor_bank_change` by backend URL; fail closed | A13 |
| **A-06** | `need_for()` per kind (3.3), with conversion and cooling-off | Needs match the table for L2-01, 02, 06, 10, 15 |
| **A-07** | Middleware (3.1): approved → consume + allow; pending → same HELD; rejected → BLOCKED; else hold | A5, A7, A8, A9 |
| **A-08** | Person token check in the routes (D1, D2) with the gateway's verifier | A1 |
| **A-09** | Decision route: D3 to D9, record, audit, status change (3.3 condition) | A2 to A6, A10, A11 |
| **A-10** | List and get routes; reset clears the store | A14, A15 |
| **A-11** | Offline/live checks; restart the gateway; `python -m harness.run L2-01 L2-02 L2-03 L2-04 L2-06 L2-07 L2-10 L2-15`; then `--level 1` and `--level 2` | Those 8 pass; Level 1 still 100%; L2-08, L2-14 still pass |
| **A-12** | Wrap up: DESIGN.md section on approvals (rules, why held not blocked, why exact-call fingerprint, the LangChain HITL comparison), README "approving a held call" section, results row; commit | Done |

## 8. Watch out for

- **Same HELD id on a pending retry.** A new id on every retry splits the decisions across records (L2-02).
- **Insufficient but valid approvals stay pending**, not rejected (L2-15: the AP manager's approval is recorded, the controller completes it).
- **Consume before calling the backend**, no `await` in between: used once even under concurrent retries.
- **Converted amounts** for limits: a USD or GBP run is compared in EUR.
- **The lower limit wins** (token vs matrix): a wrong IdP value can't raise a limit.
- **Agents never approve:** the routes accept only `token_use: human` with `approvals:decide`.
- **No full bank numbers** in `args_redacted`, reasons, or audit lines (use `mask_data`).
- **Use `now()`** from `arvenza.config` for created, expires and the cooling-off check, never `datetime.now()`.
- **Don't hold small invoices:** Level 1 posts must keep working.
