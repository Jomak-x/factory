"""Firstmate activity and plan staging for a configured Omnigent chat."""

import os
import re
import unicodedata
from typing import Annotated, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .firstmate_ledger import FleetActivity, read_fleet_activity
from .stage_mcp import Task, _stage

mcp = FastMCP("Firstmate for Factory")
SESSION_ID = re.compile(r"(?:conv_)?[0-9a-f]{32}")
PROHIBITED_PIPELINE = re.compile(r"\bno[\s_\u2010-\u2015-]+mistakes\b")
TASK_LIMIT = 6
REVIEW_LIMIT = 3
WINDOW_MINUTES = 30

Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Goal = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


class FirstmatePlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Title
    goal: Goal
    tasks: Annotated[list[Task], Field(min_length=1, max_length=TASK_LIMIT)]
    auto_flag: Literal["/auto"] | None = None


class ProposalReceipt(BaseModel):
    id: str
    revision: int = Field(ge=1)
    mode: Literal["plan", "auto"]
    state: Literal["planning"] = "planning"
    approval: Literal["Review in this chat's Factory panel"] = "Review in this chat's Factory panel"


def _bound_chat() -> str:
    source_session = os.environ.get("FACTORY_FIRSTMATE_SOURCE_SESSION", "")
    if not SESSION_ID.fullmatch(source_session):
        raise RuntimeError("An operator must bind this tool to an Omnigent chat.")
    return source_session


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def firstmate_fleet_status() -> FleetActivity:
    """Show recent reported events from the operator-configured Firstmate ledger.

    This receipt describes recent activity. A truncated result cannot establish
    fleet-wide state, and an incomplete tail will be readable after it finishes.
    """
    _bound_chat()
    return read_fleet_activity(os.environ.get("FACTORY_FIRSTMATE_LEDGER", ""))


@mcp.tool()
def stage_firstmate_plan(proposal: FirstmatePlan) -> ProposalReceipt:
    """Stage a dependency-aware Factory plan for the operator's review.

    Omit auto_flag for Plan mode. Pass the exact '/auto' flag only when the
    operator prefixed their request with it. An Auto proposal still requires
    the operator to approve its exact revision with Send off.
    """
    source_session = _bound_chat()

    tasks = [task.model_dump() for task in proposal.tasks]
    plan_text = "\n".join([
        proposal.title, proposal.goal,
        *(value for task in tasks for value in (task["key"], task["title"], task["description"])),
    ])
    if PROHIBITED_PIPELINE.search(unicodedata.normalize("NFKC", plan_text).casefold()):
        raise ValueError("The plan must use Factory's independent verification.")

    mode = "auto" if proposal.auto_flag == "/auto" else "plan"
    receipt = _stage({
        "title": proposal.title,
        "goal": proposal.goal,
        "mode": mode,
        "stack": mode == "auto",
        "source_session": source_session,
        "max_tasks": TASK_LIMIT,
        "max_rounds": REVIEW_LIMIT,
        "max_minutes": WINDOW_MINUTES,
        "tasks": tasks,
    })
    return ProposalReceipt(id=receipt.id, revision=receipt.revision, mode=mode)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
