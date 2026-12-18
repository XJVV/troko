# mcp-pc-control

MCP server that lets Troko open things, control media and system settings, and tidy files on
your PC, inside a permission policy you control in `pc-control.json`.

## Tools

| Tool | What it does | Level |
| --- | --- | --- |
| `open_target(target)` | Opens an app by name (`calculadora`, `spotify`), a folder/document (`~/Descargas`), or an allowed link (`https://…`, `spotify:search:bad bunny`). Aliases from `apps` win; otherwise the installed `.desktop` entries are searched. If several match it asks which one. | 1 |
| `media_control(action, player?)` | `play`, `pause`, `play_pause`, `stop`, `next`, `previous`, `status`, `now_playing`, `list_players` through MPRIS (`playerctl`). | 1 |
| `system_control(action, value?)` | `volume_get/set/up/down`, `mute`, `unmute`, `toggle_mute`, `brightness_get/set/up/down` (`wpctl`, `brightnessctl`). Volume is capped at `max_volume_percent`; brightness never goes below `min_brightness_percent`. | 1 |
| `list_dir(path)` | Lists a folder (names only, never contents). | 0 |
| `read_text_file(path, max_chars, offset)` | Reads an allowed text/Markdown/source file with bounded output. | 0 |
| `create_directory(path)` | Creates a directory and missing parent directories inside `write_roots`; repeated calls are safe. | 1 |
| `find_files(query, root)` | Finds files/folders by name (accent-insensitive, all words must match). | 0 |
| `window_control(action, target?, confirmed?)` | `list_windows`, `focus_window`, `minimize_window`, `maximize_window`, `close_window` (`wmctrl`/`xdotool`/`hyprctl`/`swaymsg`). `close_window` requires confirmation. | 1 (**2** close) |
| `propose_organize(path, by)` | Builds a plan to sort a folder by `category` or `date`. **Moves nothing.** | 1 |
| `move_file(src, dst)` | Moves/renames a file or folder. Canonical `src`/`dst` contract with explicit adapter for `source`/`destination` and `source_path`/`destination_path`. Never overwrites. | **2** |
| `trash_file(path)` | Sends to the XDG trash (the one your file manager shows). Never deletes permanently. | **2** |
| `undo_file_action(id?)` | Undoes the last `move_file` / `trash_file`. | **2** |
| `apply_organize(plan_id)` | Executes an organize plan. | **2** |
| `undo_organize(plan_id?)` | Puts an applied plan's files back. | **2** |
| `discard_organize(plan_id)` | Drops a plan. | 1 |
| `propose_academic_migration(sources?, vitaos_path?, recursive?, cursor?)` | Inventories academic files (`.pdf`, `.docx`, `.pptx`, `.md`, `.py`, etc.), discovers VitaOS categories, detects SHA-256 duplicates/conflicts and ambiguous Python files without blind defaults; flags incomplete inventories explicitly at `MAX_SCAN_FILES = 2000` and supports cursor pagination. | 1 |
| `update_academic_migration(plan_id, updates)` | Partially updates specific destinations or excludes files in a staged academic migration plan while keeping unaffected items intact. | 1 |
| `apply_academic_migration(plan_id)` | Executes approved moves with per-step durable state persistence, crash reconciliation/resume without duplicates, SHA-256 verification, `[INCIERTO]` tracking, and a verified quantitative Markdown report into `01 Inbox/`. | **2** |
| `discard_academic_migration(plan_id)` | Discards a staged academic migration plan. | 1 |
| `undo_academic_migration(plan_id?)` | Restores files moved by an applied or interrupted academic migration plan without overwriting existing files; preserves `undone_at = null` on partial/conflicted restorations so retries remain idempotent. | **2** |

**Level 2** tools carry MCP's `destructiveHint`. Troko (`troko-agent`) holds those calls until
you answer "sí", and runs them with exactly the arguments that were held; the model cannot skip
this step. The server still enforces its own policy afterwards, so a "sí" never gets past
`blocked_paths`.

