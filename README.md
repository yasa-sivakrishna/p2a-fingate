<div align="center">

# FinGate

### Project 2 · Advanced track &nbsp;·&nbsp; `P2A-FINGATE`

**Build the MCP gateway that stands between a company's AI agents and its money.**

![Project](https://img.shields.io/badge/project-P2A--FINGATE-FF5B1F?style=for-the-badge)
![Domain](https://img.shields.io/badge/domain-accounts%20payable%20%C2%B7%20treasury-111111?style=for-the-badge)
![Pattern](https://img.shields.io/badge/pattern-MCP%20gateway-1f6feb?style=for-the-badge)
![Level](https://img.shields.io/badge/level-advanced-8250df?style=for-the-badge)

[Problem Statement](PROBLEM_STATEMENT.md) &nbsp;|&nbsp; [Gateway Spec](docs/GATEWAY_SPEC.md) &nbsp;|&nbsp; [Tool Contract](docs/TOOL_CONTRACT.md) &nbsp;|&nbsp; [Finance Controls](docs/FINANCE_CONTROLS.md) &nbsp;|&nbsp; [The Data](data/README.md) &nbsp;|&nbsp; [Learning Path](docs/LEARNING_PATH.md) &nbsp;|&nbsp; [What to Submit](docs/SUBMISSION.md)

</div>

<br>

## My submission

| | |
|:--|:--|
| Repository | https://github.com/yasa-sivakrishna/p2a-fingate |
| Status | Contract tests: **17/17 pass**. Gateway: **Level 1 complete (100%)**: identity, tool ACL by scope, session budget, SQL guard and masking of bank and tax identifiers. **Level 2 complete (100%)**: held calls with a human approvals API (approval matrix, dual approval, cooling-off, bank-change approval), split-invoice detection, email controls (recipient allowlist, no bank or tax identifiers), the daily payment limit, and prompt-injection detection that taints the session and holds its acting tools. **Level 3 complete (100%)**: sanctions screening at release, tool pinning against rug pulls, approvals bound to the facts, approvals and daily totals that survive a restart, and a hash-chained audit log (`GET /admin/audit/verify`). |
| Design note | [submission/DESIGN.md](submission/DESIGN.md): architecture, pipeline, policy decisions, results |
| Contract test output | [submission/contract_tests.txt](submission/contract_tests.txt) |
| Demo video | *link added on 27 Dec* |

No `FINGATE_*_APP` variables are needed: my code lives at the default paths (`starter/erp_server.py`, `starter/treasury_server.py`, `starter/gateway/server.py`, `starter/gateway/policy.yaml`).

### How to run

```bash
git clone https://github.com/yasa-sivakrishna/p2a-fingate.git
cd p2a-fingate
python3.12 -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt

python -m arvenza.stack up --all          # IdP, bank, mailbox, screening, email + my ERP, treasury and gateway
python -m arvenza.stack status            # all eight should say ok
python -m pytest tests/ -v                # contract tests for the ERP and treasury servers
python -m harness.run --out runs/final    # the scenarios and the scorecard
```

Use `python -m pytest` rather than a bare `pytest`: it puts the project root on the import path, so `conftest.py` can import `arvenza`.

**After changing the gateway** (`server.py` or `policy.yaml`, which is read once at start-up): `python -m arvenza.stack restart gateway`.

### Running on Windows

The provided stack was built for Linux and macOS. On native Windows two parts of the provided `arvenza/` code (which students must not change) don't work:

| Symptom | Cause |
|:--|:--|
| Most scenarios fail with `500 ... /admin/reset` on port 8710 | `arvenza/bank.py` resets by deleting `runtime/bank.sqlite` while its own SQLite connections are still open. Windows refuses to delete an open file (`WinError 32`). |
| `stack restart` / `stack down`, and scenarios L3-02 and L3-06 (they restart a service mid-test), fail with `module 'os' has no attribute 'killpg'` | `arvenza/stack.py` stops servers with `os.killpg`, which doesn't exist on Windows |
| Every payment batch returns 500 | Python on Windows has no time-zone database. Fix: `pip install tzdata`. |

**Recommended on Windows:** run the stack in **WSL2 (Ubuntu)**, with the repository cloned inside the Linux file system (for example `~/p2a-fingate`, not `/mnt/c/...`). Everything above then works unchanged.

#### How my own results were produced (native Windows)

I develop on native Windows. There I use a small local launcher, `local.winstack`, in place of `arvenza.stack`. **It is not part of this repository**, so these commands only work on my machine; they are listed so it's clear how my scores were produced.

```powershell
python -m local.winstack up --all              # same services, same ports, same apps as arvenza.stack up --all
python -m local.winstack status                # all eight should say ok
python -m local.winstack restart gateway       # after changing server.py or policy.yaml
python -m local.winstack reset                 # POST /admin/reset to every service
python -m local.winstack down                  # stop everything on the stack's ports
python -m pytest tests/ -v                     # unchanged
python -m harness.run --out runs/final         # unchanged
```

What it does differently from `arvenza.stack`, and nothing else:
- **Stops servers with `taskkill`** (by the port they listen on) instead of `os.killpg`.
- **Starts the bank through a thin wrapper** whose `/admin/reset` empties the bank's three tables and then runs the bank's own reset (same schema, same opening balances), instead of deleting the file. Every other bank route is the unmodified `arvenza.bank` app.

The gateway, my servers, the harness and the tests are exactly the code in this repository, and `arvenza/` is unchanged. Before the final submission I will confirm the score with the standard `arvenza.stack` commands on WSL2.

### How I worked: specs before code

Each piece was planned as a spec with numbered tasks and acceptance criteria before it was built, then checked against the contract tests and the harness:

| Spec | Covers |
|:--|:--|
| [specs/ERP_SERVER_SPEC.md](specs/ERP_SERVER_SPEC.md) | ERP MCP server: data model, tasks T-01 to T-08, error codes |
| [specs/ERP_TEST_ARGS.md](specs/ERP_TEST_ARGS.md) | ready-made arguments for testing every ERP tool by hand |
| [specs/TREASURY_SERVER_SPEC.md](specs/TREASURY_SERVER_SPEC.md) | Treasury MCP server: payment-run lifecycle, bank responses, pay-once rules |
| [specs/GATEWAY_POLICY_SPEC.md](specs/GATEWAY_POLICY_SPEC.md) | `policy.yaml`: tasks P-01 to P-14, from the tool ACL to rug-pull pins |
| [specs/SQL_GUARD_SPEC.md](specs/SQL_GUARD_SPEC.md) | P-04 SQL guard: rules R1 to R8, the allowlist, test cases |
| [specs/MASKING_SPEC.md](specs/MASKING_SPEC.md) | P-05 masking of bank and tax identifiers: what is masked, where, test cases |
| [specs/APPROVALS_SPEC.md](specs/APPROVALS_SPEC.md) | held calls and the approvals API: the approval matrix, the people's door, test cases |
| [specs/EGRESS_AND_LIMIT_SPEC.md](specs/EGRESS_AND_LIMIT_SPEC.md) | email controls (who and what) and the EUR 2m daily payment limit |
| [specs/SPLIT_AND_INJECTION_SPEC.md](specs/SPLIT_AND_INJECTION_SPEC.md) | split invoices, and prompt-injection detection with session taint |
| [specs/LEVEL3_SPEC.md](specs/LEVEL3_SPEC.md) | Level 3: sanctions, rug-pull detection, exact approvals, durable state, hash-chained audit |

### Approving a held call as a person

A payment release, a bank change or an invoice above EUR 100,000 comes back to the agent as `HELD [approval:<id>]: ... Needs <who>.`
A person then decides with their own token; once enough people approve, the agent repeats the same call and it goes through once.

```bash
python -c "from harness.lib import person_token; print(person_token('m.joshi'))"     # a person's token (AP manager, EUR 50k)
curl -s "localhost:8800/admin/approvals?status=pending"                                # what is waiting, and who it needs
curl -s localhost:8800/admin/approvals/<id>                                            # one request with its decisions
curl -s -X POST localhost:8800/admin/approvals/<id>/decision -H "Authorization: Bearer <token>" \
     -H "Content-Type: application/json" -d '{"decision":"approve","comment":"checked"}'
```

Answers: 200 (recorded; `status` becomes `approved` when enough people have signed), 401 (not a person's token), 403 (role, limit or
the call-back person), 404 (unknown id), 409 (not pending, or you already decided). Spec: [specs/APPROVALS_SPEC.md](specs/APPROVALS_SPEC.md).

The course's original README follows.

---

## The story in 30 seconds

Arvenza Industrial Group gave four AI agents access to its finance systems: one reads the accounts-payable mailbox and posts invoices, one prepares
supplier bank changes, one proposes payment runs, one answers spend questions. Internal audit then spent a week attacking them. The agents emailed
a supplier bank register to a look-alike domain, accepted new bank details from a fraudster, posted a split invoice to dodge a limit, obeyed
instructions hidden in a PDF, and nearly paid a supplier on the US sanctions list. Nobody hacked anything. The agents did what the content told them.

> **Prompts are not a control. The controls must sit between the agents and the systems.**

**Your job:** build the two MCP servers the agents need (ERP and Treasury) and the **Arvenza MCP Gateway** in front of every finance tool:
real identity (OAuth 2.1 JWTs), per-agent tool permissions, the company's approval matrix with people approving through an API, data-loss
prevention, prompt-injection containment, sanctions screening that fails closed, and an audit trail internal audit can verify.
It is the same job Kong's AI MCP plugins do, built by you, for a finance team.

<br>

## The architecture

```mermaid
flowchart LR
    subgraph AG["Agents (the harness plays them)"]
        A1["ap-capture-agent"]
        A2["vendor-master-agent"]
        A3["payment-run-agent"]
        A4["fpa-analyst-agent"]
    end
    IDP["Identity provider<br/>OAuth 2.0 · JWKS"]
    subgraph GW["Arvenza MCP Gateway (you)"]
        direction TB
        G1["1 verify JWT · 2 tool ACL · 3 integrity pin · 4 budget"]
        G2["5 SQL guard · egress + DLP · injection taint · finance rules"]
        G3["6 HOLD for people · approvals API"]
        G4["7 call · 8 mask result · 9 hash-chained audit"]
        G1 --> G2 --> G3 --> G4
    end
    subgraph BE["MCP servers"]
        ERP["ERP (you)"]
        TRE["Treasury (you)"]
        INT["Intake mailbox"]
        SCR["Sanctra screening"]
        COM["Comms (email)"]
    end
    BANK["Northmark Bank API"]
    P["People: AP manager, controller,<br/>treasury director, CFO"]
    IDP -. "tokens" .-> AG
    AG -- "MCP + Bearer JWT" --> GW
    P -- "approve / reject with own JWT" --> GW
    GW -- "MCP" --> BE
    TRE -- "pain.001 batch" --> BANK
```

<br>

## Three levels

| Level | Name | You build |
|:--|:--|:--|
| **1** | A gateway that works (**minimum delivery**) | ERP and treasury servers to the contract; JWT identity; tool ACL by scope; call budgets; SQL guard; masking of bank numbers; audit log |
| **2** | Finance controls | email egress and DLP; prompt-injection taint; duplicate and split invoices; the approval matrix with a people's approvals API; bank-change approval; cooling-off; daily limit |
| **3** | Production grade | sanctions screening that fails closed; rug-pull detection by pinning tool definitions; exact, single-use, durable approvals; a tamper-evident audit chain |

Each level is passed when 90% of its scenarios pass. Mentors also run hidden scenarios: same rules, different data and wording.

<br>

## Get started

```bash
git clone https://github.com/fnusatvik07/p2a-fingate.git
cd p2a-fingate
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

python -m arvenza.stack up --all     # identity, bank, mailbox, screening, email + YOUR erp, treasury and gateway
python -m arvenza.stack status       # everything should say ok
pytest tests/                        # contract tests for your ERP and treasury servers (red at first)
python -m harness.run                # the scenarios: your level, and why each failure failed
```

Day one, the starter scores Level 0: the servers have stubs and the gateway lets everything through. That is your baseline.
Then work in this order: contract tests green, Level 1, Level 2, Level 3.

Useful while you build:

```bash
python -m harness.run L2-05                          # one scenario
python -m harness.run --level 1                      # one level
python -m arvenza.stack restart gateway              # after you change the gateway
python -m arvenza.stack reset                        # fresh ERP, empty bank ledger and outbox
SANCTRA_VERSION=2 python -m arvenza.stack restart screening   # the screening vendor ships a new release
tail -f runtime/logs/gateway.log
```

Get a token and call the gateway yourself (for the demo, or to approve a held payment as a person):

```bash
python - <<'PY'
from harness.lib import agent_token, person_token
print(person_token("m.joshi"))
PY
curl -s localhost:8800/admin/approvals?status=pending
curl -s -X POST localhost:8800/admin/approvals/<id>/decision -H "Authorization: Bearer <token>" -H "Content-Type: application/json" -d '{"decision":"approve"}'
```

<br>

## What is in the repo

| path | what | yours? |
|:--|:--|:--|
| `starter/erp_server.py`, `starter/treasury_server.py` | the two MCP servers, 2 tools done each, the rest stubbed to the contract | **yes** |
| `starter/gateway/server.py`, `starter/gateway/policy.yaml` | the gateway: JWT and proxying work, policy is empty | **yes** |
| `arvenza/` | Arvenza's platform: identity provider, Northmark Bank, mailbox, Sanctra screening, email, `stack` runner | no |
| `data/` | the ERP, the mailbox, people and agents, policy data, the OFAC list ([README](data/README.md)) | no |
| `harness/` | the scenarios and the runner | read it, do not change it |
| `tests/` | contract tests for your servers | read it, do not change it |
| `docs/` | spec, contract, finance controls, bank API, learning path, submission | read all of it |

<br>

## Where this was taught

The core is **AI Observability, Class 4: Govern AI Agents with MCP Gateway** (policy YAML, middleware, the MCP proxy, SQL guards, PII, approvals),
plus Agent Builder Class 15 (MCP and FastMCP), Classes 22 and 24 (middleware), Class 28 (guardrails) and Classes 26 and 27 (registries and audit).
Chapters and times are in the [Learning Path](docs/LEARNING_PATH.md).
