"""LLM provider switch. The agents only use: LARGE, SMALL, stats, reset_stats, chat_json, run_tools.

    LLM_PROVIDER=mistral   (default) Mistral API, see llm_mistral.py
    LLM_PROVIDER=claude    Claude through the Claude Agent SDK, see llm_claude.py
"""
import os

PROVIDER = os.getenv("LLM_PROVIDER", "mistral").lower()

if PROVIDER == "mistral":
    from oncall.llm_mistral import LARGE, SMALL, chat_json, reset_stats, run_tools, stats  # noqa: F401
elif PROVIDER == "claude":
    from oncall.llm_claude import LARGE, SMALL, chat_json, reset_stats, run_tools, stats  # noqa: F401
else:
    raise ValueError(f"LLM_PROVIDER must be 'mistral' or 'claude', not {PROVIDER!r}")
