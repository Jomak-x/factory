"""Operator-owned role instructions and trusted check selections."""
import hashlib
import json
import re
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Literal

SkillRole = Literal["planner", "builder", "reviewer"]
ROLES = {"planner", "researcher", "builder", "reviewer"}
PROFILE_ID = re.compile(r"[a-z][a-z0-9-]{0,31}")
DIGEST = re.compile(r"[0-9a-f]{64}")
MAX_SKILL_BYTES = 24_000
BUNDLED_SKILLS = Path(__file__).resolve().parent.parent / "skills"
FRONT_MATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*\r?\n", re.S)
# Earlier approvals implicitly used this exact mandatory UI reviewer. Preserve
# their signatures while making a change to that previously implicit pin visible.
LEGACY_UI_REVIEW_DIGEST = "170bf09c5b4267b5d2bd8ae0f65a4bc3666fb511aaf8d3c53261b0daf58010de"
LEGACY_DEFAULT_SIGNATURE = hashlib.sha256(b"[]").hexdigest()
BUNDLED_POLICY_SKILLS = (
    {"name": "docs-sync-audit", "file": "docs-sync-audit/SKILL.md",
     "sha256": "3b7d6f878651a03526821b6a92058305892ef3d4f095c45c5e6ca95c05d8baca",
     "roles": ["reviewer"]},
)


def skill_identity(skill):
    identity = json.dumps([skill["name"], skill["digest"], skill["roles"]], separators=(",", ":"))
    return hashlib.sha256(identity.encode()).hexdigest()


def skill_instructions(document):
    return FRONT_MATTER.sub("", document, count=1).strip()


def select_checks(definitions, names):
    if names is None:
        return definitions
    selected = []
    for name in names:
        matches = [check for check in definitions if check["name"] == name]
        if len(matches) != 1:
            raise ValueError(f"Profile check must name one operator-owned live check: {name}")
        selected.append(matches[0])
    return selected


def check_applies(check, task_key):
    keys = check.get("task_keys")
    return keys is None or task_key in keys


def check_identity(check):
    return (check["name"], json.dumps(check["command"], separators=(",", ":")),
            tuple(check.get("required_output_lines", [])),
            check.get("base_failure_contains", check.get("expected_base_failure")))


class UnavailablePolicySkill(ValueError):
    """A selected policy skill cannot be loaded at its approved digest."""


