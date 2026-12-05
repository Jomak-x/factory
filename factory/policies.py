"""Stored Send off defaults, project overrides and the approved skill catalog."""
import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from .profiles import MAX_SKILL_BYTES, SkillRole

Scope = Annotated[str, StringConstraints(pattern=r"^(?:global|(?:plan|native):[A-Za-z0-9_-]{1,80})$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    max_minutes: int | None = Field(None, ge=1, le=1440)
    max_tasks: int | None = Field(None, ge=1, le=30)
    skills: list[Digest] = Field(default_factory=list, max_length=12)
    publish: Literal["ask", "auto"] = "ask"
    merge: Literal["manual", "ask", "auto"] = "manual"

    @field_validator("skills")
    @classmethod
    def unique_skills(cls, values):
        if len(set(values)) != len(values):
            raise ValueError("Select each skill once")
        return values


class PolicyEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    scope: Scope
    revision: int = Field(ge=0)
    settings: Settings


class SkillRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,63}$")]
    description: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240, pattern=r"^[^\r\n]+$")]
    roles: list[SkillRole] = Field(min_length=1, max_length=3)
    instructions: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_SKILL_BYTES)]
    edit_of: Digest | None = None

    @field_validator("roles")
    @classmethod
    def unique_roles(cls, values):
        if len(set(values)) != len(values):
            raise ValueError("Choose each role once")
        return sorted(values)


class SkillLookup(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: Digest


def policy_settings(settings):
    return {key: value for key, value in (settings or {}).items() if key in Settings.model_fields}


def saved_policy(db, scope):
    row = db.execute("SELECT revision,settings FROM send_off_policies WHERE scope=?", (scope,)).fetchone()
    return {"revision": row["revision"], "settings": policy_settings(json.loads(row["settings"]))} if row else {
        "revision": 0, "settings": {},
    }


def effective_policy(db, scope):
    global_settings = saved_policy(db, "global")["settings"]
    local = saved_policy(db, scope)["settings"] if scope and scope != "global" else {}
    return {**global_settings, **local}


def limits(plan, settings):
    return {key: (settings[key] or 0) if key in settings else plan.get(key, default)
            for key, default in (("max_minutes", 30), ("max_tasks", 6))}
