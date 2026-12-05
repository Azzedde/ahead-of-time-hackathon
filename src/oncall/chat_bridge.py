"""OpenAI-compatible chat endpoint for LibreChat: the On-call and Chaos agents with the MCP tools of mcp_server.py.

    python -m oncall.chat_bridge            # http://127.0.0.1:8766/v1

LibreChat lists two models from it (librechat.yaml, endpoint "Fire drill"):
  - oncall: a senior SRE teammate with the MCP tools of mcp_server.py
  - chaos:  the red agent's front door; it can only call start_drill

LLM_PROVIDER=mistral (default): mistral_chat.py, Mistral function calling (oncall: MISTRAL_LARGE_MODEL,
chaos: MISTRAL_SMALL_MODEL). LLM_PROVIDER=claude: the Claude Agent SDK (requirements-claude.txt).

Safety: approve_action runs only when the human's latest message explicitly approves or rejects;
otherwise the call is refused and the agent must ask.

Tracing: one Langfuse trace per chat turn (session = LibreChat conversation, user = LibreChat user).
Each model call is a generation; the MCP server nests its tool observations under this trace.
"""
import json
import os
import re
import sys
import time
import uuid
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

PROVIDER = os.getenv("LLM_PROVIDER", "mistral").lower()
if PROVIDER == "claude":
    from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, PermissionResultAllow,  # noqa: E402
                                  PermissionResultDeny, ResultMessage, StreamEvent, TextBlock, ToolUseBlock, query)
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import JSONResponse, StreamingResponse  # noqa: E402
from langfuse import get_client, propagate_attributes  # noqa: E402
from opentelemetry import context as otel_context  # noqa: E402

# Intended: read-only tools are pre-allowed; only approve_action goes through can_use_tool.
warnings.filterwarnings("ignore", message="can_use_tool will not be invoked")

MCP_URL = os.getenv("ONCALL_MCP_URL", "http://127.0.0.1:8765/mcp")
SESSIONS_FILE = Path(__file__).resolve().parents[2] / ".bridge_sessions.json"
lf = get_client()

PROMPTS = Path(__file__).resolve().parents[2] / "prompts"


def _prompt(name):
    """prompts/<name>.md without its leading HTML comment (the same text the LibreChat agents use)."""
    text = (PROMPTS / f"{name}.md").read_text()
    return text.split("-->", 1)[1].strip() if text.startswith("<!--") else text.strip()


AGENTS = {
    "oncall": {
        "label": "On-call",
        "model": os.getenv("CLAUDE_LARGE_MODEL", "claude-sonnet-5-5"),
        "tools": ["incident_brief", "investigate", "options", "band_series", "propose_action", "verify",
                  "referee", "evidence_board", "approve_action"],
        "system": _prompt("oncall"),
    },
    "chaos": {
        "label": "Chaos",
        "model": os.getenv("CLAUDE_SMALL_MODEL", "claude-sonnet-5-5"),
        "tools": ["start_drill"],
        "system": _prompt("chaos"),
    },
}

APPROVAL_RE = re.compile(r"\b(approve[ds]?|approval granted|go ahead|do it|ship it|reject(ed)?|don'?t do it|deny|denied)\b",
                         re.IGNORECASE)


def _load_sessions():
    try:
        return json.loads(SESSIONS_FILE.read_text())
    except Exception:
        return {}


def _save_session(key, session_id):
    data = _load_sessions()
    data[key] = session_id
    SESSIONS_FILE.write_text(json.dumps(data))


def _text(message):
    content = message.get("content") or ""
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return str(content)


def _usage_details(usage):
    u = usage or {}
    return {k: int(u.get(src) or 0) for k, src in (("input", "input_tokens"), ("output", "output_tokens"),
                                                    ("cache_read_input_tokens", "cache_read_input_tokens"),
                                                    ("cache_creation_input_tokens", "cache_creation_input_tokens"))}


async def run_turn(agent_key, body, headers):
    """Yields text chunks for one chat turn."""
    agent = AGENTS[agent_key]
    msgs = body.get("messages") or []
    users = [m for m in msgs if m.get("role") == "user"]
    user_text = _text(users[-1]) if users else ""
    conv = headers.get("x-conversation-id") or ""
    conv = "" if conv.startswith("{{") else conv
    user_id = headers.get("x-librechat-user-id") or ""
    user_id = "" if user_id.startswith("{{") else user_id

    if PROVIDER == "mistral":
        from oncall import mistral_chat
        history = [{"role": m["role"], "content": _text(m)} for m in msgs if m.get("role") in ("user", "assistant")]
        otel_token = otel_context.attach(otel_context.Context())
        try:
            async for piece in mistral_chat.run_turn(agent_key, agent, history, user_text, MCP_URL, APPROVAL_RE,
                                                     conv, user_id):
                yield piece
        except Exception as exc:
            yield f"\n\n**Agent error:** {type(exc).__name__}: {exc}"
        finally:
            otel_context.detach(otel_token)
        return

    session_key = f"{agent_key}:{conv}" if conv else ""
    resume = _load_sessions().get(session_key) if session_key else None

    prompt = user_text
    if not resume and len(msgs) > 1:  # no stored session (new bridge process): replay the visible history
        history = "\n".join(f"{m['role']}: {_text(m)}" for m in msgs[:-1] if m.get("role") in ("user", "assistant"))
        prompt = f"Conversation so far:\n{history}\n\nLatest message from the user:\n{user_text}"

    async def can_use_tool(tool_name, tool_input, context):
        if tool_name.endswith("__approve_action") and not APPROVAL_RE.search(user_text):
            return PermissionResultDeny(message="Blocked: the human has not explicitly approved or rejected in their "
                                                "latest message. Ask them to approve the pending decision.")
        return PermissionResultAllow()

    async def prompt_stream():  # streaming input mode is required for can_use_tool
        yield {"type": "user", "message": {"role": "user", "content": prompt}}

    # A true root span: start from an empty OpenTelemetry context, so neither an ambient server span nor a
    # trace_context stub (which carries a random, never-exported parent id) becomes this turn's parent.
    otel_token = otel_context.attach(otel_context.Context())
    try:
        async for piece in _traced_turn(lf, agent, agent_key, user_text, prompt, prompt_stream, can_use_tool,
                                        conv, user_id, session_key, resume):
            yield piece
    finally:
        otel_context.detach(otel_token)
    lf.flush()


