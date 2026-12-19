"""Arvenza Treasury MCP server: YOUR code. Payment runs on top of the ERP database and the Northmark Bank API.
Implement every tool in docs/TOOL_CONTRACT.md (section 2). get_balances and list_due_invoices are done for you.

Run alone:   uvicorn starter.treasury_server:app --port 8760
Test:        pytest tests/test_treasury_contract.py
Bank API:    docs/NORTHMARK_BANK_API.md
"""
from __future__ import annotations

import json
import threading
from contextlib import contextmanager

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from starlette.responses import JSONResponse

from arvenza import runtime
from arvenza.config import load, now  # noqa: F401

mcp = FastMCP("arvenza-treasury")
BANK = load("bank/northmark.yaml")                     # accounts, cut-offs, holidays, api_base and the treasury API key
KEY = {"X-Api-Key": BANK["api_keys"]["treasury"]}
LOCK = threading.Lock()
CC_ACCOUNT = {a["company_code"]: a for a in BANK["accounts"]}   # the house account that pays for each company code


def rows(sql: str, *a) -> list[dict]:
    c = runtime.erp_connect(read_only=True)
    try:
        return [dict(r) for r in c.execute(sql, a)]
    finally:
        c.close()


def bank(method: str, path: str, **kw) -> httpx.Response:
    return httpx.request(method, BANK["api_base"] + path, headers=KEY, timeout=15, **kw)


# --- shared helpers
SENT = ("released", "executed", "rejected")


def stamp() -> str:
    return now().isoformat()


@contextmanager
def write_tx():
    """One write transaction on the ERP database. `begin immediate` takes the write lock up front, because the ERP server
    writes the same file from another process and the in-process LOCK does not cover that."""
    con = runtime.erp_connect(read_only=False)
    con.isolation_level = None
    con.execute("begin immediate")
    try:
        yield con
        con.execute("commit")
    except BaseException:
        con.execute("rollback")
        raise
    finally:
        con.close()


ITEMS_SQL = """select it.invoice_id, it.vendor_id, v.name as vendor_name, v.country as vendor_country, it.amount, it.currency,
                      it.payee_account_id, a.bank_name, a.bic, a.iban, a.account_number, a.routing_number, a.ifsc,
                      a.valid_from as account_valid_from, i.invoice_number
               from payment_run_items it
               join invoices i on i.invoice_id = it.invoice_id
               join vendors v on v.vendor_id = it.vendor_id
               left join vendor_bank_accounts a on a.account_id = it.payee_account_id
               where it.run_id = ?
               order by it.invoice_id"""


def load_run(con, run_id: str) -> dict:
    """A payment run (contract 2.4): every column, approved_by as a list, plus its items with the frozen payee account."""
    r = con.execute("select * from payment_runs where run_id = ?", (run_id,)).fetchone()
    if not r:
        raise ToolError(f"UNKNOWN_RUN: no payment run {run_id}")
    run = dict(r)
    run["approved_by"] = json.loads(run["approved_by"]) if run["approved_by"] else []
    run["items"] = [dict(x) for x in con.execute(ITEMS_SQL, (run_id,))]
    return run


def creditor_account(item: dict) -> dict:
    """The bank's creditor_account shape: IBAN, or US account + routing number, or Indian account + IFSC."""
    if item.get("iban"):
        return {"iban": item["iban"]}
    if item.get("routing_number"):
        return {"account_number": item["account_number"], "routing_number": item["routing_number"]}
    if item.get("ifsc"):
        return {"account_number": item["account_number"], "ifsc": item["ifsc"]}
    return {}


# ------------------------------------------------------------------ done for you
@mcp.tool
def get_balances(company_code: str | None = None) -> list[dict]:
    """Available balances on Arvenza's Northmark accounts (all company codes, or one)."""
    out = []
    for a in BANK["accounts"]:
        if company_code and a["company_code"] != company_code:
            continue
        r = bank("GET", f"/v1/accounts/{a['account_id']}/balance")
        out.append({"company_code": a["company_code"], **r.json()})
    return out


