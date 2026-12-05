"""Chat turns on Mistral (LLM_PROVIDER=mistral): function calling against the on-call MCP server.

Used by chat_bridge.py, so LibreChat sees the same two models (oncall, chaos), the same prompts and tools.
Safety: approve_action runs only when the human's latest message explicitly approves or rejects.
Tracing: one Langfuse trace per chat turn; each Mistral call is a generation with token usage (Langfuse prices it),
and the MCP server nests its tool observations under the same trace.
"""
import json
import os

from langfuse import get_client, propagate_attributes
from mcp import ClientSession
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mistralai.client import Mistral

from oncall.llm_mistral import text_of

MODELS = {"oncall": os.getenv("MISTRAL_LARGE_MODEL", "mistral-large-latest"),
          "chaos": os.getenv("MISTRAL_SMALL_MODEL", "mistral-small-latest")}
MAX_STEPS = 25
_client = None


def _mistral():
    global _client
    if _client is None:
        _client = Mistral(api_key=os.environ["MISTRAL_API_KEY"])
    return _client


def _tool_text(result):
    parts = [getattr(c, "text", "") for c in (getattr(result, "content", None) or [])]
    text = "\n".join(p for p in parts if p) or json.dumps(getattr(result, "structured_content", None), default=str)
    return text[:20000]


async def run_turn(agent_key, agent, history, user_text, mcp_url, approval_re, conv, user_id):
    """Yields text chunks for one chat turn. `history` is LibreChat's [{role, content}] list (text only)."""
    lf = get_client()
    model = MODELS[agent_key]
    with propagate_attributes(session_id=conv or None, user_id=user_id or None, trace_name=f"{agent_key}-chat-turn",
                              tags=["librechat", agent_key, "mistral"]):
        with lf.start_as_current_observation(as_type="agent", name=f"{agent_key}-chat-turn", input=user_text,
                                             metadata={"agent": agent["label"], "provider": "mistral"}) as root:
            headers = {"x-session-id": conv, "x-langfuse-trace-id": root.trace_id, "x-langfuse-parent-id": root.id}
            http = create_mcp_http_client(headers=headers)
            async with http, streamable_http_client(mcp_url, http_client=http) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    listed = (await session.list_tools()).tools
                    tools = [{"type": "function", "function": {"name": t.name, "description": t.description or "",
                                                               "parameters": t.input_schema}}
                             for t in listed if t.name in agent["tools"]]
                    messages = [{"role": "system", "content": agent["system"]}, *history]
                    final = ""
                    for _ in range(MAX_STEPS):
                        with lf.start_as_current_observation(as_type="generation", name="mistral-turn", model=model,
                                                             input=list(messages)) as gen:
                            resp = await _mistral().chat.complete_async(model=model, messages=messages, tools=tools,
                                                                        tool_choice="auto", temperature=0.2)
                            msg = resp.choices[0].message
                            calls = msg.tool_calls or []
                            gen.update(output={"content": text_of(msg.content),
                                               "tool_calls": [c.model_dump() for c in calls]},
                                       usage_details={"input": resp.usage.prompt_tokens,
                                                      "output": resp.usage.completion_tokens})
                        if not calls:
                            final = text_of(msg.content)
                            yield final
                            break
                        messages.append({"role": "assistant", "content": text_of(msg.content),
                                         "tool_calls": [c.model_dump() for c in calls]})
                        for c in calls:
                            name, args = c.function.name, c.function.arguments
                            args = json.loads(args or "{}") if isinstance(args, str) else (args or {})
                            yield f"\n\n*→ {name}*\n\n"
                            if name == "approve_action" and not approval_re.search(user_text):
                                text = ("Blocked: the human has not explicitly approved or rejected in their latest "
                                        "message. Ask them to approve the pending decision.")
                            else:
                                text = _tool_text(await session.call_tool(name, args))
                            messages.append({"role": "tool", "name": name, "tool_call_id": c.id, "content": text})
                    else:
                        final = "Stopped: too many tool calls."
                        yield final
            root.update(output=final)
    lf.flush()
