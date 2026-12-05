"""Mistral calls (chat completions with function calling).

Tracing: every call is a Langfuse generation with the model name and token usage; Langfuse prices it
from its model table, so cost per investigation shows up in Langfuse. stats["cost_usd"] stays 0 here
because the Mistral API does not return a price.
"""
import json
import os

from langfuse import get_client

try:
    from mistralai.client import Mistral  # mistralai >= 2
except ImportError:
    from mistralai import Mistral

LARGE = os.getenv("MISTRAL_LARGE_MODEL", "mistral-large-latest")   # orchestrator, investigator, decision
SMALL = os.getenv("MISTRAL_SMALL_MODEL", "mistral-small-latest")   # red agent, drafter

stats = {"cost_usd": 0.0, "calls": 0, "input_tokens": 0, "output_tokens": 0}
_client = None


def reset_stats():
    stats.update(cost_usd=0.0, calls=0, input_tokens=0, output_tokens=0)


def text_of(content):
    """Mistral reasoning models (e.g. Mistral Large 3) answer with [ThinkChunk, TextChunk, ...]: keep the text."""
    if content is None or isinstance(content, str):
        return content or ""
    return "".join(getattr(c, "text", "") or "" for c in content if getattr(c, "type", "text") == "text")


def _mistral():
    global _client
    if _client is None:
        _client = Mistral(api_key=os.environ["MISTRAL_API_KEY"])
    return _client


def _chat(messages, model, tools=None, json_mode=False):
    kwargs = {"model": model, "messages": messages, "temperature": 0.2}
    if tools:
        kwargs.update(tools=tools, tool_choice="auto")
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}
    with get_client().start_as_current_observation(as_type="generation", name="mistral", model=model,
                                                   input=messages) as gen:
        resp = _mistral().chat.complete(**kwargs)
        msg = resp.choices[0].message
        usage = {"input": resp.usage.prompt_tokens, "output": resp.usage.completion_tokens}
        gen.update(output=text_of(msg.content) if not msg.tool_calls else [tc.model_dump() for tc in msg.tool_calls],
                   usage_details=usage)
    stats["calls"] += 1
    stats["input_tokens"] += usage["input"]
    stats["output_tokens"] += usage["output"]
    return msg


def _parse_json(text):
    start, end = (text or "").find("{"), (text or "").rfind("}")
    return json.loads(text[start:end + 1]) if start >= 0 else {"answer": text}


def chat_json(system, user, model=LARGE):
    """One call that must answer in JSON."""
    msg = _chat([{"role": "system", "content": system}, {"role": "user", "content": user}], model, json_mode=True)
    return _parse_json(text_of(msg.content))


def run_tools(system, user, tools, impl, model=LARGE, max_turns=8):
    """Function-calling loop: the model calls our SQL tools until it answers in JSON.
    `tools` are the OpenAI-style schemas from tools.TOOL_SCHEMAS; `impl` maps name -> function."""
    lf = get_client()
    messages = [{"role": "system", "content": system + "\nWhen done, answer with a single JSON object only."},
                {"role": "user", "content": user}]
    with lf.start_as_current_observation(as_type="agent", name="mistral-tool-loop", input={"user": user}) as agent:
        for _ in range(max_turns):
            msg = _chat(messages, model, tools=tools)
            if not msg.tool_calls:
                out = _parse_json(text_of(msg.content) or "{}")
                agent.update(output=out)
                return out
            messages.append({"role": "assistant", "content": text_of(msg.content),
                             "tool_calls": [tc.model_dump() for tc in msg.tool_calls]})
            for tc in msg.tool_calls:
                name = tc.function.name
                args = tc.function.arguments
                args = json.loads(args or "{}") if isinstance(args, str) else (args or {})
                with lf.start_as_current_observation(as_type="tool", name=name, input=args) as obs:
                    try:
                        result = impl[name](**args)
                        obs.update(output=result)
                    except Exception as exc:  # the model sees the error and can retry
                        result = {"error": f"{type(exc).__name__}: {exc}"}
                        obs.update(level="ERROR", status_message=result["error"])
                messages.append({"role": "tool", "name": name, "tool_call_id": tc.id,
                                 "content": json.dumps(result, default=str)[:12000]})
        out = {"answer": "stopped: too many tool calls"}
        agent.update(output=out, level="WARNING")
        return out
