"""A stage-only MCP tool for an operator-approved Omnigent planning profile."""
import json
import os
import re
from typing import Annotated, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field

mcp = FastMCP("Factory planning handoff")
ARG_LIMIT = 16_384
RESULT_LIMIT = 4_096
Modes = Literal["plan", "pr", "auto"]


class Task(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: Annotated[str, Field(min_length=1, max_length=32, pattern=r"^[a-z][a-z0-9-]{0,31}$")]
    title: Annotated[str, Field(min_length=1, max_length=100)]
    description: Annotated[str, Field(min_length=1, max_length=4_000)]
    depends: list[str] = Field(default_factory=list, max_length=12)
    write_paths: list[str] | None = Field(None, max_length=16, description="Repository files and directories the task will edit")


class StagedPlan(BaseModel):
    id: str
    revision: int = Field(ge=1)
    url: str
    state: Literal["planning"] = "planning"


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _origin(parts):
    return parts.scheme, parts.hostname, parts.port


def _native_approval_page():
    native = os.environ.get("FACTORY_APPROVAL_PAGE", "").strip()
    if not native:
        return None
    page = urlsplit(native)
    if (
        not page.hostname or page.username or page.password or page.query or page.fragment
        or not page.path.endswith("/extensions/jomak.factory-board/home")
        or not (page.scheme == "https" or (
            page.scheme == "http" and page.hostname in {"127.0.0.1", "::1", "localhost"}
        ))
    ):
        raise ValueError("Invalid operator-configured Omnigent approval address.")
    return page


def _approval_address(staged: StagedPlan, factory_url: str, factory_parts) -> str:
    address = urljoin(f"{factory_url}/", staged.url)
    review = urlsplit(address)
    if review.username or review.password or _origin(review) != _origin(factory_parts):
        raise ValueError("unexpected staging address")
    page = _native_approval_page()
    if not page:
        return address
    if not re.fullmatch(r"[a-f0-9]{12}", staged.id):
        raise ValueError("invalid staged project ID for native approval")
    return urlunsplit((page.scheme, page.netloc, page.path, urlencode({"project": staged.id}), ""))


def _stage(payload: dict) -> StagedPlan:
    factory_url = os.environ.get("FACTORY_URL", "").strip().rstrip("/")
    token = os.environ.get("FACTORY_STAGE_TOKEN", "")
    parts = urlsplit(factory_url)
    if (
        not token or not parts.hostname or parts.username or parts.password
        or parts.query or parts.fragment or parts.path
        or not (
            parts.scheme == "https"
            or (parts.scheme == "http" and parts.hostname in {"127.0.0.1", "::1", "localhost"})
        )
    ):
        raise RuntimeError("Configure a Factory HTTPS origin and a staging token on the planning host.")
    _native_approval_page()
    body = json.dumps(payload, ensure_ascii=False).encode()
    if len(body) > ARG_LIMIT:
        raise ValueError("The staged plan is too large. Split it into smaller goals.")
    request = Request(
        f"{factory_url}/api/stage",
        data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    try:
        with build_opener(NoRedirects()).open(request, timeout=12) as response:
            data = response.read(RESULT_LIMIT + 1)
    except HTTPError as exc:
        raise RuntimeError(f"Factory rejected the draft (HTTP {exc.code}).") from None
    except (URLError, OSError):
        raise RuntimeError("Factory could not be reached from the planning host.") from None
    if len(data) > RESULT_LIMIT:
        raise RuntimeError("Factory returned an oversized staging response.")
    try:
        staged = StagedPlan.model_validate_json(data)
        url = _approval_address(staged, factory_url, parts)
    except ValueError:
        raise RuntimeError("Factory returned an invalid staging response.") from None
    return staged.model_copy(update={"url": url})


@mcp.tool()
def stage_factory_plan(
    title: Annotated[str, Field(min_length=1, max_length=100)],
    goal: Annotated[str, Field(min_length=1, max_length=4_000)],
    mode: Modes = "pr",
    stack: bool = False,
    source_session: Annotated[str | None, Field(max_length=200)] = None,
    tasks: Annotated[list[Task] | None, Field(min_length=1, max_length=30)] = None,
) -> StagedPlan:
    """Stage a planning draft and return its review address.

    Pass source_session when the originating session ID is known. Select
    plan, pr, or auto as requested. This tool only saves a draft. Send the
    review address to the user so they can approve the exact revision in
    Factory. Never claim the work has started or that approval was granted.
    """
    payload = {"title": title, "goal": goal, "mode": mode, "stack": stack}
    if source_session:
        payload["source_session"] = source_session
    if tasks is not None:
        payload["tasks"] = [task.model_dump(exclude_none=True) for task in tasks]
    return _stage(payload)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
