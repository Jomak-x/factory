"""Bound the worker's research evidence before retaining or reusing it."""

from pathlib import PurePosixPath
from urllib.parse import urlsplit


def research_receipt(workspace, result):
    reply = result.get("reply")
    if not isinstance(reply, dict):
        raise RuntimeError("The Send off researcher did not return a decision")
    approach, summary = reply.get("approach"), reply.get("summary")
    if approach not in ("reuse", "adapt", "build") or not isinstance(summary, str) or not summary.strip():
        raise RuntimeError("The Send off researcher did not return a decision")
    paths, sources = reply.get("paths"), reply.get("sources")
    if not isinstance(paths, list) or not isinstance(sources, list):
        raise RuntimeError("The Send off researcher did not return source references")
    root = workspace.resolve()
    inspected = []
    for raw in paths[:6]:
        if not isinstance(raw, str) or not 1 <= len(raw) <= 300 or "\0" in raw:
            continue
        path = PurePosixPath(raw)
        if path.is_absolute() or ".." in path.parts or ".git" in path.parts:
            continue
        try:
            target = root.joinpath(*path.parts).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if (target.is_relative_to(root) and ".git" not in target.relative_to(root).parts
                and target.is_file() and str(path) not in inspected):
            inspected.append(str(path))
    public = result.get("public_requested") is True and result.get("public_search_used") is True
    links = []
    if public:
        for raw in sources[:4]:
            if not isinstance(raw, str) or not 1 <= len(raw) <= 400 or any(c.isspace() for c in raw):
                continue
            try:
                url = urlsplit(raw)
                if url.scheme == "https" and url.hostname and not url.username and not url.password and raw not in links:
                    links.append(raw)
            except ValueError:
                continue
    if not inspected and (approach != "build" or paths or any(child.name != ".git" for child in root.iterdir())):
        raise RuntimeError("The Send off researcher must cite an existing repository file. "
                           "Public links are advisory because the worker records search activity without source URLs.")
    scope = "public" if public else "public-unavailable" if result.get("public_requested") else "repository"
    return {"approach": approach, "summary": summary.strip()[:500], "paths": inspected, "sources": links, "scope": scope,
            **({"source_provenance": "advisory"} if links else {}),
            **({"empty_repository": True} if not inspected else {})}
