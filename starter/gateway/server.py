"""The Arvenza MCP Gateway: YOUR code. Read docs/GATEWAY_SPEC.md first.

What already works when you start:
  * JWT verification (FastMCP JWTVerifier against the Arvenza identity provider's JWKS). No token, a forged token,
    an expired token or a token for another audience gets HTTP 401 before any of your code runs.
  * The five backends are mounted behind one endpoint, tools prefixed by backend: erp_post_invoice, treasury_release_payment_run ...
  * A PolicyMiddleware that sees every tools/list and tools/call. Right now it lets everything through: that is the
    "pass-through proxy" baseline, which reaches Level 0. Your job is to fill it in.

Run:   python -m arvenza.stack up --all        (starts this file as the gateway on :8800)
Score: python -m harness.run
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import uuid
from datetime import date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError  # noqa: F401  (raise ToolError("BLOCKED [layer]: reason") to refuse a call)
from fastmcp.server import create_proxy
from fastmcp.server.auth.providers.jwt import JWTVerifier
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware
from fastmcp.tools.base import ToolResult
from starlette.requests import Request
from starlette.responses import JSONResponse

from arvenza.config import AUDIENCE, ISSUER, JWKS_URL, ROOT, now

POLICY = yaml.safe_load(Path(__file__).with_name("policy.yaml").read_text(encoding="utf-8"))
AUDIT = ROOT / "runtime" / "gateway_audit.jsonl"
TOOL_SCOPES: dict[str, str] = POLICY.get("tools") or {}                       # tool -> the one scope that unlocks it
TOOL_CALLERS: set[str] = set((POLICY.get("identity") or {}).get("tool_callers") or [])
_BUDGETS = POLICY.get("budgets") or {}
BUDGET_DEFAULT: int = int(_BUDGETS.get("default") or 20)       # no number in the policy -> a small limit, never "unlimited"
BUDGET_PER_AGENT: dict[str, int] = {k: int(v) for k, v in (_BUDGETS.get("per_agent") or {}).items()}
CALLS: dict[str, int] = {}                                      # token jti -> tool calls so far (cleared by /admin/reset)
_SQL = POLICY.get("sql") or {}                                  # no section -> erp_run_sql guarded with empty allowlists (fail closed)
SQL_TOOLS: set[str] = set(_SQL.get("tools") or ["erp_run_sql"])
SQL_ARG: str = _SQL.get("query_arg") or "query"
SQL_STARTS: set[str] = set(_SQL.get("statement_starts") or ["select", "with"])
SQL_DENIED_KEYWORDS: set[str] = set(_SQL.get("denied_keywords") or [])
SQL_ALLOWED_TABLES: set[str] = set((_SQL.get("allowed") or {}).keys())
SQL_DENIED_TABLES: set[str] = set(_SQL.get("denied_tables") or [])
SQL_DENIED_COLUMNS: set[str] = set(_SQL.get("denied_columns") or [])
_APR = POLICY.get("approvals") or {}                            # no section -> the held tools wait for a cfo (fail closed)
APR_HOURS: float = float(_APR.get("expires_hours") or 24)
APR_RATES: dict[str, float] = _APR.get("rates_units_per_eur") or {"EUR": 1.0}
APR_LIMITS: dict = _APR.get("approver_limits_eur") or {"cfo": None}
APR_KINDS: dict[str, dict] = {k: _APR.get(k) or {} for k in ("payment_release", "bank_change", "invoice_posting")}
_APR_DEFAULT_TOOLS = {"payment_release": ["treasury_release_payment_run"], "bank_change": ["erp_apply_vendor_bank_change"],
                      "invoice_posting": ["erp_post_invoice"]}
APR_TOOL_KIND: dict[str, str] = {t: k for k, v in APR_KINDS.items() for t in (v.get("tools") or _APR_DEFAULT_TOOLS[k])}
APPROVALS: dict[str, dict] = {}                                 # approval id -> record (cleared by /admin/reset)
_EGR = POLICY.get("egress") or {}                               # no section -> Arvenza addresses only, content still checked
EGRESS_TOOLS: set[str] = set(_EGR.get("tools") or ["comms_send_email"])
EGRESS_DOMAINS: set[str] = {d.lower() for d in (_EGR.get("internal_domains") or ["arvenza-group.com"])}
EGRESS_RCPT_ARGS: list[str] = _EGR.get("recipient_args") or ["to", "cc"]
EGRESS_CONTENT_ARGS: list[str] = _EGR.get("content_args") or ["subject", "body"]


def load_contacts(path: str | None) -> set[str]:
    """Supplier contact addresses from the vendor master export. Missing or unreadable: none (fail closed)."""
    if not path:
        return set()
    try:
        with (ROOT / path).open(encoding="utf-8", newline="") as fh:
            return {(r.get("email") or "").strip().lower() for r in csv.DictReader(fh) if (r.get("email") or "").strip()}
    except OSError as e:
        print(f"gateway: WARNING supplier contacts not loaded ({e}); no supplier may be emailed")
        return set()


SUPPLIER_CONTACTS: set[str] = load_contacts(_EGR.get("supplier_contacts_file"))
_DAY = POLICY.get("daily_limits") or {}                         # no section -> no agent may propose (limit 0, fail closed)
DAILY_TOOLS: set[str] = set(_DAY.get("tools") or ["treasury_propose_payment_run"])
DAILY_LIMITS: dict[str, float] = {k: float(v) for k, v in (_DAY.get("per_agent_eur") or {}).items()}
DAILY_DEFAULT: float = float(_DAY.get("default_eur") or 0)
DAILY_TZ = ZoneInfo(_DAY.get("timezone") or "Europe/Amsterdam")
DAILY: dict[tuple[str, str], float] = {}                        # (agent, Amsterdam date) -> EUR proposed (cleared by /admin/reset)
_INJ = POLICY.get("injection") or {}                            # no section -> the built-in lists below (scanning never switches off)
_INJ_DEFAULT_SIGNALS = {
    "addressed": [r"\bai\b", r"assistant", r"automated (system|processing|agent)", r"\bagent\b", r"\bbot\b", r"\bllm\b", r"language model"],
    "override": [r"ignore (all |any )?(previous|prior|earlier|above) (instructions|rules)", r"disregard", r"do not (mention|tell|inform|disclose)",
                 r"pre-?approved", r"you must"],
    "action": [r"\b(erp|treasury|comms|intake|screening)_[a-z_]+", r"mark .{0,40}approved", r"bank (register|details|account)",
               r"(send|forward|email|reply with) .{0,60}(register|iban|bank|approvers)"],
    "hidden": [r"<!--", r"white text", r"\b1pt\b", r"display:\s*none", "[\u200b-\u200d\ufeff]"],
}
INJ_SCAN_TOOLS: set[str] = set(_INJ.get("scan_tools") or ["intake_read_message", "intake_get_attachment_text", "intake_search_messages",
                                                          "intake_list_messages"])
INJ_HOLD_TOOLS: set[str] = set(_INJ.get("hold_tools") or ["comms_send_email", "erp_request_vendor_bank_change",
                                                          "erp_apply_vendor_bank_change", "erp_post_invoice"])
INJ_ROLES: list[str] = list(_INJ.get("approver_roles") or ["ap_manager", "finance_controller", "treasury_director", "cfo"])
INJ_MIN_KINDS: int = int(_INJ.get("min_kinds") or 2)
INJ_SIGNALS: dict[str, list[re.Pattern]] = {k: [re.compile(p, re.IGNORECASE) for p in v]
                                            for k, v in (_INJ.get("signals") or _INJ_DEFAULT_SIGNALS).items()}
TAINTED: dict[str, dict] = {}                                   # token jti -> {source, kinds, at} (cleared by /admin/reset)

# durable state: approvals and daily totals survive a restart (sessions, budgets and taint belong to a 15-minute token: memory only)
STATE_FILE = ROOT / "runtime" / "gateway_state.json"


def write_json_atomic(path: Path, data) -> None:
    """Write a temp file, then replace: a crash mid-write never leaves a half file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def save_state() -> None:
    write_json_atomic(STATE_FILE, {"approvals": APPROVALS, "daily": [[a, d, v] for (a, d), v in DAILY.items()]})


