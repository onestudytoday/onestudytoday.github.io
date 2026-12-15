"""
One way to ask the model for structured output, shared by every caller.

WHY THIS FILE EXISTS. draft.py and interest.py each built their own
`messages.create(...)` call, and both forced the model to call a named tool:

    tool_choice={"type": "tool", "name": ...}

That is the documented way to get JSON back from older models, and it is
REJECTED by the newest ones. On 15 Dec, after the retired claude-sonnet-4-5
was replaced with claude-sonnet-5-5, every draft failed with

    400 tool_choice: type "tool" and "any" are not supported for this model.

Per the API docs, Sonnet 5.5, Opus 5.5 and the 5.1/5.2 Fable and Mythos models
accept only `auto` and `none`. Earlier models - including claude-sonnet-5, the
default now - accept a forced tool.

So this tries the forced call, and if the model refuses that request SHAPE it
retries once with `auto` and an explicit instruction to call the tool. The
retry is what makes a `DRAFT_MODEL` override to a newer model work without
another code change; the forced call stays first because, where it is
accepted, it is the only form that GUARANTEES a tool call.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

# Thinking counts against max_tokens on the newer models, and the forced call
# skips thinking while the `auto` retry does not. A budget sized for a bare
# tool call (the clipping chooser asks for 600) can be spent before the tool
# call starts, so the retry gets at least this much.
AUTO_MIN_TOKENS = 8000


def forced_choice_rejected(e: BaseException) -> bool:
    """Did the API refuse the forced tool_choice itself (not the content)?"""
    msg = str(e)
    return (getattr(e, "status_code", None) == 400 or "400" in msg[:6]) \
        and "tool_choice" in msg and "not supported" in msg


def tool_input(resp: Any, name: str) -> Optional[Dict[str, Any]]:
    """The named tool's input from a response, or None.

    Read by block TYPE, never by position: on models with thinking on by
    default a response can open with thinking blocks, and content[0] is then
    not the tool call.
    """
    for block in getattr(resp, "content", None) or []:
        if getattr(block, "type", None) == "tool_use" \
                and getattr(block, "name", name) == name:
            return block.input
    return None


def call_tool(client: Any, model: str, system: str, user: str,
              schema: Dict[str, Any], max_tokens: int = 3000) -> Dict[str, Any]:
    """Ask the model to answer by calling `schema`. Returns the tool input.

    Raises RuntimeError if no tool call comes back, and lets every other API
    error through unchanged so the caller can tell an account-wide failure
    (retired model, bad key) from a per-paper one.
    """
    name = schema["name"]
    try:
        resp = client.messages.create(
            model=model, max_tokens=max_tokens, system=system,
            tools=[schema],
            tool_choice={"type": "tool", "name": name},
            messages=[{"role": "user", "content": user}],
        )
    except Exception as e:
        if not forced_choice_rejected(e):
            raise
        resp = client.messages.create(
            model=model, max_tokens=max(max_tokens, AUTO_MIN_TOKENS),
            system=system, tools=[schema],
            tool_choice={"type": "auto"},
            messages=[{"role": "user", "content": (
                f"{user}\n\nRespond ONLY by calling the `{name}` tool, "
                f"exactly once. Do not answer in plain text.")}],
        )
    out = tool_input(resp, name)
    if out is None:
        raise RuntimeError(f"Model did not return the {name} tool call.")
    return out