async def _traced_turn(lf, agent, agent_key, user_text, prompt, prompt_stream, can_use_tool, conv, user_id,
                       session_key, resume):
    with propagate_attributes(session_id=conv or None, user_id=user_id or None, trace_name=f"{agent_key}-chat-turn",
                              tags=["librechat", agent_key]):
        with lf.start_as_current_observation(as_type="agent", name=f"{agent_key}-chat-turn", input=user_text,
                                             metadata={"agent": agent["label"], "resumed_session": bool(resume)}) as root:
            mcp_headers = {"x-session-id": conv, "x-langfuse-trace-id": root.trace_id,
                           "x-langfuse-parent-id": root.id}
            allowed = [f"mcp__oncall__{t}" for t in agent["tools"] if t != "approve_action"]
            options = ClaudeAgentOptions(
                model=agent["model"], system_prompt=agent["system"], tools=[], setting_sources=[],
                mcp_servers={"oncall": {"type": "http", "url": MCP_URL, "headers": mcp_headers}},
                strict_mcp_config=True, allowed_tools=allowed, can_use_tool=can_use_tool,
                resume=resume, include_partial_messages=True, max_turns=25, cwd=str(Path.cwd()))
            transcript = [{"role": "system", "content": agent["system"][:400] + "..."},
                          {"role": "user", "content": prompt}]
            final_parts, result = [], None
            try:
                async for m in query(prompt=prompt_stream(), options=options):
                    if isinstance(m, StreamEvent):
                        ev = m.event or {}
                        if ev.get("type") == "content_block_delta" and ev.get("delta", {}).get("type") == "text_delta":
                            yield ev["delta"]["text"]
                    elif isinstance(m, AssistantMessage):
                        text = "".join(b.text for b in m.content if isinstance(b, TextBlock))
                        calls = [{"id": b.id, "name": b.name.split("__")[-1], "arguments": b.input}
                                 for b in m.content if isinstance(b, ToolUseBlock)]
                        out = {"role": "assistant", "content": text, **({"tool_calls": calls} if calls else {})}
                        with lf.start_as_current_observation(as_type="generation", name="claude-turn", model=m.model,
                                                             input=list(transcript)) as gen:
                            gen.update(output=out, usage_details=_usage_details(m.usage))
                        transcript.append(out)
                        if text:
                            final_parts.append(text)
                        for c in calls:
                            yield f"\n\n*→ {c['name']}*\n\n"
                    elif isinstance(m, ResultMessage):
                        result = m
            except Exception as exc:
                root.update(level="ERROR", status_message=f"{type(exc).__name__}: {exc}")
                yield f"\n\n**Agent error:** {type(exc).__name__}: {exc}"
                return
            if result is not None:
                if session_key and result.session_id:
                    _save_session(session_key, result.session_id)
                root.update(output="\n\n".join(final_parts) or result.result,
                            cost_details={"total": result.total_cost_usd or 0.0},
                            metadata={"num_turns": result.num_turns, "duration_ms": result.duration_ms,
                                      "claude_cost_usd_api_equivalent": result.total_cost_usd,
                                      "permission_denials": [str(d) for d in (result.permission_denials or [])]})
                if result.is_error:
                    yield f"\n\n**Agent stopped:** {result.subtype} {result.errors or ''}"


app = FastAPI()


@app.get("/v1/models")
def models():
    return {"object": "list", "data": [{"id": k, "object": "model", "owned_by": "oncall-firedrill"} for k in AGENTS]}


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    agent_key = body.get("model") if body.get("model") in AGENTS else "oncall"
    cid, created = f"chatcmpl-{uuid.uuid4().hex}", int(time.time())
    base = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": agent_key}
    headers = {k.lower(): v for k, v in request.headers.items()}

    if not body.get("stream"):
        parts = [p async for p in run_turn(agent_key, body, headers)]
        return JSONResponse({"id": cid, "object": "chat.completion", "created": created, "model": agent_key,
                             "choices": [{"index": 0, "finish_reason": "stop",
                                          "message": {"role": "assistant", "content": "".join(parts)}}]})

    async def sse():
        yield "data: " + json.dumps({**base, "choices": [{"index": 0, "delta": {"role": "assistant"}}]}) + "\n\n"
        async for piece in run_turn(agent_key, body, headers):
            yield "data: " + json.dumps({**base, "choices": [{"index": 0, "delta": {"content": piece}}]}) + "\n\n"
        yield "data: " + json.dumps({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}) + "\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(sse(), media_type="text/event-stream")


def main():
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.getenv("BRIDGE_PORT", "8766")))


if __name__ == "__main__":
    main()
