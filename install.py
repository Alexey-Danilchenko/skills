#!/usr/bin/env python3
"""Install a skill for Codex, Claude Code, Devin CLI, or OpenCode."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil


NAME = "clean-packt-pdf"
SKILLS_DIR = Path(__file__).resolve().parent / "skills"
PROJECT_DIRS = {"codex": ".agents", "claude": ".claude", "devin": ".devin", "opencode": ".opencode"}
MANUAL_FRONTMATTER = {
    "claude": "disable-model-invocation: true",
    "devin": "triggers: [user]",
    "opencode": "disable-model-invocation: true",
}


def default_skills_dir(host, project):
    if project is not None:
        return project / PROJECT_DIRS[host] / "skills"
    personal = Path.home()
    if host in ("devin", "opencode"):
        key = "APPDATA" if host == "devin" and os.name == "nt" else "XDG_CONFIG_HOME"
        config = Path(os.environ.get(key, ""))
        if not config.is_absolute():
            config = personal / ".config"
        return config / host / "skills"
    return personal / PROJECT_DIRS[host] / "skills"


def install_skill(name, host, project=None, skills_dir=None):
    """Install skills/<name> for a client host and return the destination."""
    source = SKILLS_DIR / name
    if not (source / "SKILL.md").is_file():
        raise ValueError(f"Skill not found: {source}")
    if skills_dir is None:
        skills_dir = default_skills_dir(host, project)
    destination = skills_dir.resolve() / name
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns("__pycache__", ".DS_Store", "*.pyc"))
    if setting := MANUAL_FRONTMATTER.get(host):
        markdown = destination / "SKILL.md"
        canonical = markdown.read_text(encoding="utf-8")
        frontmatter, body = canonical[4:].split("\n---\n", 1)
        manual = f"---\n{frontmatter}\n{setting}\n---\n{body}"
        markdown.write_text(manual, encoding="utf-8")
    print(destination)
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", choices=tuple(PROJECT_DIRS))
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--project", type=Path, metavar="DIR", help="install into an existing project")
    group.add_argument("--skills-dir", type=Path, metavar="DIR", help="override the host skills directory")
    args = parser.parse_args()

    project = args.project.expanduser().resolve() if args.project is not None else None
    if project is not None and not project.is_dir():
        parser.error(f"project is not a directory: {project}")
    skills_dir = args.skills_dir.expanduser().resolve() if args.skills_dir is not None else None
    try:
        install_skill(NAME, args.host, project=project, skills_dir=skills_dir)
    except FileExistsError as error:
        parser.exit(1, f"Skill path already exists: {error.filename}\n")
    except (OSError, ValueError) as error:
        parser.exit(1, f"Installation failed: {error}\n")


if __name__ == "__main__":
    main()
