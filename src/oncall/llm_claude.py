"""Claude calls through the Claude Agent SDK (runs on the local Claude Code login, e.g. a Pro/Max plan).

Same interface as before (chat_json, run_tools), so the agents in blue_team.py / red_team.py don't change.
Tracing: every Claude turn is a Langfuse generation (model, tokens, API-equivalent cost); every SQL tool
call the model makes is a Langfuse `tool` observation nested beside it. Math stays in the SQL tools.

Cost: ResultMessage.total_cost_usd is what the same tokens would cost on the API. On a subscription
it is not billed per call; we still record it so "cost per investigation" is comparable.
"""
import asyncio
import concurrent.futures
import contextvars
import json
import os

from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ResultMessage, TextBlock, ToolUseBlock,
                              create_sdk_mcp_server, query, tool)
from langfuse import get_client

LARGE = os.getenv("CLAUDE_LARGE_MODEL", "claude-sonnet-5-5")   # orchestrator, investigator, decision
SMALL = os.getenv("CLAUDE_SMALL_MODEL", "claude-sonnet-5-5")   # red agent, drafter

stats = {"cost_usd": 0.0, "calls": 0}


def reset_stats():
    stats["cost_usd"], stats["calls"] = 0.0, 0


def _run(coro):
    """Run a coroutine to completion from sync code, even inside a running event loop
    (the MCP server). A worker thread gets its own loop; the Langfuse context is copied along."""
    ctx = contextvars.copy_context()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(ctx.run, asyncio.run, coro).result()


def _usage_details(usage):
    u = usage or {}
    return {k: int(u.get(src) or 0) for k, src in (("input", "input_tokens"), ("output", "output_tokens"),
                                                    ("cache_read_input_tokens", "cache_read_input_tokens"),
                                                    ("cache_creation_input_tokens", "cache_creation_input_tokens"))}


def _options(system, model, mcp_servers=None, allowed_tools=None, max_turns=1):
    return ClaudeAgentOptions(
        model=model, system_prompt=system, tools=[],          # no built-in Claude Code tools (no shell, no files)
        setting_sources=[],                                      # ignore local CLAUDE.md / settings
        mcp_servers=mcp_servers or {}, allowed_tools=allowed_tools or [], strict_mcp_config=True,
        max_turns=max_turns, cwd=os.getcwd())


async def _converse(system, user, model, mcp_servers=None, allowed_tools=None, max_turns=1):
    """One Agent SDK query. Each assistant turn becomes a Langfuse generation."""
    lf = get_client()
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    final, result = "", None
    async for m in query(prompt=user, options=_options(system, model, mcp_servers, allowed_tools, max_turns)):
        if isinstance(m, AssistantMessage):
            text = "".join(b.text for b in m.content if isinstance(b, TextBlock))
            calls = [{"id": b.id, "name": b.name.split("__")[-1], "arguments": b.input}
                     for b in m.content if isinstance(b, ToolUseBlock)]
            out = {"role": "assistant", "content": text, **({"tool_calls": calls} if calls else {})}
            with lf.start_as_current_observation(as_type="generation", name="claude-turn", model=m.model,
                                                 input=list(messages)) as gen:
                gen.update(output=out, usage_details=_usage_details(m.usage))
            messages.append(out)
            if text:
                final = text
        elif isinstance(m, ResultMessage):
            result = m
    if result is not None:
        stats["calls"] += 1
        stats["cost_usd"] += result.total_cost_usd or 0.0
        if result.is_error:
            raise RuntimeError(f"Claude call failed: {result.subtype} {result.errors or result.result}")
        final = result.result or final
    return final, result


def _parse_json(text):
    start, end = (text or "").find("{"), (text or "").rfind("}")
    if start < 0:
        return {"answer": text}
    return json.loads(text[start:end + 1])


def _record_cost(obs, result):
    if result is not None:
        obs.update(cost_details={"total": result.total_cost_usd or 0.0},
                   metadata={"num_turns": result.num_turns, "duration_ms": result.duration_ms,
                             "cost_basis": "API-equivalent; subscription calls are not billed per call"})


def chat_json(system, user, model=LARGE):
    """One call that must answer in JSON."""
    lf = get_client()
    with lf.start_as_current_observation(as_type="span", name="claude-json", input={"user": user}) as span:
        text, result = _run(_converse(system + "\nAnswer with a single JSON object only, no prose.", user, model))
        out = _parse_json(text)
        span.update(output=out)
        _record_cost(span, result)
    return out


def run_tools(system, user, tools, impl, model=LARGE, max_turns=8):
    """Tool loop: Claude calls our SQL tools (in-process MCP server) until it answers in JSON.
    `tools` are the OpenAI-style schemas from tools.TOOL_SCHEMAS; `impl` maps name -> function."""
    lf = get_client()

    def make(schema):
        fn = schema["function"]
        name = fn["name"]

        @tool(name, fn["description"], fn["parameters"], annotations={"readOnlyHint": True})
        async def handler(args):
            with lf.start_as_current_observation(as_type="tool", name=name, input=args) as obs:
                try:
                    res = impl[name](**args)
                except Exception as exc:
                    obs.update(level="ERROR", status_message=str(exc))
                    return {"content": [{"type": "text", "text": f"error: {exc}"}], "is_error": True}
                obs.update(output=res)
            return {"content": [{"type": "text", "text": json.dumps(res, default=str)[:12000]}]}
        return handler

    server = create_sdk_mcp_server("sql", tools=[make(s) for s in tools])
    allowed = [f"mcp__sql__{s['function']['name']}" for s in tools]
    with lf.start_as_current_observation(as_type="agent", name="claude-tool-loop", input={"user": user}) as agent:
        text, result = _run(_converse(system + "\nWhen done, answer with a single JSON object only.", user, model,
                                      mcp_servers={"sql": server}, allowed_tools=allowed, max_turns=max_turns))
        out = _parse_json(text)
        agent.update(output=out)
        _record_cost(agent, result)
    return out