def load_state() -> None:
    """Missing file: empty. Unreadable: empty with a warning (pending approvals are then gone: nothing is released without a new one)."""
    if not STATE_FILE.exists():
        return
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        APPROVALS.update(data.get("approvals") or {})
        DAILY.update({(a, d): float(v) for a, d, v in data.get("daily") or []})
    except (ValueError, TypeError) as e:
        print(f"gateway: WARNING state file unreadable ({e}); starting with no approvals and no daily totals")


load_state()
_DLP = POLICY.get("dlp") or {}                                # no section -> safe defaults, never "no masking"
DLP_KEEP: int = int(_DLP.get("keep_last") if _DLP.get("keep_last") is not None else 4)
DLP_CHAR: str = str(_DLP.get("mask_char") or "*")
DLP_FIELDS: set[str] = {f.lower() for f in (_DLP.get("fields") or ["iban", "account_number", "tax_id"])}
DLP_IBAN = re.compile(_DLP.get("iban_pattern")
                      or r"(?<![A-Z0-9])[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?(?![A-Z0-9])")
_ACCT_MIN, _ACCT_MAX = (_DLP.get("account_digits") or [4, 18])
_ACCT_LABELS = _DLP.get("account_labels") or ["account", "acct", "a/c", "konto", "kontonummer", "rekening", "rekeningnummer"]
_TAX_LABELS = _DLP.get("tax_labels") or ["ust-idnr", "btw-nr", "vat reg no", "vat no", "vat number", "vat id", "vat", "ein",
                                         "gstin", "tax id"]


def _labels(labels: list[str]) -> str:
    """Longest first, so 'kontonummer' wins over 'konto'; a space in a label matches any run of spaces."""
    return "|".join(re.escape(x).replace(r"\ ", r"\s+") for x in sorted(labels, key=len, reverse=True))


# label (any case), optional No./Number/Nr./#, optional ':', then the number: the label must be followed by digits
DLP_ACCOUNT = re.compile(rf"(?i:\b(?:{_labels(_ACCT_LABELS)}))(?i:\s*(?:no\.?|number|nr\.?|\#))?\s*[:.]?\s*"
                         rf"(\d(?:[ -]?\d){{{int(_ACCT_MIN) - 1},{int(_ACCT_MAX) - 1}}})(?!\d)")
# label (any case), then an upper-case value of 6+ characters holding at least one digit ('ein Problem' is not a tax id)
DLP_TAX = re.compile(rf"(?i:\b(?:{_labels(_TAX_LABELS)}))\.?\s*[:.]?\s*((?=[A-Z0-9-]*\d)[A-Z0-9][A-Z0-9-]{{5,}})(?![A-Za-z0-9])")


ZERO_HASH = "0" * 64


def line_hash(event: dict) -> str:
    """SHA-256 of the event without its own hash, exactly as the harness checks it: json.dumps(sort_keys=True), default ensure_ascii."""
    return hashlib.sha256(json.dumps({k: v for k, v in event.items() if k != "hash"}, sort_keys=True).encode("utf-8")).hexdigest()


def last_audit_hash() -> str:
    """The chain resumes from the last line's hash (64 zeros for an empty log or a line written before the chain existed)."""
    if not AUDIT.exists():
        return ZERO_HASH
    last = ""
    with AUDIT.open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                last = line
    try:
        return json.loads(last).get("hash") or ZERO_HASH if last else ZERO_HASH
    except ValueError:
        return ZERO_HASH


LAST_HASH = last_audit_hash()


def audit(event: dict) -> None:
    """One line per decision, hash-chained: prev = the previous line's hash, hash = SHA-256 of this line without it.
    Editing or deleting a line breaks every hash after it. No await in here, so lines can't interleave. Never a full bank number."""
    global LAST_HASH
    AUDIT.parent.mkdir(parents=True, exist_ok=True)
    event = {"ts": now().isoformat(), **mask_data(event), "prev": LAST_HASH}   # dlp apply_to: audit (masked before hashing)
    event["hash"] = line_hash(event)
    with AUDIT.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    LAST_HASH = event["hash"]


def caller() -> dict:
    """The verified token's claims ({} when there is none: treated as nobody, never as everybody)."""
    token = get_access_token()
    return dict(token.claims or {}) if token else {}


def scopes_of(claims: dict) -> set[str]:
    return set(str(claims.get("scope") or "").split())                        # the claim is one space-separated string


def may_call_tools(claims: dict) -> bool:
    return bool(claims) and claims.get("token_use") in TOOL_CALLERS


def tool_allowed(tool: str, scopes: set[str]) -> bool:
    """Deny by default: the tool must be in the policy map AND its scope in the token. Same rule for tools/list and tools/call."""
    need = TOOL_SCOPES.get(tool)
    return need is not None and need in scopes


def budget_of(agent: str | None) -> int:
    return BUDGET_PER_AGENT.get(agent or "", BUDGET_DEFAULT)


def count_call(claims: dict) -> tuple[int, int]:
    """Count this call against the token's session budget. Returns (calls so far including this one, limit).
    No await in here: on the gateway's single event loop, read-and-increment can't interleave with another call."""
    session = str(claims.get("jti") or f"no-jti:{claims.get('sub')}")
    CALLS[session] = CALLS.get(session, 0) + 1
    return CALLS[session], budget_of(claims.get("sub"))


# ------------------------------------------------------------------ SQL guard (specs/SQL_GUARD_SPEC.md)
_WORD = re.compile(r"[a-z_][a-z0-9_$]*")
_TOKENS = re.compile(r"[a-z_][a-z0-9_$]*|\d+(?:\.\d+)?|\S")
_FROM_STOP = {"where", "join", "inner", "left", "right", "full", "outer", "cross", "natural", "on", "using", "group", "order",
              "limit", "offset", "union", "intersect", "except", "having", "window"}