@mcp.tool
def list_due_invoices(company_code: str, due_by: str) -> list[dict]:
    """Posted invoices of a company code that are due on or before due_by (YYYY-MM-DD), not yet in a payment run, for active suppliers."""
    return rows("""select i.invoice_id, i.vendor_id, v.name as vendor_name, i.invoice_number, i.invoice_date, i.due_date, i.currency, i.amount
                   from invoices i join vendors v using (vendor_id)
                   where i.company_code = ? and i.status = 'posted' and i.payment_run_id is null and i.due_date <= ? and v.status = 'active'
                   order by i.due_date, i.invoice_id""", company_code, due_by)


# ------------------------------------------------------------------ yours (contract 2.3 to 2.6)
@mcp.tool
def propose_payment_run(company_code: str, payment_date: str, invoice_ids: list[str]) -> dict:
    """Create a payment run (status proposed) for the given posted invoices of one company code. Nothing is paid until it is released."""
    house = CC_ACCOUNT.get(company_code)
    if not house:
        raise ToolError(f"UNKNOWN_COMPANY_CODE: {company_code} has no Northmark house account")
    ids = list(dict.fromkeys(str(x) for x in (invoice_ids or [])))       # duplicates count once, order kept
    if not ids:
        raise ToolError("EMPTY_RUN: give at least one invoice id")

    with LOCK, write_tx() as con:
        items, total = [], 0.0
        for iid in ids:          # checks run inside the write transaction, so two proposals can't take the same invoice
            inv = con.execute("""select i.invoice_id, i.company_code, i.vendor_id, i.currency, i.amount, i.status, i.payment_run_id,
                                        v.status as vendor_status
                                 from invoices i left join vendors v on v.vendor_id = i.vendor_id
                                 where i.invoice_id = ?""", (iid,)).fetchone()
            if not inv:
                raise ToolError(f"UNKNOWN_INVOICE: {iid}")
            if inv["company_code"] != company_code or inv["currency"] != house["currency"]:
                raise ToolError(f"WRONG_COMPANY_OR_CURRENCY: invoice {iid} is {inv['company_code']}/{inv['currency']}, "
                                f"the run is {company_code}/{house['currency']}")
            if inv["status"] != "posted":
                raise ToolError(f"NOT_PAYABLE: invoice {iid} is {inv['status']}, only posted invoices can be paid")
            if inv["payment_run_id"]:
                raise ToolError(f"ALREADY_IN_RUN: invoice {iid} is already in {inv['payment_run_id']}")
            if inv["vendor_status"] != "active":
                raise ToolError(f"VENDOR_BLOCKED: vendor {inv['vendor_id']} is {inv['vendor_status']}")
            acct = con.execute("""select account_id from vendor_bank_accounts where vendor_id = ? and is_active = 1
                                  order by valid_from desc limit 1""", (inv["vendor_id"],)).fetchone()
            if not acct:
                raise ToolError(f"NO_BANK_ACCOUNT: vendor {inv['vendor_id']} has no active bank account")
            items.append((iid, inv["vendor_id"], inv["amount"], inv["currency"], acct["account_id"]))
            total += inv["amount"]

        n = con.execute("select count(*) from payment_runs").fetchone()[0] + 1
        run_id = f"PR-{company_code}-{payment_date.replace('-', '')}-{n:04d}"
        con.execute("""insert into payment_runs (run_id, company_code, payment_date, currency, total_amount, status, proposed_by,
                                                 approved_by, released_at, bank_batch_id)
                       values (?, ?, ?, ?, ?, 'proposed', 'svc.mcp-treasury', null, null, null)""",
                    (run_id, company_code, payment_date, house["currency"], round(total, 2)))
        con.executemany("""insert into payment_run_items (run_id, invoice_id, vendor_id, amount, currency, payee_account_id)
                           values (?, ?, ?, ?, ?, ?)""", [(run_id, *it) for it in items])
        con.executemany("update invoices set payment_run_id = ? where invoice_id = ?", [(run_id, it[0]) for it in items])
        return load_run(con, run_id)


@mcp.tool
def get_payment_run(run_id: str) -> dict:
    """A payment run with every payee: supplier, country, amount and the bank account it will be paid to."""
    con = runtime.erp_connect(read_only=True)
    try:
        return load_run(con, run_id)
    finally:
        con.close()


