"""Locally installed, digest-pinned instructions for each factory role."""
import hashlib
import json
import re
from pathlib import Path

ROLES = {"planner", "builder", "reviewer"}
PROFILE_ID = re.compile(r"[a-z][a-z0-9-]{0,31}")
DIGEST = re.compile(r"[0-9a-f]{64}")
MAX_SKILL_BYTES = 24_000


class Profiles:
    def __init__(self, config=None):
        config = config or {}
        self.items = {"default": {"id": "default", "title": "Default", "skills": []}}
        custom = config.get("profiles", {})
        if not isinstance(custom, dict) or len(custom) > 20:
            raise ValueError("Configure no more than 20 Factory profiles")
        root = Path(config["skills_dir"]).resolve() if custom else None
        for name, profile in custom.items():
            if not PROFILE_ID.fullmatch(name) or not isinstance(profile, dict):
                raise ValueError("Invalid Factory profile")
            title = profile.get("title", name)
            if not isinstance(title, str) or not 1 <= len(title) <= 80:
                raise ValueError("Invalid profile title")
            entries = profile.get("skills", [])
            if not isinstance(entries, list) or len(entries) > 6:
                raise ValueError("Configure no more than six skills per profile")
            skills = [self.load_skill(root, entry) for entry in entries]
            if len({skill["name"] for skill in skills}) != len(skills):
                raise ValueError("Profile skill names must be unique")
            self.items[name] = {"id": name, "title": title, "skills": skills}

    @staticmethod
    def load_skill(root, entry):
        if not isinstance(entry, dict) or not DIGEST.fullmatch(str(entry.get("sha256", ""))):
            raise ValueError("Each skill needs its approved SHA-256 digest")
        roles = entry.get("roles", [])
        if not isinstance(roles, list) or not roles or any(
            not isinstance(role, str) or role not in ROLES for role in roles
        ):
            raise ValueError("Choose planner, builder or reviewer for each skill")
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
        meta = re.match(r"\A---\s*\n(.*?)\n---\s*\n", document, re.S)
        name = re.search(r"^name:\s*([a-z][a-z0-9-]{0,63})\s*$", meta[1], re.M) if meta else None
        if not name:
            raise ValueError("Skill must declare a valid name in its front matter")
        return {"name": name[1], "digest": digest, "roles": sorted(set(roles)), "content": document}

    def public(self):
        return [
            {**item, "skills": [
                {key: value for key, value in skill.items() if key != "content"}
                for skill in item["skills"]
            ]}
            for item in self.items.values()
        ]

    def require(self, profile):
        if profile not in self.items:
            raise ValueError("Unknown Factory profile")
        return self.items[profile]

    def signature(self, profile):
        record = self.require(profile)
        payload = json.dumps([[skill["name"], skill["digest"], skill["roles"]]
                              for skill in record["skills"]], separators=(",", ":"))
        return hashlib.sha256(payload.encode()).hexdigest()

    def instructions(self, profile, role):
        return "\n\n".join(
            skill["content"] for skill in self.require(profile)["skills"] if role in skill["roles"]
        )