class Profiles:
    def __init__(self, config=None):
        config = config or {}
        self.items = {"default": {"id": "default", "title": "Default", "skills": [], "checks": None}}
        custom = config.get("profiles", {})
        if not isinstance(custom, dict) or len(custom) > 20:
            raise ValueError("Configure no more than 20 Factory profiles")
        root = Path(config["skills_dir"]).resolve() if config.get("skills_dir") else None
        manifest = json.loads((BUNDLED_SKILLS / "ponytail-pstack" / "profiles.json").read_text())
        bundled = manifest["profiles"]["ponytail-pstack"]
        definitions = [("ponytail-pstack", bundled, BUNDLED_SKILLS)]
        definitions.extend((name, profile, root) for name, profile in custom.items())
        for name, profile, skills_root in definitions:
            if not PROFILE_ID.fullmatch(name) or not isinstance(profile, dict):
                raise ValueError("Invalid Factory profile")
            bundled_override = self.items.get(name) if name == "ponytail-pstack" else None
            title = profile.get("title", bundled_override["title"] if bundled_override else name)
            if not isinstance(title, str) or not 1 <= len(title) <= 80:
                raise ValueError("Invalid profile title")
            entries = profile.get("skills", [])
            if not isinstance(entries, list) or len(entries) > 6:
                raise ValueError("Configure no more than six skills per profile")
            if entries and skills_root is None:
                raise ValueError("Configure skills_dir to load profile skills")
            if bundled_override and "skills" not in profile:
                skills = bundled_override["skills"]
            else:
                skills = [self.load_skill(skills_root, entry) for entry in entries]
            if len({skill["name"] for skill in skills}) != len(skills):
                raise ValueError("Profile skill names must be unique")
            if name == "ponytail-pstack":
                if not bundled_override:
                    self.ui_review_skill = next(skill for skill in skills if skill["name"] == "unslop-ui-review")
                elif not any("researcher" in skill["roles"] for skill in skills):
                    researcher = next(skill for skill in bundled_override["skills"] if "researcher" in skill["roles"])
                    # A legacy namesake still belongs to its approved non-research roles.
                    skills.append(researcher)
            checks = profile.get("checks")
            if "checks" in profile and (
                not isinstance(checks, list) or not 1 <= len(checks) <= 12
                or any(not isinstance(check, str) or not check.strip() for check in checks)
                or len(set(checks)) != len(checks)
            ):
                raise ValueError("Configure one to twelve unique live check names per profile")
            self.items[name] = {"id": name, "title": title, "skills": skills,
                                "checks": tuple(checks) if checks is not None else None}
            if "builder" in profile:
                choice = profile["builder"]
                if not isinstance(choice, dict) or set(choice) != {"route", "model"} or not all(
                    isinstance(value, str) and value for value in choice.values()
                ):
                    raise ValueError("A profile builder needs an exact route and model")
                self.items[name]["builder"] = dict(choice)

    @staticmethod
    def load_skill(root, entry):
        if not isinstance(entry, dict) or not DIGEST.fullmatch(str(entry.get("sha256", ""))):
            raise ValueError("Each skill needs its approved SHA-256 digest")
        roles = entry.get("roles", [])
        if not isinstance(roles, list) or not roles or any(
            not isinstance(role, str) or role not in ROLES for role in roles
        ):
            raise ValueError("Choose planner, researcher, builder or reviewer for each skill")
        paths = entry.get("paths", [])
        if "paths" in entry and (
            set(roles) != {"reviewer"} or not isinstance(paths, list) or not 1 <= len(paths) <= 32
            or any(not isinstance(pattern, str) or not 1 <= len(pattern) <= 200
                   or pattern.startswith("/") or ".." in pattern.split("/")
                   or any(char in pattern for char in "\0\r\n\\") for pattern in paths)
        ):
            raise ValueError("Use repository-relative path patterns for reviewer skills")
        relative = Path(entry.get("file", ""))
        if relative.is_absolute() or ".." in relative.parts or relative.name != "SKILL.md":
            raise ValueError("Use a relative path to a SKILL.md inside skills_dir")
        path = (root / relative).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("Skill path must stay within skills_dir")
        with path.open("rb") as handle:
            content = handle.read(MAX_SKILL_BYTES + 1)
        if len(content) > MAX_SKILL_BYTES:
            raise ValueError("Skill exceeds the size limit")
        digest = hashlib.sha256(content).hexdigest()
        if digest != entry["sha256"]:
            raise ValueError(f"Skill changed after approval: {relative}")
        document = content.decode("utf-8")
        meta = FRONT_MATTER.match(document)
        name = re.search(r"^name:\s*([a-z][a-z0-9-]{0,63})\s*$", meta[1], re.M) if meta else None
        if not name:
            raise ValueError("Skill must declare a valid name in its front matter")
        description = re.search(r"^description:[ \t]*(.+)$", meta[1], re.M)
        summary = entry.get("summary", description[1].strip().strip("\"'")[:240] if description else "")
        if not isinstance(summary, str) or len(summary) > 240:
            raise ValueError("Use up to 240 characters for a skill summary")
        return {"name": name[1], "digest": digest, "roles": sorted(set(roles)), "content": document,
                "description": summary, **({"paths": paths} if paths else {})}

    def public(self):
        return [
            {**item, "checks": list(item["checks"]) if item["checks"] is not None else None, "skills": [
                {key: value for key, value in skill.items() if key != "content"}
                for skill in item["skills"]
            ]}
            for item in self.items.values()
        ]

    def require(self, profile):
        if profile not in self.items:
            raise ValueError("Unknown Factory profile")
        return self.items[profile]

    def validate_checks(self, live):
        for item in self.items.values():
            if item["checks"] is not None:
                if live is None:
                    raise ValueError("Profile check selections require live mode")
                select_checks(live.verify_checks, item["checks"])

    def signature(self, profile):
        skills = self.require(profile)["skills"]
        identity = [[skill["name"], skill["digest"], skill["roles"],
                     *([skill["paths"]] if "paths" in skill else [])] for skill in skills]
        if self.ui_review_skill["digest"] != LEGACY_UI_REVIEW_DIGEST and self.ui_review_skill not in skills:
            identity.append(["candidate-ui-review", self.ui_review_skill["digest"]])
        payload = json.dumps(identity, separators=(",", ":"))
        return hashlib.sha256(payload.encode()).hexdigest()

    def skill_catalog(self, registered=()):
        catalog = {skill_identity(skill): skill for skill in registered}
        for entry in BUNDLED_POLICY_SKILLS:
            try:
                skill = self.load_skill(BUNDLED_SKILLS, entry)
            except (OSError, ValueError):
                # An unavailable optional skill stays out of the catalog, so selecting its ID fails closed.
                continue
            catalog[skill_identity(skill)] = skill
        for profile in self.items.values():
            for skill in profile["skills"]:
                if "paths" not in skill and "researcher" not in skill["roles"]:
                    catalog[skill_identity(skill)] = skill
        return catalog

    def policy_catalog(self, registered=()):
        return {key: {field: value for field, value in skill.items() if field != "content"}
                for key, skill in self.skill_catalog(registered).items()}

    def policy_skills(self, ids, registered=(), *, required_roles=None):
        if not ids:
            return []
        catalog = self.skill_catalog(registered)
        missing = set(ids).difference(catalog)
        if missing and required_roles is not None:
            # Only an exact bundled pin can establish the role of a missing document.
            for entry in BUNDLED_POLICY_SKILLS:
                if not required_roles.intersection(entry["roles"]):
                    missing.discard(skill_identity({"name": entry["name"], "digest": entry["sha256"],
                                                    "roles": sorted(set(entry["roles"]))}))
        if missing:
            raise UnavailablePolicySkill("A selected skill is unavailable. Update the Send off policy.")
        return [catalog[key] for key in ids if key in catalog]

    def selected_skills(self, profile, skills=(), *, registered=(), required_roles=None):
        selected = {skill_identity(skill): skill for skill in self.require(profile)["skills"]}
        for skill in self.policy_skills(skills, registered, required_roles=required_roles):
            selected[skill.get("original_id") or skill_identity(skill)] = skill
        return list(selected.values())

    def is_ui_review_skill(self, skill):
        return all(skill.get(key) == self.ui_review_skill[key] for key in ("name", "digest", "roles", "paths"))

    def instruction_skills(self, profile, role, skills=(), *, registered=(), changed_paths=(),
                           paths_incomplete=False, ui_changed=None):
        selected = self.selected_skills(profile, skills, registered=registered, required_roles={role})
        documents = [skill for skill in selected if role in skill["roles"]
                     and not (ui_changed is not None and self.is_ui_review_skill(skill)) and (
            "paths" not in skill or paths_incomplete or any(
                fnmatchcase(path, pattern) for path in changed_paths for pattern in skill["paths"]
            )
        )]
        if role in {"builder", "reviewer"} and ui_changed:
            documents.append(self.ui_review_skill)
        return documents

    def instructions(self, profile, role, skills=(), **context):
        selected = self.instruction_skills(profile, role, skills, **context)
        return "\n\n".join(dict.fromkeys(skill["content"] for skill in selected))
