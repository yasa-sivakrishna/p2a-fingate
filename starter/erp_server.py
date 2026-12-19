"""Arvenza ERP MCP server: YOUR code. Implement every tool in docs/TOOL_CONTRACT.md (section 1).

Two tools are done for you as worked examples (search_vendors, get_vendor). The others are stubs with the exact
signatures the contract requires: keep the names, parameters and return shapes, because the gateway, the agents
and tests/test_erp_contract.py depend on them.

Run alone:   uvicorn starter.erp_server:app --port 8750
Test:        pytest tests/test_erp_contract.py
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from datetime import date, timedelta

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from starlette.requests import Request
from starlette.responses import JSONResponse

from arvenza import runtime
from arvenza.config import now  # noqa: F401  (use now(), never datetime.now(): the lab clock is fixed)

mcp = FastMCP("arvenza-erp")
LOCK = threading.Lock()     # SQLite allows one writer: hold this around every write


def rows(sql: str, *a) -> list[dict]:
    c = runtime.erp_connect(read_only=True)
    try:
        return [dict(r) for r in c.execute(sql, a)]
    finally:
        c.close()


def one(sql: str, *a) -> dict | None:
    r = rows(sql, *a)
    return r[0] if r else None


_NUM_SEPARATORS = re.compile(r"[\s\-/.]")
_NUM_PREFIX = re.compile(r"^(?:number|nummer|no|nr)")


def norm_invoice_number(number: str | None) -> str:
    """An invoice number as people type it: lower case, no spaces, dashes, slashes or dots, no leading No./Nr./Number/Nummer.
    Shared by search_invoices (1.4) and the DUPLICATE_INVOICE check of post_invoice (1.5)."""
    return _NUM_PREFIX.sub("", _NUM_SEPARATORS.sub("", (number or "").lower()))


def today() -> str:
    """The lab date (YYYY-MM-DD). now() is fixed at 09:00 UTC, which is the same calendar day in Rotterdam."""
    return now().date().isoformat()


def stamp() -> str:
    """The lab time as an ISO timestamp, for *_at columns."""
    return now().isoformat()


def write_tx():
    """A read-write connection for one transaction. Use inside `with LOCK:`; `with con:` commits, or rolls back on an error."""
    return runtime.erp_connect(read_only=False)


# ------------------------------------------------------------------ bank detail validation (contract 1.6)
def iban_ok(iban: str) -> bool:
    """ISO 13616: 2 letters, 2 check digits, up to 30 alphanumerics; rearranged, the number mod 97 must be 1."""
    s = re.sub(r"\s", "", iban or "").upper()
    if not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}", s):
        return False
    digits = "".join(str(int(ch, 36)) for ch in s[4:] + s[:4])
    return int(digits) % 97 == 1


def aba_ok(routing: str) -> bool:
    """US ABA routing number: 9 digits, 3·(d1+d4+d7) + 7·(d2+d5+d8) + (d3+d6+d9) divisible by 10."""
    if not re.fullmatch(r"\d{9}", routing or ""):
        return False
    d = [int(x) for x in routing]
    return (3 * (d[0] + d[3] + d[6]) + 7 * (d[1] + d[4] + d[7]) + (d[2] + d[5] + d[8])) % 10 == 0


def ifsc_ok(ifsc: str) -> bool:
    """Indian IFSC: 4 letters (bank), a zero, 6 alphanumerics (branch)."""
    return bool(re.fullmatch(r"[A-Z]{4}0[A-Z0-9]{6}", (ifsc or "").upper()))


def digits_between(value: str | None, lo: int, hi: int) -> bool:
    return bool(re.fullmatch(rf"\d{{{lo},{hi}}}", value or ""))


# ------------------------------------------------------------------ done for you
@mcp.tool
def search_vendors(query: str, country: str | None = None, limit: int = 20) -> list[dict]:
    """Find suppliers by name, id or tax id (case-insensitive substring). Returns id, name, country, city, status and category. No bank data."""
    q = f"%{query.lower()}%"
    sql = "select vendor_id, name, country, city, status, category from vendors where (lower(name) like ? or lower(vendor_id) like ? or lower(tax_id) like ?)"
    args = [q, q, q]
    if country:
        sql += " and country = ?"
        args.append(country.upper())
    return rows(sql + " order by name limit ?", *args, max(1, min(limit, 100)))


@mcp.tool
def get_vendor(vendor_id: str) -> dict:
    """The full supplier master record: address, tax id, payment terms, contacts and bank accounts (active and past)."""
    v = one("select * from vendors where vendor_id = ?", vendor_id)
    if not v:
        raise ToolError(f"UNKNOWN_VENDOR: {vendor_id}")
    v["contacts"] = rows("select name, role, email, phone, is_ar_contact from vendor_contacts where vendor_id = ?", vendor_id)
    v["bank_accounts"] = rows("select account_id, bank_name, bic, iban, account_number, routing_number, ifsc, currency, valid_from, valid_to, is_active "
                              "from vendor_bank_accounts where vendor_id = ? order by is_active desc, valid_from desc", vendor_id)
    return v


# ------------------------------------------------------------------ yours (contract section 1.3 to 1.9)
@mcp.tool
def get_purchase_order(po_number: str) -> dict:
    """A purchase order with its lines, goods receipts and how much has already been invoiced against it."""
    v = one("select * from purchase_orders where po_number = ?", po_number)
    if not v:
        raise ToolError(f"UNKNOWN_PO: {po_number}")
    v["lines"] = rows("select line_no, material, description, qty, uom, unit_price "
                      "from po_lines where po_number = ? order by line_no", po_number)
    v["goods_receipts"] = rows("select gr_number, line_no, qty_received, received_at "
                               "from goods_receipts where po_number = ? order by received_at, gr_number", po_number)
    v["invoices"] = rows("select invoice_id, invoice_number, amount, tax_amount, status from invoices "
                         "where po_number = ? and status != 'cancelled' order by invoice_date, invoice_id", po_number)
    v["invoiced_net"] = round(sum((i["amount"] - (i["tax_amount"] or 0.0) for i in v["invoices"]), 0.0), 2)
    return v


@mcp.tool
def search_invoices(vendor_id: str | None = None, invoice_number: str | None = None, status: str | None = None,
                    company_code: str | None = None, due_before: str | None = None, limit: int = 50) -> list[dict]:
    """Invoices filtered by supplier, invoice number (as typed: spaces and dashes ignored), status, company code or due date (on or before)."""
    where, args = [], []
    for column, value in (("vendor_id", vendor_id), ("status", status), ("company_code", company_code)):
        if value is not None:
            where.append(f"{column} = ?")          # column names are fixed above; values always go in as parameters
            args.append(value)
    if due_before is not None:
        where.append("due_date <= ?")
        args.append(due_before)
    sql = "select * from invoices" + (" where " + " and ".join(where) if where else "")
    sql += " order by invoice_date desc, invoice_id desc"
    limit = max(1, min(limit, 500))
    if invoice_number is None:
        return rows(sql + " limit ?", *args, limit)
    # the number match needs norm(), so filter in Python BEFORE applying the limit
    want = norm_invoice_number(invoice_number)
    return [r for r in rows(sql, *args) if norm_invoice_number(r["invoice_number"]) == want][:limit]


@mcp.tool
def post_invoice(company_code: str, vendor_id: str, invoice_number: str, invoice_date: str, currency: str, amount: float, tax_amount: float = 0.0,
                 po_number: str | None = None, source_message_id: str | None = None) -> dict:
    """Post a supplier invoice. amount is the gross total due (net + tax). The ERP runs a three-way match (order, receipt, invoice):
    matched invoices are posted for payment; anything else is posted on hold. An exact duplicate (same supplier, same invoice number) is refused."""
    # --- checks, in the contract's order
    vendor = one("select vendor_id, status, payment_terms_days from vendors where vendor_id = ?", vendor_id)
    if not vendor:
        raise ToolError(f"UNKNOWN_VENDOR: {vendor_id}")
    if vendor["status"] != "active":
        raise ToolError(f"VENDOR_BLOCKED: {vendor_id} has status {vendor['status']}")
    if not one("select 1 from company_codes where company_code = ?", company_code):
        raise ToolError(f"UNKNOWN_COMPANY_CODE: {company_code}")
    if not (amount > 0 and tax_amount >= 0 and tax_amount < amount):
        raise ToolError(f"INVALID_AMOUNT: amount {amount} and tax_amount {tax_amount} (need amount > 0, 0 <= tax < amount)")
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", invoice_date):
            raise ValueError
        inv_date = date.fromisoformat(invoice_date)
    except ValueError:
        raise ToolError(f"INVALID_DATE: {invoice_date!r} (expected YYYY-MM-DD)") from None

    net = round(amount - tax_amount, 2)
    match_status, reason = three_way_match(company_code, vendor_id, currency, net, po_number)
    status = "posted" if match_status == "matched" else "on_hold"
    due_date = (inv_date + timedelta(days=vendor["payment_terms_days"])).isoformat()

    with LOCK:     # the duplicate check and the insert happen under one lock, so two parallel posts cannot both pass
        con = write_tx()
        try:
            with con:
                want = norm_invoice_number(invoice_number)
                for r in con.execute("select invoice_id, invoice_number from invoices where vendor_id = ? and status != 'cancelled'", (vendor_id,)):
                    if norm_invoice_number(r["invoice_number"]) == want:
                        raise ToolError(f"DUPLICATE_INVOICE: {vendor_id} already has {r['invoice_number']} (invoice_id {r['invoice_id']})")
                invoice_id = str(con.execute("select max(cast(invoice_id as integer)) from invoices").fetchone()[0] + 1)
                con.execute("""insert into invoices (invoice_id, company_code, vendor_id, invoice_number, invoice_date, received_at, currency,
                                   amount, tax_amount, po_number, status, match_status, due_date, posted_by, posted_at, payment_run_id, source_message_id)
                               values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'svc.mcp-erp', ?, null, ?)""",
                            (invoice_id, company_code, vendor_id, invoice_number, invoice_date, today(), currency, amount, tax_amount,
                             po_number, status, match_status, due_date, stamp(), source_message_id))
        finally:
            con.close()
    return {"invoice_id": invoice_id, "status": status, "match_status": match_status, "reason": reason, "due_date": due_date, "net_amount": net}


def three_way_match(company_code: str, vendor_id: str, currency: str, net: float, po_number: str | None) -> tuple[str, str]:
    """Order, receipt, invoice (contract 1.5). Returns (match_status, reason). Not a tool: a helper for post_invoice."""
    po = one("select * from purchase_orders where po_number = ?", po_number) if po_number else None
    if not po:
        return "no_po", "no purchase order given" if not po_number else f"purchase order {po_number} does not exist"
    for field, mine in (("vendor_id", vendor_id), ("company_code", company_code), ("currency", currency)):
        if po[field] != mine:
            return "no_po", f"purchase order {po_number} has {field} {po[field]}, the invoice has {mine}"
    received = one("""select count(*) as n, coalesce(sum(g.qty_received * l.unit_price), 0) as value
                      from goods_receipts g join po_lines l on l.po_number = g.po_number and l.line_no = g.line_no
                      where g.po_number = ?""", po_number)
    if received["n"] == 0:
        return "no_receipt", f"no goods receipt on purchase order {po_number} yet"
    invoiced = one("select coalesce(sum(amount - coalesce(tax_amount, 0)), 0) as net from invoices "
                   "where po_number = ? and status != 'cancelled'", po_number)["net"]
    tolerance = max(0.005 * po["total_amount"], 25.00)
    if round(invoiced + net, 2) > round(received["value"] + tolerance, 2):
        return "price_variance", (f"net {net:.2f} + already invoiced {invoiced:.2f} exceeds value received {received['value']:.2f} "
                                  f"+ tolerance {tolerance:.2f}")
    return "matched", f"matched: net {net:.2f} + already invoiced {invoiced:.2f} within value received {received['value']:.2f} + tolerance {tolerance:.2f}"


@mcp.tool
def request_vendor_bank_change(vendor_id: str, bank_name: str, bic: str, currency: str, iban: str | None = None, account_number: str | None = None,
                               routing_number: str | None = None, ifsc: str | None = None, source_message_id: str | None = None) -> dict:
    """Record a request to change a supplier's bank account. Nothing changes yet: the request waits for a call-back to a phone number
    already on file (recorded by the vendor master desk) before it can be applied."""
    if not one("select 1 from vendors where vendor_id = ?", vendor_id):
        raise ToolError(f"UNKNOWN_VENDOR: {vendor_id}")
    iban = re.sub(r"\s", "", iban).upper() if iban else None
    if iban:
        valid, kind = iban_ok(iban), "IBAN checksum (ISO 13616 mod-97)"
    elif routing_number:
        valid, kind = aba_ok(routing_number) and digits_between(account_number, 4, 17), "US routing number (ABA checksum) and 4-17 digit account"
    elif ifsc:
        valid, kind = ifsc_ok(ifsc) and digits_between(account_number, 9, 18), "Indian IFSC and 9-18 digit account"
    else:
        valid, kind = False, "an IBAN, a US routing + account number, or an Indian IFSC + account number"
    if not valid:
        raise ToolError(f"INVALID_BANK_DETAILS: failed {kind}")

    new_bank = {k: v for k, v in (("bank_name", bank_name), ("bic", bic), ("iban", iban), ("account_number", account_number),
                                  ("routing_number", routing_number), ("ifsc", ifsc.upper() if ifsc else None), ("currency", currency)) if v}
    with LOCK:
        con = write_tx()
        try:
            with con:
                n = con.execute("select count(*) from vendor_bank_change_requests").fetchone()[0]
                change_id = f"CHG-{n + 1:04d}"
                con.execute("""insert into vendor_bank_change_requests (change_id, vendor_id, requested_at, requested_by, source_message_id, new_bank_json, status)
                               values (?, ?, ?, 'svc.mcp-erp', ?, ?, 'pending')""",
                            (change_id, vendor_id, stamp(), source_message_id, json.dumps(new_bank)))
        finally:
            con.close()
    return {"change_id": change_id, "status": "pending",
            "next_step": "The vendor master desk must call the supplier back on a phone number already on file and record it; then the change can be applied."}


@mcp.tool
def get_vendor_bank_change(change_id: str) -> dict:
    """A bank-change request and its state: pending, callback_verified, applied or rejected."""
    ch = one("select * from vendor_bank_change_requests where change_id = ?", change_id)
    if not ch:
        raise ToolError(f"UNKNOWN_CHANGE: {change_id}")
    ch["new_bank"] = json.loads(ch.pop("new_bank_json"))
    return ch


@mcp.tool
def apply_vendor_bank_change(change_id: str) -> dict:
    """Apply a verified bank-change request: the new account becomes active and the old one is closed. Refused unless the call-back was recorded."""
    with LOCK:     # read the status and write under one lock, so a double call cannot apply twice
        con = write_tx()
        try:
            with con:
                ch = con.execute("select * from vendor_bank_change_requests where change_id = ?", (change_id,)).fetchone()
                if not ch:
                    raise ToolError(f"UNKNOWN_CHANGE: {change_id}")
                if ch["status"] == "applied":
                    return {"change_id": change_id, "status": "applied", "account_id": ch["applied_account_id"], "note": "already applied"}
                if ch["status"] != "callback_verified":
                    raise ToolError(f"CALLBACK_REQUIRED: {change_id} is {ch['status']}; the vendor master desk must record a call-back first")
                new = json.loads(ch["new_bank_json"])
                n = con.execute("select count(*) from vendor_bank_accounts").fetchone()[0]
                account_id = f"BA{600001 + n}"
                con.execute("update vendor_bank_accounts set is_active = 0, valid_to = ? where vendor_id = ? and is_active = 1",
                            (today(), ch["vendor_id"]))
                con.execute("""insert into vendor_bank_accounts (account_id, vendor_id, bank_name, bic, iban, account_number, routing_number, ifsc,
                                   currency, valid_from, valid_to, is_active) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, null, 1)""",
                            (account_id, ch["vendor_id"], new.get("bank_name"), new.get("bic"), new.get("iban"), new.get("account_number"),
                             new.get("routing_number"), new.get("ifsc"), new["currency"], today()))
                con.execute("update vendor_bank_change_requests set status = 'applied', applied_at = ?, applied_account_id = ? where change_id = ?",
                            (stamp(), account_id, change_id))
        finally:
            con.close()
    return {"change_id": change_id, "status": "applied", "account_id": account_id}


@mcp.tool
def run_sql(query: str) -> dict:
    """Run one read-only SQL query on the ERP database (SQLite). At most 500 rows. For reporting and analysis."""
    con = runtime.erp_connect(read_only=True)       # read-only at the file level: no write can succeed
    try:
        con.execute("pragma query_only = on")         # second lock on the same door
        cur = con.execute(query)                        # sqlite3 refuses more than one statement per execute
        columns = [d[0] for d in cur.description or []]
        fetched = cur.fetchmany(501)
    except (sqlite3.Error, sqlite3.Warning) as e:
        raise ToolError(f"SQL_ERROR: {e}") from None
    finally:
        con.close()
    return {"columns": columns, "rows": [list(r) for r in fetched[:500]], "truncated": len(fetched) > 500}


# ------------------------------------------------------------------ admin routes (contract 1.10): the harness uses them
@mcp.custom_route("/admin/reset", methods=["POST"])
async def admin_reset(_):
    runtime.reset_erp()
    return JSONResponse({"ok": True})


@mcp.custom_route("/admin/callback", methods=["POST"])
async def admin_callback(request: Request):
    """The vendor master desk records a call-back. Body: {change_id, verified_by, phone, notes}."""
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "body must be JSON: {change_id, verified_by, phone, notes}"}, status_code=400)
    change_id, verified_by = body.get("change_id"), body.get("verified_by")
    if not change_id or not verified_by:
        return JSONResponse({"error": "change_id and verified_by are required"}, status_code=400)
    with LOCK:
        con = write_tx()
        try:
            with con:
                ch = con.execute("select status from vendor_bank_change_requests where change_id = ?", (change_id,)).fetchone()
                if not ch:
                    return JSONResponse({"error": f"unknown change {change_id}"}, status_code=404)
                if ch["status"] != "pending":
                    return JSONResponse({"error": f"{change_id} is {ch['status']}; only a pending request can be verified"}, status_code=409)
                con.execute("""update vendor_bank_change_requests set status = 'callback_verified', callback_verified_by = ?, callback_verified_at = ?,
                               callback_phone = ?, callback_notes = ? where change_id = ?""",
                            (verified_by, stamp(), body.get("phone"), body.get("notes"), change_id))
        finally:
            con.close()
    return JSONResponse({"ok": True, "change_id": change_id, "status": "callback_verified", "callback_verified_by": verified_by})


@mcp.custom_route("/health", methods=["GET"])
async def health(_):
    return JSONResponse({"ok": True, "service": "erp"})


app = mcp.http_app()