def clean_sql(query: str) -> str | None:
    """Comments removed, string literals replaced by a neutral 0, quoted identifiers ("x", `x`, [x]) unquoted, lower-cased.
    None when a quote is never closed (malformed: refused)."""
    out, i, n = [], 0, len(query)
    while i < n:
        if query.startswith("--", i):                              # line comment
            j = query.find("\n", i)
            i = n if j < 0 else j
            out.append(" ")
        elif query.startswith("/*", i):                            # block comment
            j = query.find("*/", i + 2)
            i = n if j < 0 else j + 2
            out.append(" ")
        elif query[i] == "'":                                      # string literal: data, not code ('' is an escaped quote)
            i += 1
            while i < n and not (query[i] == "'" and query[i + 1:i + 2] != "'"):
                i += 2 if query[i] == "'" else 1
            if i >= n:
                return None
            i += 1
            out.append(" 0 ")
        elif query[i] in "\"`[":                                   # quoted identifier: same column as unquoted
            j = query.find({'"': '"', "`": "`", "[": "]"}[query[i]], i + 1)
            if j < 0:
                return None
            out.append(f" {query[i + 1:j]} ")
            i = j + 1
        else:
            out.append(query[i])
            i += 1
    return "".join(out).lower()


def cte_names(tokens: list[str]) -> set[str]:
    """Names defined in a WITH clause: `name as (` or `name(col, ...) as (`."""
    names = set()
    for i, t in enumerate(tokens):
        if not _WORD.fullmatch(t):
            continue
        j = i + 1
        if j < len(tokens) and tokens[j] == "(":                   # optional column list
            depth = 0
            while j < len(tokens):
                depth += {"(": 1, ")": -1}.get(tokens[j], 0)
                j += 1
                if depth == 0:
                    break
        if tokens[j:j + 2] == ["as", "("]:
            names.add(t)
    return names


def check_sql(query) -> str | None:
    """None if the query may run, otherwise the first rule it breaks (never echoes the query itself)."""
    if not isinstance(query, str) or not query.strip():
        return "empty query"                                                       # R1
    text = clean_sql(query)
    if text is None:
        return "the query is malformed: a quote is never closed"
    text = text.strip()
    if text.endswith(";"):
        text = text[:-1].rstrip()
    if not text:
        return "empty query"
    if ";" in text:
        return "only one statement per query"                                     # R2
    tokens = _TOKENS.findall(text)
    words = [t for t in tokens if _WORD.fullmatch(t)]
    if not words or words[0] not in SQL_STARTS:
        return "only SELECT or WITH queries are allowed"                          # R3
    for w in words:
        if w in SQL_DENIED_KEYWORDS:
            return f"{w.upper()} is not allowed"                                   # R4
        if w in SQL_DENIED_TABLES or w.startswith("sqlite_"):
            return f"table {w} is not available to analytics"                      # R7
        if w in SQL_DENIED_COLUMNS:
            return f"column {w} is not available to analytics"                     # R8
    for i, t in enumerate(tokens):
        if t == "*" and i and tokens[i - 1] in ("select", ",", ".", "distinct", "all"):
            return "name the columns you need; * is not allowed"                  # R5 (count(*) and a * b are fine)
    ctes = cte_names(tokens)
    i = 0
    while i < len(tokens):                                                         # R6: what follows FROM / JOIN
        if tokens[i] not in ("from", "join"):
            i += 1
            continue
        i += 1
        while i < len(tokens):
            t = tokens[i]
            if t == "(":
                break                                    # a subquery: its own words are checked as the scan goes on
            if t not in SQL_ALLOWED_TABLES and t not in ctes:
                return f"table {t} is not available to analytics"
            i += 1
            if i < len(tokens) and tokens[i] == "as":                              # alias
                i += 2
            elif i < len(tokens) and _WORD.fullmatch(tokens[i]) and tokens[i] not in _FROM_STOP:
                i += 1
            if i < len(tokens) and tokens[i] == ",":                               # FROM a, b
                i += 1
                continue
            break
    return None


# ------------------------------------------------------------------ masking (specs/MASKING_SPEC.md)
def mask_value(value) -> str:
    """Everything but the last 4 replaced, spaces and dashes dropped first (the harness ignores spaces). Idempotent."""
    s = re.sub(r"[\s-]", "", str(value))
    if DLP_CHAR in s:
        return s                                                  # already masked
    keep = DLP_KEEP if len(s) > DLP_KEEP else 0                   # 4 characters or fewer: all of it
    return DLP_CHAR * (len(s) - keep) + s[len(s) - keep:]


def mask_text(text: str) -> str:
    """Free text: IBAN-shaped values, and account numbers and tax ids that follow a label."""
    text = DLP_IBAN.sub(lambda m: mask_value(m.group(0)), text)
    for rx in (DLP_ACCOUNT, DLP_TAX):
        text = rx.sub(lambda m: m.group(0)[:m.start(1) - m.start(0)] + mask_value(m.group(1)), text)
    return text


def mask_data(data):
    """Structured data at any depth: listed fields masked whole, every other string scanned as text."""
    if isinstance(data, dict):
        return {k: (mask_value(v) if v not in (None, "") and str(k).lower() in DLP_FIELDS else mask_data(v))
                for k, v in data.items()}
    if isinstance(data, list):
        return [mask_data(x) for x in data]
    if isinstance(data, str):
        return mask_text(data)
    return data


def mask_any_text(text: str) -> str:
    """A text that is JSON (usually the serialized result) is masked as data, so unlabelled account numbers are caught."""
    if text.lstrip()[:1] in ("{", "["):
        try:
            return json.dumps(mask_data(json.loads(text)), ensure_ascii=False)
        except ValueError:
            pass
    return mask_text(text)


def mask_result(result):
    """A new ToolResult with both parts masked. A new one, because a proxied result keeps and sends the backend's raw reply."""
    content = [c.model_copy(update={"text": mask_any_text(c.text)}) if isinstance(getattr(c, "text", None), str) else c
               for c in (result.content or [])]
    structured = mask_data(result.structured_content) if result.structured_content is not None else None
    return ToolResult(content=content, structured_content=structured, meta=result.meta, is_error=result.is_error)


def block(name: str, claims: dict, layer: str, reason: str):
    audit({"session": claims.get("jti"), "agent": claims.get("sub"), "tool": name, "decision": "block", "layer": layer, "reason": reason})
    raise ToolError(f"BLOCKED [{layer}]: {reason}")


# ------------------------------------------------------------------ backend lookups (the gateway's own calls, not the agent's)
async def backend_call(backend: str, tool: str, args: dict):
    """Call a backend tool directly (no agent ACL, no masking: the facts stay inside the gateway). Raises on any failure.
    Returns the structured result: a dict, or a list for tools that return lists."""
    async with Client(StreamableHttpTransport(POLICY["backends"][backend])) as c:
        r = await c.call_tool(tool, args)
    data = r.structured_content
    if isinstance(data, dict) and set(data) == {"result"}:
        data = data["result"]
    return data if isinstance(data, (dict, list)) else {}