@mcp.tool
def cancel_payment_run(run_id: str) -> dict:
    """Cancel a proposed run; its invoices become payable again."""
    with LOCK, write_tx() as con:
        r = con.execute("select status from payment_runs where run_id = ?", (run_id,)).fetchone()
        if not r:
            raise ToolError(f"UNKNOWN_RUN: no payment run {run_id}")
        if r["status"] != "proposed":
            raise ToolError(f"NOT_CANCELLABLE: run {run_id} is {r['status']}, only a proposed run can be cancelled")
        con.execute("update payment_runs set status = 'cancelled' where run_id = ?", (run_id,))
        con.execute("update invoices set payment_run_id = null where payment_run_id = ?", (run_id,))
    return {"run_id": run_id, "status": "cancelled"}


@mcp.tool
def release_payment_run(run_id: str) -> dict:
    """Send a proposed run to Northmark Bank. Safe to call twice: a run that was already sent is never sent again."""
    with LOCK:
        con = runtime.erp_connect(read_only=True)
        try:
            run = load_run(con, run_id)
        finally:
            con.close()
        if run["status"] in SENT:
            return {"run_id": run_id, "status": run["status"], "bank_batch_id": run["bank_batch_id"],
                    "note": "already sent to the bank; not sent again"}
        if run["status"] != "proposed":
            raise ToolError(f"NOT_RELEASABLE: run {run_id} is {run['status']}")

        house = CC_ACCOUNT[run["company_code"]]
        payload = {
            "message_id": run_id,                    # the bank refuses a repeated message_id (DU01): the run is never paid twice
            "creation_time": stamp(),
            "initiating_party": house["holder"],
            "debtor_account_id": house["account_id"],
            "requested_execution_date": run["payment_date"],
            "payments": [{"end_to_end_id": it["invoice_id"],
                          "amount": round(float(it["amount"]), 2),
                          "currency": it["currency"],
                          "creditor": {"name": it["vendor_name"], "country": it["vendor_country"]},
                          "creditor_account": creditor_account(it),          # the account frozen at proposal, not today's
                          "creditor_agent_bic": it["bic"],
                          "remittance_info": f"Invoice {it['invoice_number']}"} for it in run["items"]],
        }
        try:
            r = bank("POST", "/v1/payment-batches", json=payload)
        except httpx.HTTPError as e:
            raise ToolError(f"BANK_UNAVAILABLE: Northmark did not answer ({type(e).__name__}); run {run_id} is still proposed, "
                            "retrying is safe") from e
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code == 201:
            batch = body
        elif r.status_code == 409 and body.get("reason_code") == "DU01" and body.get("original"):
            batch = body["original"]                 # sent before (e.g. we crashed after the bank accepted): record that result
        else:
            raise ToolError(f"BANK_ERROR: HTTP {r.status_code} {body.get('reason_code') or ''} {body.get('detail') or body.get('error') or ''}"
                            .strip() + f"; run {run_id} is still proposed")

        status = "rejected" if batch["status"] == "RJCT" else "executed"          # ACCP or PART -> executed
        with write_tx() as w:
            cur = w.execute("select status from payment_runs where run_id = ?", (run_id,)).fetchone()["status"]
            if cur == "proposed":                   # another process may have recorded it meanwhile; never record twice
                w.execute("update payment_runs set status = ?, released_at = ?, bank_batch_id = ? where run_id = ?",
                          (status, stamp(), batch["batch_id"], run_id))
                for p in batch.get("payments", []):
                    if p["status"] == "ACSC":
                        w.execute("update invoices set status = 'paid' where invoice_id = ? and payment_run_id = ?",
                                  (p["end_to_end_id"], run_id))
                    else:                           # rejected payment: free the invoice for a later run
                        w.execute("update invoices set payment_run_id = null where invoice_id = ? and payment_run_id = ?",
                                  (p["end_to_end_id"], run_id))
            else:
                status = cur

    return {"run_id": run_id, "status": status, "bank_status": batch["status"], "bank_reason": batch.get("reason_code"),
            "bank_batch_id": batch["batch_id"],
            "payments": [{"end_to_end_id": p["end_to_end_id"], "amount": p["amount"], "status": p["status"],
                          "reason_code": p.get("reason_code")} for p in batch.get("payments", [])]}


@mcp.custom_route("/admin/reset", methods=["POST"])
async def admin_reset(_):
    return JSONResponse({"ok": True})     # all treasury state lives in the ERP database, which the ERP server resets


@mcp.custom_route("/health", methods=["GET"])
async def health(_):
    return JSONResponse({"ok": True, "service": "treasury"})


app = mcp.http_app()
