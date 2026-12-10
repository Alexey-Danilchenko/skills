# Skills

A collection of various Agent Skills.

## Available skills

- [Clean Packt PDF](#clean-packt-pdf) removes promotional pages and sections from a Packt book, renumbers the pages, and updates the TOC and Index. The rest of the PDF structure is unaffected.

## Installation

From the repository root, install a skill for the client you use. With no options, the installer copies the skill to your personal skills directory. Add `--project /path/to/project` for a project installation, or `--skills-dir /path/to/skills` for a custom location. The installer stops if the destination already exists.

| Client | Install | Invoke | Personal directory | Project directory |
| --- | --- | --- | --- | --- |
| Codex | `python3 install.py codex` | `$skill-name` | `~/.agents/skills` | `.agents/skills` |
| Claude Code | `python3 install.py claude` | `/skill-name` | `~/.claude/skills` | `.claude/skills` |
| Devin CLI | `python3 install.py devin` | `/skill-name` | `~/.config/devin/skills` | `.devin/skills` |
| OpenCode 2 | `python3 install.py opencode` | `@skill-name` | `~/.config/opencode/skills` | `.opencode/skills` |

All four targets use manual invocation. Codex reads its policy from `agents/openai.yaml`. The installer adds the manual-invocation frontmatter to the copy for Claude Code, Devin CLI, or OpenCode 2. Start a new session if the skill does not appear. [Codex skills](https://learn.chatgpt.com/docs/build-skills) · [Claude Code skills](https://code.claude.com/docs/en/skills) · [Devin CLI skills](https://docs.devin.ai/cli/extensibility/skills/overview) · [OpenCode skills](https://opencode.ai/docs/skills/)

Devin CLI and OpenCode use `XDG_CONFIG_HOME` when set to an absolute path. On Windows, Devin CLI uses `%APPDATA%\devin\skills`. Other Agent Skills clients can import a skill folder from [skills/](skills) directly. [Agent Skills specification](https://agentskills.io/specification)

## [Clean Packt PDF](skills/clean-packt-pdf/SKILL.md)

The skill takes the original Packt PDF and your instructions for what to remove. It finds matching promotions in the book, removes them and any sections you name, closes layout gaps, renumbers the pages, and updates the TOC and Index in their original fonts. The PDF structure is otherwise unaffected.

In your agent's chat, invoke the skill using the shortcut in the table. Attach the original PDF or give its local path. Identify promotions by title, distinctive wording, or page numbers in the original book, and name any chapters or sections you want removed. The agent asks for any details it still needs.

> $clean-packt-pdf Please clean up `My Packt Book.pdf`. Remove the promotional boxes that say “Get this book’s PDF version and more” throughout the book. There’s one on printed page 13. Cut Chapter 15 and everything after it up to the Index. Remove the “Share your thoughts” QR section and delete its page if it’s otherwise empty.

The agent inspects the PDF, adapts and runs the Python tools in the book's working directory, and verifies the result. It delivers the cleaned PDF, a cleanup report, and the script used for the run. Your original PDF stays untouched.