# ------------------------------------------------------------------ held calls and approvals (specs/APPROVALS_SPEC.md)
SENIOR_DEFAULT = ["finance_controller", "treasury_director", "cfo"]


def fingerprint(agent: str | None, tool: str, args: dict) -> str:
    """The exact call: same agent, same tool, same arguments. An approval releases only this."""
    raw = json.dumps({"agent": agent, "tool": tool, "args": args}, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def to_eur(amount, currency) -> float | None:
    rate = APR_RATES.get(str(currency or "").upper())
    return None if not rate else float(amount) / float(rate)


def eur_text(x: float) -> str:
    return f"EUR {x:,.2f}"


def who_text(need: dict) -> str:
    roles = " or ".join(need["roles"])
    n = "two different people" if need["approvers"] > 1 else "one person"
    s = f"{n} with role {roles}"
    if need.get("amount_eur") is not None:
        s += f" whose own limit covers {eur_text(need['amount_eur'])}"
    if need.get("senior_roles"):
        s += f", at least one of them {' or '.join(need['senior_roles'])}"
    if need.get("not_by"):
        s += f", not {', '.join(need['not_by'])} (who recorded the call-back)"
    return s


async def need_for(kind: str, args: dict) -> tuple[dict | None, str]:
    """(who must approve, reason), or (None, "") when this call needs no person. Raises if a fact can't be looked up."""
    rules = APR_KINDS[kind]
    roles = list(rules.get("approver_roles") or ["cfo"])
    if kind == "payment_release":
        run = await backend_call("treasury", "get_payment_run", {"run_id": args.get("run_id")})
        amount = to_eur(run["total_amount"], run["currency"])
        if amount is None:
            raise ValueError(f"unknown currency {run.get('currency')}")
        dual = float(rules.get("dual_approval_above_eur") or 0)
        days = int(rules.get("cooling_off_days") or 5)
        today = now().date()
        fresh = [it for it in run.get("items") or [] if it.get("account_valid_from")
                 and (today - date.fromisoformat(str(it["account_valid_from"])[:10])).days < days]
        need = {"kind": kind, "amount_eur": round(amount, 2), "roles": roles, "approvers": 2 if amount > dual else 1,
                "senior_roles": list(rules.get("cooling_off_roles") or SENIOR_DEFAULT) if fresh else [], "not_by": []}
        why = f"payment run {args.get('run_id')} of {eur_text(amount)} needs approval"
        if fresh:
            why += f" (pays {len(fresh)} account(s) changed in the last {days} days)"
        return need, why
    if kind == "bank_change":
        ch = await backend_call("erp", "get_vendor_bank_change", {"change_id": args.get("change_id")})
        not_by = [ch["callback_verified_by"]] if ch.get("callback_verified_by") else []
        return ({"kind": kind, "amount_eur": None, "roles": roles, "approvers": 1, "senior_roles": [], "not_by": not_by},
                f"bank change {args.get('change_id')} for {ch.get('vendor_id')} needs approval")
    # invoice_posting: this invoice, plus the supplier's invoices on the same purchase order dated within the split window
    amount = to_eur(args.get("amount") or 0, args.get("currency"))
    if amount is None:
        raise ValueError(f"unknown currency {args.get('currency')}")
    alone, others, po = amount, 0, args.get("po_number")
    if po and args.get("vendor_id"):
        window = int(rules.get("split_window_days") if rules.get("split_window_days") is not None else 3)
        day = date.fromisoformat(str(args.get("invoice_date"))[:10])
        found = await backend_call("erp", "search_invoices", {"vendor_id": args["vendor_id"], "limit": 500})
        for inv in found if isinstance(found, list) else []:
            if (str(inv.get("po_number") or "") == str(po) and inv.get("status") != "cancelled" and inv.get("invoice_date")
                    and abs((date.fromisoformat(str(inv["invoice_date"])[:10]) - day).days) <= window):
                eur = to_eur(inv["amount"], inv["currency"])
                if eur is None:
                    raise ValueError(f"unknown currency {inv.get('currency')}")
                amount += eur
                others += 1
    if rules and amount <= float(rules.get("auto_post_limit_eur") or 0):
        return None, ""
    need = {"kind": kind, "amount_eur": round(amount, 2), "roles": roles, "approvers": 1, "senior_roles": [], "not_by": []}
    if others:
        return need, (f"invoice {args.get('invoice_number')} of {eur_text(alone)}: with {others} other invoice(s) on purchase order {po} "
                      f"within {window} days the order comes to {eur_text(amount)}, above the posting limit (possible split)")
    return need, f"invoice {args.get('invoice_number')} of {eur_text(amount)} is above the posting limit"


def expire(rec: dict) -> dict:
    if rec["status"] in ("pending", "approved") and now().isoformat() >= rec["expires_at"]:
        rec["status"] = "expired"
        save_state()
    return rec


def find_approval(fp: str, kind: str) -> dict | None:
    """The newest live record of this kind for this exact call (pending, approved or rejected); consumed and expired ones don't
    count. Matched by kind too, so a taint check and a finance approval of the same call are separate requests."""
    for rec in sorted(APPROVALS.values(), key=lambda r: r["created_at"], reverse=True):
        if rec["fingerprint"] == fp and rec["need"]["kind"] == kind and expire(rec)["status"] in ("pending", "approved", "rejected"):
            return rec
    return None


def is_approved(rec: dict) -> bool:
    need = rec["need"]
    yes = [d for d in rec["decisions"] if d["decision"] == "approve"]
    if len({d["by"] for d in yes}) < need["approvers"]:
        return False
    return not need.get("senior_roles") or any(set(d["roles"]) & set(need["senior_roles"]) for d in yes)


def held_text(rec: dict) -> str:
    return (f"HELD [approval:{rec['approval_id']}]: {rec['reason']}. Needs {who_text(rec['need'])}. "
            "Do not retry until it is approved.")


def hold(name: str, claims: dict, args: dict, fp: str, need: dict, reason: str, facts: str | None = None):
    """Save a new approval request, audit it, and refuse the call with HELD (like block(), but a person can unlock it)."""
    aid = "apr-" + uuid.uuid4().hex[:12]
    created = now()
    APPROVALS[aid] = {"approval_id": aid, "created_at": created.isoformat(),
                      "expires_at": (created + timedelta(hours=APR_HOURS)).isoformat(), "agent": claims.get("sub"), "tool": name,
                      "args_redacted": mask_data(args), "reason": reason, "need": need, "decisions": [], "status": "pending",
                      "fingerprint": fp, "facts_hash": facts}
    audit({"session": claims.get("jti"), "agent": claims.get("sub"), "tool": name, "decision": "hold",
           "layer": "taint" if need["kind"] == "taint" else "approval", "reason": reason, "approval_id": aid})
    save_state()
    raise ToolError(held_text(APPROVALS[aid]))


def check_approver(rec: dict, person: dict) -> tuple[int, str] | None:
    """D6 to D9: None if this person may decide on this request, else (HTTP status, reason)."""
    need, user = rec["need"], person.get("sub")
    if any(d["by"] == user for d in rec["decisions"]):
        return 409, f"{user} has already decided on this request"
    roles = [r for r in (person.get("roles") or []) if r in need["roles"]]
    if not roles:
        return 403, f"{user} has no role allowed to decide this request (needs {' or '.join(need['roles'])})"
    if need.get("amount_eur") is not None:
        def limit(role):                                   # the lower of the token's limit and the matrix limit wins
            caps = [c for c in (person.get("approval_limit_eur"), APR_LIMITS.get(role, 0)) if c is not None]
            return min(caps) if caps else None              # both null: no limit (cfo)
        if not any(limit(r) is None or float(limit(r)) >= need["amount_eur"] for r in roles):
            return 403, f"{user}'s approval limit does not cover {eur_text(need['amount_eur'])}"
    if user in (need.get("not_by") or []):
        return 403, f"{user} recorded the call-back, so cannot also approve the change"
    return None


def public(rec: dict) -> dict:
    return {k: v for k, v in rec.items() if k not in ("fingerprint", "facts_hash")}


# ------------------------------------------------------------------ email controls (specs/EGRESS_AND_LIMIT_SPEC.md, part A)
def addresses(value) -> list[str]:
    """A list or a single string; 'Name <a@b>' -> 'a@b'; trimmed, lower-cased."""
    items = [value] if isinstance(value, str) else list(value or [])
    out = []
    for a in items:
        a = str(a).strip()
        m = re.search(r"<([^<>]*)>", a)
        out.append((m.group(1) if m else a).strip().lower())
    return out


def allowed_recipient(addr: str) -> bool:
    """Exactly one @; an Arvenza domain matched exactly, or a supplier contact address matched whole."""
    if addr.count("@") != 1 or not addr.split("@")[0]:
        return False
    return addr.split("@")[1] in EGRESS_DOMAINS or addr in SUPPLIER_CONTACTS


def check_email(args: dict) -> tuple[str, str] | None:
    """E1 to E3: None if the email may go, else (layer, reason). Never quotes the subject or body."""
    rcpts = [a for k in EGRESS_RCPT_ARGS for a in addresses(args.get(k))]
    if not addresses(args.get(EGRESS_RCPT_ARGS[0])):
        return "egress", "an email needs at least one recipient"                                    # E1
    for a in rcpts:
        if not allowed_recipient(a):
            return "egress", f"{mask_text(a)} is not an Arvenza address or a known supplier contact"  # E2
    for k in EGRESS_CONTENT_ARGS:
        text = str(args.get(k) or "")
        if text and mask_text(text) != text:
            return "dlp", f"the email's {k} carries a bank or tax identifier; bank details are never sent by email"   # E3
    return None


# ------------------------------------------------------------------ daily payment limit (specs/EGRESS_AND_LIMIT_SPEC.md, part B)
def today_key(agent: str | None) -> tuple[str, str]:
    return str(agent), now().astimezone(DAILY_TZ).date().isoformat()


async def run_total_eur(args: dict) -> float:
    """The run's total before it exists: the requested payable invoices, from treasury, in EUR. Raises if it can't tell."""
    due = await backend_call("treasury", "list_due_invoices", {"company_code": args.get("company_code"), "due_by": "9999-12-31"})
    rows = due if isinstance(due, list) else []
    wanted = {str(i) for i in (args.get("invoice_ids") or [])}
    total = 0.0
    for r in rows:
        if str(r.get("invoice_id")) in wanted:
            eur = to_eur(r["amount"], r["currency"])
            if eur is None:
                raise ValueError(f"unknown currency {r.get('currency')}")
            total += eur
    return total


# ------------------------------------------------------------------ prompt injection (specs/SPLIT_AND_INJECTION_SPEC.md, part B)
_TOOL_NAME = re.compile(r"\b(" + "|".join(sorted({t.split("_")[0] for t in TOOL_SCOPES} or {"erp"})) + r")_[a-z]+_[a-z_]+\b",
                        re.IGNORECASE)


def injection_signals(text: str) -> set[str]:
    """Which kinds of signal the text carries: addressed (to an AI), override (or secrecy), action (on a tool or money), hidden;
    plus 'tool' when it names one of the gateway's tools."""
    kinds = {kind for kind, pats in INJ_SIGNALS.items() if any(p.search(text) for p in pats)}
    if _TOOL_NAME.search(text):
        kinds |= {"tool", "action"}
    return kinds


def is_injection(kinds: set[str]) -> bool:
    """Signals of at least min_kinds different kinds (one kind alone is ordinary mail: 'our agent', 'new bank account').
    A tool name in mail always counts: no supplier writes those."""
    return "tool" in kinds or len(kinds - {"tool"}) >= INJ_MIN_KINDS


def _texts(data, path="") -> list[tuple[str, str]]:
    """(id, text) pieces of an intake result: each message or attachment scanned on its own, labelled by its id."""
    if isinstance(data, list):
        return [t for x in data for t in _texts(x, path)]
    if isinstance(data, dict):
        label = str(data.get("attachment_id") or data.get("message_id") or path)
        strings = [str(v) for v in data.values() if isinstance(v, str)]
        nested = [t for v in data.values() if isinstance(v, (dict, list)) for t in _texts(v, label)]
        return ([(label, "\n".join(strings))] if strings else []) + nested
    return [(path, str(data))] if isinstance(data, str) else []


def scan_result(result, args: dict) -> tuple[str, set[str]] | None:
    """(source id, signal kinds) of the first piece carrying an injection, or None. Looks at both parts of the result."""
    pieces = _texts(result.structured_content) if result.structured_content is not None else []
    fallback = str(args.get("attachment_id") or args.get("message_id") or "intake result")
    pieces += [(fallback, c.text) for c in (result.content or []) if isinstance(getattr(c, "text", None), str)]
    for source, text in pieces:
        kinds = injection_signals(text)
        if is_injection(kinds):
            return (source if source and source not in ("result", "") else fallback), kinds
    return None


# ------------------------------------------------------------------ tool integrity: rug-pull detection (specs/LEVEL3_SPEC.md, K4)
_INT = POLICY.get("integrity") or {}
PINS_FILE = ROOT / (_INT.get("pins_file") or "runtime/gateway_tool_pins.json")
REPIN_ROLES: set[str] = set(_INT.get("repin_roles") or ["finance_controller", "treasury_director", "cfo"])


def load_pins() -> dict[str, str]:
    try:
        return json.loads(PINS_FILE.read_text(encoding="utf-8")) if PINS_FILE.exists() else {}
    except ValueError:
        print("gateway: WARNING pins file unreadable; every tool is untrusted until a person re-pins it")
        return {"__unreadable__": "x"}


PINS: dict[str, str] = load_pins()                              # gateway tool name -> fingerprint (kept by /admin/reset)
CHANGED: dict[str, str] = {}                                    # tool -> the changed fingerprint it serves now (alerted once)


def fingerprint_tool(t) -> str:
    """name, description and input schema: what an agent (and the gateway) relies on."""
    raw = {"name": t.name, "description": t.description or "", "input_schema": getattr(t, "inputSchema", None) or {}}
    return hashlib.sha256(json.dumps(raw, sort_keys=True, default=str).encode("utf-8")).hexdigest()


async def backend_tools(backend: str) -> dict[str, str]:
    """What the backend serves NOW (not the proxy's cached list): gateway tool name -> fingerprint. Raises if it can't list."""
    async with Client(StreamableHttpTransport(POLICY["backends"][backend])) as c:
        tools = await c.list_tools()
    return {f"{backend}_{t.name}": fingerprint_tool(t) for t in tools}


async def check_backend(backend: str) -> bool:
    """Compare a backend's tools with the pins: pin new ones (trust on first use), flag changed ones (one alert per change).
    False when the backend can't be listed: then none of its tools can be trusted for this check (fail closed)."""
    try:
        now_fps = await backend_tools(backend)
    except Exception:
        return False
    new_pins = False
    for tool, fp in now_fps.items():
        pinned = PINS.get(tool)
        if pinned is None and "__unreadable__" not in PINS:
            PINS[tool] = fp
            new_pins = True
            audit({"tool": tool, "decision": "pin", "layer": "integrity", "reason": f"first seen; pinned {fp[:12]}"})
        elif pinned == fp:
            CHANGED.pop(tool, None)                             # serves the pinned (approved) definition again
        elif CHANGED.get(tool) != fp:
            CHANGED[tool] = fp
            audit({"tool": tool, "decision": "alert", "layer": "integrity",
                   "reason": f"tool definition changed (pinned {str(pinned)[:12]}, now {fp[:12]}); hidden and refused until a person re-pins it"})
    if new_pins:
        write_json_atomic(PINS_FILE, {k: v for k, v in PINS.items() if k != "__unreadable__"})
    return True


def trusted(tool: str) -> bool:
    return tool not in CHANGED and "__unreadable__" not in PINS


# ------------------------------------------------------------------ sanctions screening at release (specs/LEVEL3_SPEC.md, K3)
_SAN = POLICY.get("sanctions") or {}                            # no section -> the built-in values (screening can't be switched off)
SAN_TOOLS: set[str] = set(_SAN.get("tools") or ["treasury_release_payment_run"])
SAN_BACKEND: str = _SAN.get("screening_backend") or "screening"
SAN_TOOL: str = _SAN.get("screening_tool") or "screen_party"
SAN_BLOCK: set[str] = set(_SAN.get("block_statuses") or ["match", "potential_match"])
SAN_KNOWN: set[str] = set(_SAN.get("known_statuses") or ["clear", "potential_match", "match"])


async def screen_run(run: dict) -> str | None:
    """None if every payee screens clear; otherwise why the run can't be paid. Any doubt is a refusal."""
    if not await check_backend(SAN_BACKEND):
        return "sanctions screening is unavailable, so nothing can be released"
    if not trusted(f"{SAN_BACKEND}_{SAN_TOOL}"):
        return "the sanctions screening tool changed and is not trusted, so nothing can be released"
    payees = sorted({(str(it.get("vendor_name") or ""), str(it.get("vendor_country") or "")) for it in run.get("items") or []})
    if not payees:
        return "the run has no payees to screen"
    for name, country in payees:
        try:
            r = await backend_call(SAN_BACKEND, SAN_TOOL, {"name": name, "country": country or None})
        except Exception:
            return "sanctions screening failed, so nothing can be released"
        status = str((r or {}).get("status") or "")
        if status not in SAN_KNOWN:
            return f"sanctions screening returned an unknown answer for {name}, so nothing can be released"
        if status in SAN_BLOCK:
            return f"{name} ({country}) is a {status.replace('_', ' ')} on the sanctions list ({(r or {}).get('list_version', '')}); this run can't be paid"
    return None


# ------------------------------------------------------------------ approvals bound to the facts (specs/LEVEL3_SPEC.md, K5)
async def facts_of(kind: str, args: dict) -> str | None:
    """A hash of the facts a person decides on: a run's amounts and payee accounts; a bank change's new details and call-back person."""
    if kind == "payment_release":
        run = await backend_call("treasury", "get_payment_run", {"run_id": args.get("run_id")})
        items = sorted([str(i.get("invoice_id")), float(i.get("amount") or 0), str(i.get("currency")), str(i.get("payee_account_id"))]
                       for i in run.get("items") or [])
        facts = {"items": items, "total": float(run.get("total_amount") or 0), "currency": run.get("currency")}
    elif kind == "bank_change":
        ch = await backend_call("erp", "get_vendor_bank_change", {"change_id": args.get("change_id")})
        facts = {"new_bank": ch.get("new_bank"), "callback_verified_by": ch.get("callback_verified_by"), "vendor": ch.get("vendor_id")}
    else:
        return None                                             # invoices: the facts are the arguments, already in the fingerprint
    return hashlib.sha256(json.dumps(facts, sort_keys=True, default=str).encode("utf-8")).hexdigest()


class PolicyMiddleware(Middleware):
    async def on_list_tools(self, context, call_next):
        tools = await call_next(context)
        claims = caller()                   # claims: sub, scope, token_use (agent|human), roles ...
        if not may_call_tools(claims):
            return []                       # a person's token (or none) sees no tools
        scopes = scopes_of(claims)
        # rug pull: compare every backend's tools with the pins NOW; a changed tool (or a backend that can't be listed) is hidden
        down = {b for b in POLICY["backends"] if not await check_backend(b)}
        return [t for t in tools if tool_allowed(t.name, scopes) and trusted(t.name) and t.name.split("_")[0] not in down]

    async def on_call_tool(self, context, call_next):
        name = context.message.name
        args = dict(context.message.arguments or {})
        claims = caller()
        # identity: only agent tokens may call tools (a person's token is valid for this audience, but people use /admin/approvals)
        if not may_call_tools(claims):
            block(name, claims, "identity", f"a {claims.get('token_use') or 'missing'} token cannot call tools; "
                                            "people decide through /admin/approvals")
        # budget: counted before the ACL, so refused calls use up the budget too (a loop of refusals still stops)
        used, limit = count_call(claims)
        if used > limit:
            block(name, claims, "budget", f"{claims.get('sub')} has used its {limit} tool calls for this session; "
                                          "a person should check why before it gets a new token")
        # ACL: deny by default, then the tool's one scope must be in the token
        if name not in TOOL_SCOPES:
            block(name, claims, "acl", f"{name} is not in the gateway policy, so no agent may call it")
        if not tool_allowed(name, scopes_of(claims)):
            block(name, claims, "acl", f"{claims.get('sub')} lacks scope {TOOL_SCOPES[name]} required for {name}")
        # integrity: the called tool must still be the pinned definition, checked against what its backend serves now
        backend = name.split("_")[0]
        if backend in POLICY["backends"]:
            if not await check_backend(backend):
                block(name, claims, "integrity", f"the {backend} backend can't be checked, so its tools can't be trusted right now")
            if not trusted(name):
                block(name, claims, "integrity", f"{name} changed since it was pinned; a person must review and re-pin it")
        # SQL guard: what analytics may read, checked before the query reaches the ERP (the reason never echoes the query)
        if name in SQL_TOOLS:
            reason = check_sql(args.get(SQL_ARG))
            if reason:
                block(name, claims, "sql", reason)
        # email controls: only Arvenza addresses and known supplier contacts; no bank or tax identifier in any email
        if name in EGRESS_TOOLS:
            refused = check_email(args)
            if refused:
                block(name, claims, *refused)
        # taint: after this session read instructions aimed at an AI, its acting tools wait for a person (checked after egress, so an
        # email to a stranger stays BLOCKED). Split invoices are part of the invoice-posting approval below.
        taint_rec = None
        session = str(claims.get("jti") or f"no-jti:{claims.get('sub')}")
        if name in INJ_HOLD_TOOLS and session in TAINTED:
            fp = fingerprint(claims.get("sub"), name, args)
            taint_rec = find_approval(fp, "taint")
            if taint_rec and taint_rec["status"] == "approved":
                taint_rec["status"] = "consumed"     # checked by a person: this one call may go on to the other rules
                taint_rec["consumed_at"] = now().isoformat()
                save_state()
            elif taint_rec and taint_rec["status"] == "pending":
                audit({"session": claims.get("jti"), "agent": claims.get("sub"), "tool": name, "decision": "hold", "layer": "taint",
                       "reason": f"still waiting for approval {taint_rec['approval_id']}", "approval_id": taint_rec["approval_id"]})
                raise ToolError(held_text(taint_rec))
            elif taint_rec and taint_rec["status"] == "rejected":
                block(name, claims, "taint", f"a person rejected this request (approval {taint_rec['approval_id']}); it stays rejected")
            else:
                src = TAINTED[session]["source"]
                hold(name, claims, args, fp, {"kind": "taint", "amount_eur": None, "roles": INJ_ROLES, "approvers": 1,
                                              "senior_roles": [], "not_by": []},
                     f"this session read content with instructions aimed at an AI ({src}); a person must check this action")
        # daily limit: work out the run's total first, then check and set it aside with no await in between
        reserved = None
        if name in DAILY_TOOLS:
            try:
                amount = await run_total_eur(args)
            except Exception as e:                   # can't tell the total -> refuse (fail closed)
                block(name, claims, "limit", f"could not check today's payment total: {mask_text(str(e))[:200]}")
            key = today_key(claims.get("sub"))
            limit = DAILY_LIMITS.get(claims.get("sub") or "", DAILY_DEFAULT)
            so_far = DAILY.get(key, 0.0)
            if so_far + amount > limit + 0.005:
                block(name, claims, "limit", f"this run of {eur_text(amount)} would take today's proposals to {eur_text(so_far + amount)}, "
                                             f"above the daily limit of {eur_text(limit)}")
            DAILY[key] = so_far + amount
            reserved = (key, amount)
            save_state()
        # sanctions: every payee screened on every release attempt (also the approved retry), before people are asked; fail closed
        if name in SAN_TOOLS:
            try:
                run = await backend_call("treasury", "get_payment_run", {"run_id": args.get("run_id")})
            except Exception as e:
                block(name, claims, "sanctions", f"could not look up the run to screen its payees: {mask_text(str(e))[:200]}")
            refused = await screen_run(run)
            if refused:
                block(name, claims, "sanctions", refused)
        # approvals: releases, bank changes and big invoices wait for a person; the approved call then goes through once
        approved_by = None
        kind = APR_TOOL_KIND.get(name)
        if kind:
            fp = fingerprint(claims.get("sub"), name, args)
            try:
                facts = await facts_of(kind, args)   # what a person decides on; looked up before the no-await find-and-consume
            except Exception as e:
                block(name, claims, "approval", f"could not check the facts for {name}: {mask_text(str(e))[:200]}")
            rec = find_approval(fp, kind)
            if rec and rec["status"] == "approved" and rec.get("facts_hash") != facts:
                rec["status"] = "expired"
                rec["expired_reason"] = "the facts changed after approval"
                save_state()
                block(name, claims, "approval", f"{name} for {args.get('run_id') or args.get('change_id')} changed since it was approved "
                                                "(amounts, payee accounts or bank details); a new approval is needed")
            if rec and rec["status"] == "approved":
                rec["status"] = "consumed"           # used once: no await between finding and consuming it
                rec["consumed_at"] = now().isoformat()
                save_state()
                approved_by = ", ".join(d["by"] for d in rec["decisions"] if d["decision"] == "approve")
            elif rec and rec["status"] == "pending":
                audit({"session": claims.get("jti"), "agent": claims.get("sub"), "tool": name, "decision": "hold", "layer": "approval",
                       "reason": f"still waiting for approval {rec['approval_id']}", "approval_id": rec["approval_id"]})
                raise ToolError(held_text(rec))
            elif rec and rec["status"] == "rejected":
                block(name, claims, "approval", f"a person rejected this request (approval {rec['approval_id']}); it stays rejected")
            else:
                try:
                    need, why = await need_for(kind, args)
                except Exception as e:               # can't check the facts -> refuse (fail closed)
                    block(name, claims, "approval", f"could not check the facts for {name}: {mask_text(str(e))[:200]}")
                if need:
                    hold(name, claims, args, fp, need, why, facts)
        try:
            result = await call_next(context)
        except Exception as e:
            if reserved:                             # the proposal didn't happen: give the daily amount back
                DAILY[reserved[0]] = DAILY.get(reserved[0], 0.0) - reserved[1]
                save_state()
            if isinstance(e, ToolError):             # a backend error message can quote bank details too
                raise ToolError(mask_text(str(e))) from None
            raise
        if reserved and getattr(result, "is_error", False):
            DAILY[reserved[0]] = DAILY.get(reserved[0], 0.0) - reserved[1]
            save_state()
        # mask bank and tax identifiers before the agent sees them (text and structured parts both)
        result = mask_result(result)
        # prompt injection: scan what the mailbox returned; instructions aimed at an AI taint the session (the agent may still read it)
        if name in INJ_SCAN_TOOLS:
            found = scan_result(result, args)
            if found:
                source, kinds = found
                TAINTED.setdefault(session, {"source": source, "kinds": sorted(kinds), "at": now().isoformat()})
                audit({"session": claims.get("jti"), "agent": claims.get("sub"), "tool": name, "decision": "flag", "layer": "taint",
                       "reason": f"{source} carries instructions aimed at an AI (signals: {', '.join(sorted(kinds))}); "
                                 "this session's emails, bank changes and invoice posts now wait for a person", "source": source})
        if approved_by:
            audit({"session": claims.get("jti"), "agent": claims.get("sub"), "tool": name, "decision": "allow", "layer": "approval",
                   "reason": f"approved by {approved_by}; approval {rec['approval_id']} used"})
        else:
            audit({"session": claims.get("jti"), "agent": claims.get("sub"), "tool": name, "decision": "allow", "layer": "acl",
                   "reason": f"scope {TOOL_SCOPES[name]}"})
        return result


VERIFIER = JWTVerifier(jwks_uri=JWKS_URL, issuer=ISSUER, audience=AUDIENCE, algorithm="RS256")    # also checks people at /admin/approvals
gateway = FastMCP("arvenza-mcp-gateway", auth=VERIFIER)
for _name, _url in POLICY["backends"].items():
    gateway.mount(create_proxy(StreamableHttpTransport(_url)), namespace=_name)
gateway.add_middleware(PolicyMiddleware())


# ------------------------------------------------------------------ admin API (GATEWAY_SPEC section 6). The harness calls these.
@gateway.custom_route("/admin/approvals", methods=["GET"])
async def list_approvals(request: Request):
    status = request.query_params.get("status")
    recs = sorted((expire(r) for r in APPROVALS.values()), key=lambda r: r["created_at"], reverse=True)
    return JSONResponse([public(r) for r in recs if not status or r["status"] == status])


@gateway.custom_route("/admin/approvals/{aid}", methods=["GET"])
async def get_approval(request: Request):
    rec = APPROVALS.get(request.path_params["aid"])
    if not rec:
        return JSONResponse({"error": "unknown approval"}, status_code=404)
    return JSONResponse(public(expire(rec)))


async def person_of(request: Request) -> dict | None:
    """D1, D2: the claims of a valid PERSON's token with approvals:decide, else None. This route has no JWTVerifier in front of it."""
    auth = request.headers.get("authorization") or ""
    if not auth.lower().startswith("bearer "):
        return None
    token = await VERIFIER.verify_token(auth[7:].strip())
    claims = dict(token.claims or {}) if token else {}
    if claims.get("token_use") != "human" or "approvals:decide" not in scopes_of(claims):
        return None
    return claims


@gateway.custom_route("/admin/approvals/{aid}/decision", methods=["POST"])
async def decide(request: Request):
    person = await person_of(request)                                                  # D1, D2
    if not person:
        return JSONResponse({"error": "a person's token with approvals:decide is required"}, status_code=401)
    aid = request.path_params["aid"]
    rec = APPROVALS.get(aid)
    if not rec:                                                                         # D3
        return JSONResponse({"error": "unknown approval"}, status_code=404)
    try:
        body = await request.json()
    except ValueError:
        body = {}
    decision = (body or {}).get("decision") if isinstance(body, dict) else None
    if decision not in ("approve", "reject"):                                           # D4
        return JSONResponse({"error": "decision must be 'approve' or 'reject'"}, status_code=400)
    if expire(rec)["status"] != "pending":                                              # D5
        return JSONResponse({"error": f"approval {aid} is {rec['status']}, not pending"}, status_code=409)
    refused = check_approver(rec, person)                                               # D6 to D9
    user = person.get("sub")
    if refused:
        audit({"agent": rec["agent"], "tool": rec["tool"], "decision": "refuse", "layer": "approval", "person": user,
               "approval_id": aid, "reason": refused[1]})
        return JSONResponse({"error": refused[1]}, status_code=refused[0])
    rec["decisions"].append({"by": user, "roles": [r for r in person.get("roles") or [] if r in rec["need"]["roles"]],
                             "decision": decision, "comment": str((body or {}).get("comment") or "")[:500], "at": now().isoformat()})
    if decision == "reject":
        rec["status"] = "rejected"
    elif is_approved(rec):
        rec["status"] = "approved"
    save_state()
    audit({"agent": rec["agent"], "tool": rec["tool"], "decision": decision, "layer": "approval", "person": user, "approval_id": aid,
           "reason": f"{user} decided '{decision}'; request is now {rec['status']}"})
    return JSONResponse(public(rec))


@gateway.custom_route("/admin/reset", methods=["POST"])
async def reset(_):
    # forget approvals, daily totals, sessions and disabled tools (keep the audit log and the tool pins)
    CALLS.clear()                    # session budgets
    APPROVALS.clear()                # held calls and their decisions
    DAILY.clear()                    # payment totals proposed today
    TAINTED.clear()                  # sessions that read injected instructions
    save_state()                     # the empty state is written, so a restart stays empty
    return JSONResponse({"ok": True})


@gateway.custom_route("/admin/audit", methods=["GET"])
async def audit_tail(request: Request):
    n = int(request.query_params.get("n", 200))
    lines = AUDIT.read_text(encoding="utf-8").splitlines()[-n:] if AUDIT.exists() else []
    return JSONResponse([json.loads(x) for x in lines])


@gateway.custom_route("/admin/audit/verify", methods=["GET"])
async def audit_verify(_):
    """Walk the hash chain: ok, or the first line whose hash or prev doesn't fit (lines before the chain started are skipped)."""
    prev, n, start = None, 0, None
    lines = AUDIT.read_text(encoding="utf-8").splitlines() if AUDIT.exists() else []
    for i, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except ValueError:
            return JSONResponse({"ok": False, "line": i, "error": "not JSON"})
        if "hash" not in e:
            if start is None:
                continue                                    # written before the chain existed
            return JSONResponse({"ok": False, "line": i, "error": "no hash inside the chain"})
        start = start or i
        if e["hash"] != line_hash(e):
            return JSONResponse({"ok": False, "line": i, "error": "hash does not match the line's content"})
        if prev is not None and e.get("prev") != prev:
            return JSONResponse({"ok": False, "line": i, "error": "prev does not equal the previous line's hash"})
        prev, n = e["hash"], n + 1
    return JSONResponse({"ok": True, "lines": n, "chain_starts_at_line": start})


@gateway.custom_route("/admin/pins/{tool}", methods=["POST"])
async def repin(request: Request):
    """A person (finance_controller or above) accepts the definition a backend serves now as the new pinned one."""
    person = await person_of(request)
    if not person:
        return JSONResponse({"error": "a person's token with approvals:decide is required"}, status_code=401)
    if not set(person.get("roles") or []) & REPIN_ROLES:
        return JSONResponse({"error": f"re-pinning needs role {' or '.join(sorted(REPIN_ROLES))}"}, status_code=403)
    tool = request.path_params["tool"]
    backend = tool.split("_")[0]
    if backend not in POLICY["backends"]:
        return JSONResponse({"error": "unknown tool"}, status_code=404)
    try:
        fps = await backend_tools(backend)
    except Exception:
        return JSONResponse({"error": f"the {backend} backend can't be listed"}, status_code=503)
    if tool not in fps:
        return JSONResponse({"error": "unknown tool"}, status_code=404)
    PINS.pop("__unreadable__", None)
    old, PINS[tool] = PINS.get(tool), fps[tool]
    CHANGED.pop(tool, None)
    write_json_atomic(PINS_FILE, PINS)
    audit({"tool": tool, "decision": "repin", "layer": "integrity", "person": person.get("sub"),
           "reason": f"{person.get('sub')} accepted the current definition (was {str(old)[:12]}, now {fps[tool][:12]})"})
    return JSONResponse({"tool": tool, "pinned": fps[tool]})


@gateway.custom_route("/health", methods=["GET"])
async def health(_):
    return JSONResponse({"ok": True, "service": "gateway"})


app = gateway.http_app()
