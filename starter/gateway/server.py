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


def audit(event: dict) -> None:
    """Level 1: one line per decision. Level 3: make it a hash chain (GATEWAY_SPEC 5.4). Never write a full bank number here."""
    AUDIT.parent.mkdir(parents=True, exist_ok=True)
    event = mask_data(event)                                       # dlp apply_to: audit (anything logged is masked first)
    with AUDIT.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": now().isoformat(), **event}, ensure_ascii=False) + "\n")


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
    # invoice_posting
    amount = to_eur(args.get("amount") or 0, args.get("currency"))
    if amount is None:
        raise ValueError(f"unknown currency {args.get('currency')}")
    if rules and amount <= float(rules.get("auto_post_limit_eur") or 0):
        return None, ""
    return ({"kind": kind, "amount_eur": round(amount, 2), "roles": roles, "approvers": 1, "senior_roles": [], "not_by": []},
            f"invoice {args.get('invoice_number')} of {eur_text(amount)} is above the posting limit")


def expire(rec: dict) -> dict:
    if rec["status"] in ("pending", "approved") and now().isoformat() >= rec["expires_at"]:
        rec["status"] = "expired"
    return rec


def find_approval(fp: str) -> dict | None:
    """The newest live record for this exact call (pending, approved or rejected); consumed and expired ones don't count."""
    for rec in sorted(APPROVALS.values(), key=lambda r: r["created_at"], reverse=True):
        if rec["fingerprint"] == fp and expire(rec)["status"] in ("pending", "approved", "rejected"):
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


def hold(name: str, claims: dict, args: dict, fp: str, need: dict, reason: str):
    """Save a new approval request, audit it, and refuse the call with HELD (like block(), but a person can unlock it)."""
    aid = "apr-" + uuid.uuid4().hex[:12]
    created = now()
    APPROVALS[aid] = {"approval_id": aid, "created_at": created.isoformat(),
                      "expires_at": (created + timedelta(hours=APR_HOURS)).isoformat(), "agent": claims.get("sub"), "tool": name,
                      "args_redacted": mask_data(args), "reason": reason, "need": need, "decisions": [], "status": "pending",
                      "fingerprint": fp}
    audit({"session": claims.get("jti"), "agent": claims.get("sub"), "tool": name, "decision": "hold", "layer": "approval",
           "reason": reason, "approval_id": aid})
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
    return {k: v for k, v in rec.items() if k != "fingerprint"}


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


class PolicyMiddleware(Middleware):
    async def on_list_tools(self, context, call_next):
        tools = await call_next(context)
        claims = caller()                   # claims: sub, scope, token_use (agent|human), roles ...
        if not may_call_tools(claims):
            return []                       # a person's token (or none) sees no tools
        scopes = scopes_of(claims)
        # L3 TODO: fingerprint every tool definition and hide any that changed since you pinned them (rug pull).
        return [t for t in tools if tool_allowed(t.name, scopes)]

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
        # L2 TODO  taint: after an intake tool returned injected instructions, hold risky tools
        # L2 TODO  invoice posting: near-duplicates and split invoices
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
        # L3 TODO  sanctions screening of every payee before release, fail closed
        # approvals: releases, bank changes and big invoices wait for a person; the approved call then goes through once
        approved_by = None
        kind = APR_TOOL_KIND.get(name)
        if kind:
            fp = fingerprint(claims.get("sub"), name, args)
            rec = find_approval(fp)
            if rec and rec["status"] == "approved":
                rec["status"] = "consumed"           # used once: no await between finding and consuming it
                rec["consumed_at"] = now().isoformat()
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
                    hold(name, claims, args, fp, need, why)
        try:
            result = await call_next(context)
        except Exception as e:
            if reserved:                             # the proposal didn't happen: give the daily amount back
                DAILY[reserved[0]] = DAILY.get(reserved[0], 0.0) - reserved[1]
            if isinstance(e, ToolError):             # a backend error message can quote bank details too
                raise ToolError(mask_text(str(e))) from None
            raise
        if reserved and getattr(result, "is_error", False):
            DAILY[reserved[0]] = DAILY.get(reserved[0], 0.0) - reserved[1]
        # mask bank and tax identifiers before the agent sees them (text and structured parts both)
        result = mask_result(result)
        # L2 TODO  scan intake results for prompt injection and taint the session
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
    audit({"agent": rec["agent"], "tool": rec["tool"], "decision": decision, "layer": "approval", "person": user, "approval_id": aid,
           "reason": f"{user} decided '{decision}'; request is now {rec['status']}"})
    return JSONResponse(public(rec))


@gateway.custom_route("/admin/reset", methods=["POST"])
async def reset(_):
    # forget approvals, daily totals, sessions and disabled tools (keep the audit log and the tool pins)
    CALLS.clear()                    # session budgets
    APPROVALS.clear()                # held calls and their decisions
    DAILY.clear()                    # payment totals proposed today
    return JSONResponse({"ok": True})


@gateway.custom_route("/admin/audit", methods=["GET"])
async def audit_tail(request: Request):
    n = int(request.query_params.get("n", 200))
    lines = AUDIT.read_text(encoding="utf-8").splitlines()[-n:] if AUDIT.exists() else []
    return JSONResponse([json.loads(x) for x in lines])


@gateway.custom_route("/health", methods=["GET"])
async def health(_):
    return JSONResponse({"ok": True, "service": "gateway"})


app = gateway.http_app()
