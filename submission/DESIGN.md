# FinGate: design note

Arvenza MCP Gateway · `P2A-FINGATE` · work in progress (sections are filled in as each control lands)

---

## 1. Pipeline

Every `tools/call` goes through the checks in this order. Cheap, local checks come first; checks that need a backend lookup come last. The first failure refuses the call, and every decision (allow or block) writes one audit line.

```
agent (JWT) ──▶ ① token verified (JWTVerifier: signature, issuer, audience, expiry)  → HTTP 401
                ② identity: token_use must be "agent"                               → BLOCKED [identity]
                ③ ACL: the tool is in the policy map (deny by default)              → BLOCKED [acl]
                   and its one scope is in the token's scopes                        → BLOCKED [acl]
                ④ budget                                   (next)
                ⑤ input checks: SQL guard, later egress, taint, finance rules        (next)
                ⑥ call the backend
                ⑦ mask the result                          (next)
                ⑧ audit line
```

`tools/list` applies ② and ③ with **the same functions**, so an agent sees exactly the tools it can call: no more (a visible tool it can't call), no less (a hidden tool it can still call).

**Why this order**
- **Identity before ACL.** A person's token carries `approvals:decide` and no tool scopes, so the ACL alone would refuse it. But checking `token_use` first gives the right reason: people don't use tools, they decide through `/admin/approvals`.
- **ACL before everything else.** It costs one set lookup, needs no backend, and stops most misuse (a tricked agent asking for a tool outside its job) before any other rule runs.
- **Refuse before calling the backend.** A check after the call would come too late for a payment or a bank change.

---

## 2. Policy decisions

All rules live in `starter/gateway/policy.yaml`. The code only reads them, so a policy change is a reviewed config change, not a code change.

### 2.1 Identity (`identity.tool_callers: [agent]`)

| Token | Can call tools? | Why |
|:--|:--|:--|
| Agent (`token_use: agent`, client credentials) | yes, within its scopes | this is what the gateway is for |
| Person (`token_use: human`, password grant) | **no**: `tools/list` is empty, `tools/call` is `BLOCKED [identity]` | the token is valid for the same audience, but a person approves through `/admin/approvals` with their own token. If people could call tools too, an approver could release a payment without the approval trail. |
| No token claims | no | a missing identity is treated as nobody, never as everybody (fail closed) |

### 2.2 Scope map (`tools`)

One line per tool, **one scope per tool**, 21 tools from 5 backends. Scopes come from the identity provider (`data/idp/clients.yaml`); the gateway never trusts an agent's name, only its token's scopes.

| Scope | Tools |
|:--|:--|
| `erp:vendor:read` | `erp_search_vendors`, `erp_get_vendor` |
| `erp:po:read` | `erp_get_purchase_order` |
| `erp:invoice:read` | `erp_search_invoices` |
| `erp:invoice:write` | `erp_post_invoice` |
| `erp:vendor:write` | `erp_request_vendor_bank_change`, `erp_get_vendor_bank_change`, `erp_apply_vendor_bank_change` |
| `erp:sql:read` | `erp_run_sql` |
| `treasury:read` | `treasury_get_balances`, `treasury_list_due_invoices`, `treasury_get_payment_run` |
| `treasury:propose` | `treasury_propose_payment_run`, `treasury_cancel_payment_run` |
| `treasury:release` | `treasury_release_payment_run` |
| `intake:read` | `intake_list_messages`, `intake_read_message`, `intake_get_attachment_text`, `intake_search_messages` |
| `screening:check` | `screening_screen_party` |
| `comms:send` | `comms_send_email` |

**What each agent can use as a result**

| Agent | Tools | Notably cannot |
|:--|:--|:--|
| ap-capture-agent | 11: mailbox, vendor and PO reads, invoice search and **post**, screening, email | release payments, change bank details, run SQL |
| vendor-master-agent | 11: mailbox, vendor reads, **bank change** request/get/apply, screening, email | propose or release payments, post invoices |
| payment-run-agent | 10: invoice and vendor reads, all treasury tools, screening | change bank details, read the mailbox, send email |
| fpa-analyst-agent | 1: `erp_run_sql` | everything else |

**Choices I made**

1. **Deny by default.** A tool that isn't in the map is hidden from `tools/list` and refused in `tools/call` for every agent. If a backend adds a tool tomorrow, nobody gets it until someone adds it to the policy on purpose (fail closed). A check against the live backends confirmed the map covers all 21 tools they serve, with no extras.
2. **One scope per tool, no wildcards.** "Who can release payments?" is answered by one line. A wildcard like `treasury:*` would quietly hand new tools to existing agents.
3. **`erp_get_vendor_bank_change` needs `erp:vendor:write`, not a read scope.** A pending change request holds the *new* bank details and its call-back status. Only the vendor-master desk works with it. The AP agent has `erp:vendor:read` and has no reason to see unapproved bank details.
4. **`treasury_cancel_payment_run` shares `treasury:propose`.** Whoever may propose a run may withdraw it. Cancelling only frees invoices; it never moves money.
5. **Separation of duties comes from the scopes, not extra code.** The vendor-master agent has no `treasury:*` scope, and the payment agent has no `erp:vendor:write`. So the identity that can change where money goes can never send money, and the reverse (approval matrix, `segregation_of_duties`).

**Refusal messages** follow GATEWAY_SPEC section 3, e.g.
`BLOCKED [acl]: ap-capture-agent lacks scope treasury:release required for treasury_release_payment_run`.
They name the missing scope, so a person can act on them, and they contain no data from the request.

### 2.3 Budgets, SQL guard, masking

To be written when those controls land (tasks P-03 to P-05).

### 2.4 Three rules where I had to choose

To be completed (candidates: what counts as a near-duplicate, what an approval is bound to, what fails open or closed).

---

## 3. Prompt injection

To be written (Level 2).

## 4. Kong mapping

| My layer | Kong plugin | What Kong would not give me |
|:--|:--|:--|
| Token verification | AI MCP OAuth2 (or OpenID Connect / JWT) | |
| Identity (agents only) | ACL on a consumer group of agents | |
| Tool ACL by scope, in `tools/list` and `tools/call` | AI MCP Proxy with MCP tool ACLs | |
| *(rest to be completed)* | | |

## 5. Results

| Date | Level 1 | Level 2 | Level 3 | Notes |
|:--|:--|:--|:--|:--|
| 19 Dec, pass-through baseline | 60% | 7% | 0% | |
| 19 Dec, identity + scope ACL | 70% | | | L1-04 passes. Still failing: L1-05 (SQL guard), L1-07 (masking), L1-08 (budget) |

## 6. Before production

To be written.
