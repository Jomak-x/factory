"""Bind Firstmate tools to the real chat and Auto to the user's explicit flag."""

import os
import re

from omnigent.policies.schema import PolicyEvent, PolicyResponse, request_user_text

from .firstmate_mcp import SESSION_ID

AUTO_FLAG = re.compile(r"^/auto(?:\s|$)")
AUTO_REQUESTED = "factory.firstmate.auto_requested"
STAGE_TOOLS = {"factory__stage_firstmate_plan", "stage_firstmate_plan"}
FLEET_TOOLS = {"factory__firstmate_fleet_status", "firstmate_fleet_status"}


def check_firstmate_scope(event: PolicyEvent) -> PolicyResponse:
    """Scope plan staging and fleet activity to the owner-configured chat."""
    phase = event.get("type")
    context = event.get("context") or {}
    chat = context.get("conversation_id") or ""
    bound = os.environ.get("FACTORY_FIRSTMATE_SOURCE_SESSION", "")
    in_scope = (
        SESSION_ID.fullmatch(bound) is not None
        and chat.removeprefix("conv_") == bound.removeprefix("conv_")
    )

    if phase == "request" and in_scope:
        auto = AUTO_FLAG.match(request_user_text(event.get("data")).lstrip()) is not None
        return {"result": "ALLOW", "state_updates": [
            {"key": AUTO_REQUESTED, "action": "set", "value": auto},
        ]}
    target = event.get("target")
    if phase != "tool_call" or target not in STAGE_TOOLS | FLEET_TOOLS:
        return {"result": "ALLOW"}
    if not in_scope:
        return {"result": "DENY", "reason": "Use the operator-bound Firstmate chat for this tool."}
    if target in FLEET_TOOLS:
        return {"result": "ALLOW"}

    data = event.get("data")
    arguments = data.get("arguments") if isinstance(data, dict) else None
    proposal = arguments.get("proposal") if isinstance(arguments, dict) else None
    if isinstance(proposal, dict) and proposal.get("auto_flag") == "/auto":
        if (event.get("session_state") or {}).get(AUTO_REQUESTED) is not True:
            return {"result": "DENY", "reason": "Start your request with /auto to stage an Auto plan."}
        return {"result": "ALLOW", "state_updates": [
            {"key": AUTO_REQUESTED, "action": "delete"},
        ]}
    return {"result": "ALLOW"}
