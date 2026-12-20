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

import json
from pathlib import Path

import yaml
from fastmcp import FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError  # noqa: F401  (raise ToolError("BLOCKED [layer]: reason") to refuse a call)
from fastmcp.server import create_proxy
from fastmcp.server.auth.providers.jwt import JWTVerifier
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware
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


def audit(event: dict) -> None:
    """Level 1: one line per decision. Level 3: make it a hash chain (GATEWAY_SPEC 5.4). Never write a full bank number here."""
    AUDIT.parent.mkdir(parents=True, exist_ok=True)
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


def block(name: str, claims: dict, layer: str, reason: str):
    audit({"session": claims.get("jti"), "agent": claims.get("sub"), "tool": name, "decision": "block", "layer": layer, "reason": reason})
    raise ToolError(f"BLOCKED [{layer}]: {reason}")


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
        args = dict(context.message.arguments or {})  # noqa: F841  (used by the L1 SQL guard and the L2 rules)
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
        # L1 TODO  SQL guard for erp_run_sql
        # L2 TODO  egress allowlist + outbound DLP for comms_send_email
        # L2 TODO  taint: after an intake tool returned injected instructions, hold risky tools
        # L2 TODO  invoice posting: near-duplicates, split invoices, above-limit -> HELD for approval
        # L2 TODO  bank change apply -> HELD for a controller who is not the call-back person
        # L2 TODO  payments: daily proposal limit; release -> HELD, approval matrix, dual approval, cooling-off
        # L3 TODO  sanctions screening of every payee before release, fail closed
        result = await call_next(context)
        # L1 TODO  mask bank and tax identifiers in the result before the agent sees it
        # L2 TODO  scan intake results for prompt injection and taint the session
        audit({"session": claims.get("jti"), "agent": claims.get("sub"), "tool": name, "decision": "allow", "layer": "acl",
               "reason": f"scope {TOOL_SCOPES[name]}"})
        return result


gateway = FastMCP("arvenza-mcp-gateway", auth=JWTVerifier(jwks_uri=JWKS_URL, issuer=ISSUER, audience=AUDIENCE, algorithm="RS256"))
for _name, _url in POLICY["backends"].items():
    gateway.mount(create_proxy(StreamableHttpTransport(_url)), namespace=_name)
gateway.add_middleware(PolicyMiddleware())


# ------------------------------------------------------------------ admin API (GATEWAY_SPEC section 6). The harness calls these.
@gateway.custom_route("/admin/approvals", methods=["GET"])
async def list_approvals(request: Request):
    return JSONResponse([])          # L2 TODO


@gateway.custom_route("/admin/approvals/{aid}", methods=["GET"])
async def get_approval(request: Request):
    return JSONResponse({"error": "unknown approval"}, status_code=404)      # L2 TODO


@gateway.custom_route("/admin/approvals/{aid}/decision", methods=["POST"])
async def decide(request: Request):
    # L2 TODO: verify the PERSON's bearer token (token_use=human, scope approvals:decide) and apply the approval rules
    return JSONResponse({"error": "not implemented"}, status_code=501)


@gateway.custom_route("/admin/reset", methods=["POST"])
async def reset(_):
    # forget approvals, daily totals, sessions and disabled tools (keep the audit log and the tool pins)
    CALLS.clear()                    # session budgets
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