`read_text_file` is the only tool that reads file contents; it is restricted to supported text formats and bounded output. No tool runs free-form commands (`run_shell` is not implemented).

## `pc-control.json`

```json
{
  "paths": {
    "allowed_roots": ["~"],
    "blocked_paths": ["~/.config", "**/.obsidian"],
    "organize_roots": ["~/Descargas", "~/Documentos"],
    "write_roots": ["~/Descargas", "~/Documentos"]
  },
  "apps": { "editor": { "command": ["ghostty", "-e", "nvim"], "process": "" } },
  "targets": { "uri_schemes": ["http", "https", "spotify", "mailto"], "desktop_apps": true },
  "system": { "max_volume_percent": 100, "min_brightness_percent": 5 },
  "commands": { "allowed": {} }
}
```

* **`allowed_roots`**: where `list_dir` / `find_files` / `open_target` may look. **`blocked_paths`**
  is always subtracted. Entries are `~/…`, `/abs/…`, or `**/name` (any folder level, `*` ok).
  A hard minimum (`~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.kube`, `~/.docker`, `~/.netrc`,
  `~/.password-store`, `~/.mozilla`, `~/.local/share/keyrings`, `**/.env`, `**/.git`,
  `**/.venv`) is blocked even if you remove it from the file; the file can only add more.
* **`write_roots`**: the only places `move_file` / `trash_file` may touch. Prefer narrow folders
  such as `~/Descargas` and `~/Documentos`, not the whole home directory. **Empty (the default)
  disables them.** Even inside, roots and first-level folders (`~/Documentos`) are protected,
  symlinks are refused, and everything stays on one filesystem.
* **`organize_roots`**: the only folders `propose_organize` / `apply_organize` may touch. Only
  top-level regular files are moved: no sub-folders, symlinks, hidden or half-downloaded files.
* **`apps`**: aliases to exact commands (no shell). `confirm: true` makes Troko ask first.
  `process` is the name checked with `pgrep -x` to detect an open instance (default: the
  command's basename; `""` disables the check, useful for terminals and file managers).
* **`targets`**: `uri_schemes` are the only link types handed to `xdg-open` (`ssh:`, `file:`,
  `smb:`, `javascript:`… are refused). `desktop_apps` lets `open_target` launch any installed app
  by the name in its `.desktop` file. Scripts, launchers and executables are never "opened".
* **`system`**: volume/brightness limits and default steps.
* **`commands`**: reserved for the second cut; no tool runs them yet.

If the file does not exist the server starts in a **safe default**: browse-only, nothing can be
moved, trashed, organized or launched. An invalid file stops the server with a message saying
what to fix. Files from the first cut (without `write_roots`, `targets` or `system`) still load.

State lives next to the project: pending organize plans in `.pc_staging/` (24 h), academic migration plans in `.pc_staging/academic/` (24 h), and undo history in `.pc_history/` (`files/`, `academic/`, and organize plans). The trash is the standard `$XDG_DATA_HOME/Trash` (`~/.local/share/Trash`). Optional text extraction for `.pdf` uses `pdftotext` (`poppler-utils`); `window_control` uses `wmctrl`, `xdotool`, `hyprctl`, or `swaymsg`.

## System tools it uses

| For | Needs | Fedora |
| --- | --- | --- |
| `open_target` | `gtk-launch` (or `gio`), `xdg-open` | `sudo dnf install gtk3` (usually present) |
| `media_control` | `playerctl` | `sudo dnf install playerctl` |
| `system_control` volume | `wpctl` (PipeWire/WirePlumber) | present on Fedora Workstation |
| `system_control` brightness | `brightnessctl` | `sudo dnf install brightnessctl` |

A missing tool is reported as `not_installed` with the hint above, not as a crash.

## Setup

```bash
cd mcp-pc-control
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest -q
```

Then keep the `pc` entry in `troko-agent/servers.json`.
