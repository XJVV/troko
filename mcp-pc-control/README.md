# mcp-pc-control

MCP server that lets Troko explore, tidy and launch things on your PC, inside a
permission policy you control in `pc-control.json`.

## Tools (first cut)

| Tool | What it does |
| --- | --- |
| `open_app(name, confirmed=false)` | Opens an app from `apps` (alias → command, no shell). Says "already running" instead of opening it twice. |
| `list_dir(path)` | Lists a folder (names only, never contents). |
| `find_files(query, root)` | Finds files/folders by name (accent-insensitive, all words must match). |
| `propose_organize(path, by)` | Builds a plan to sort a folder by `category` or `date`. **Moves nothing.** |
| `apply_organize(plan_id)` | Executes the plan (only after the user confirmed). Never overwrites. |
| `discard_organize(plan_id)` | Drops the plan. |
| `undo_organize(plan_id?)` | Puts the files back (latest applied plan if no id). |

No tool reads file contents or runs free-form commands.

## `pc-control.json`

```json
{
  "paths": {
    "allowed_roots": ["~"],
    "blocked_paths": ["~/.config", "**/.obsidian"],
    "organize_roots": ["~/Descargas", "~/Documentos"]
  },
  "apps": { "obsidian": { "command": ["obsidian"], "confirm": false } },
  "commands": { "allowed": {} }
}
```

* **`allowed_roots`**: where `list_dir` / `find_files` may look. **`blocked_paths`** is
  always subtracted. Entries are `~/…`, `/abs/…`, or `**/name` (any folder level, `*` ok).
  A hard minimum (`~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.kube`, `~/.docker`, `~/.netrc`,
  `~/.password-store`, `~/.mozilla`, `~/.local/share/keyrings`, `**/.env`, `**/.git`,
  `**/.venv`) is blocked even if you remove it from the file; the file can only add more.
* **`organize_roots`**: the only folders `propose_organize` / `apply_organize` may touch.
  Only top-level regular files are moved: no sub-folders, symlinks, hidden or half-downloaded files.
* **`apps`**: `confirm: true` makes Troko ask first. `process` is the name checked with
  `pgrep -x` to detect an open instance (default: the command's basename; `""` disables the check,
  useful for terminals and file managers where a second window is fine).
* **`commands`**: reserved for the second cut; no tool runs them yet.

If the file does not exist the server starts in a **safe default**: browse-only, nothing can be
organized or launched. An invalid file stops the server with a message saying what to fix.

State lives next to the project: pending plans in `.pc_staging/` (expire after 24 h), applied
plans in `.pc_history/` (what `undo_organize` reads).

## Setup

```bash
cd mcp-pc-control
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest -q
```

Then add (or keep) the `pc` entry in `troko-agent/servers.json`.
