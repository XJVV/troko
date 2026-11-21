# MCP VitaOS — Fase 1

*   **Author:** Jvaldes
*   **Status:** Draft
*   **Date:** 2026-11-20

--------------------------------------------------------------------------------

## Overview

MCP VitaOS is a Python server that exposes the VitaOS Obsidian vault as a set
of tools over the Model Context Protocol (MCP). It sits between any MCP client
(Antigravity, a voice assistant, or a future ESP32 relay) and the
Obsidian Local REST API plugin, translating high-level operations — capture an
idea, query today's tasks, check a project's status, search knowledge, start a
study session, record study results — into the specific vault reads and writes
that VitaOS's folder layout, YAML frontmatter conventions, and Dataview/Tasks
query language require.

The server is Phase 1 of the Troko + VitaOS roadmap. Its purpose is to prove
that an external process can interact with VitaOS safely and usefully before
voice or hardware are added.

## The Problem

Interacting with VitaOS today requires opening Obsidian, navigating to the
correct folder, applying a Templater template, filling YAML properties, and
saving the note. For reading, the user must visually scan Dataview tables in
Home.md or manually search the vault. Every one of these steps depends on the
Obsidian GUI.

This friction has two consequences:

1.  **Capture delay.** When an idea or task appears outside Obsidian (during a
    conversation, a voice session, or a physical activity), the user must context-
    switch, open Obsidian, choose `01 Inbox/`, apply `TPL - Inbox`, and type
    the entry. This delay risks losing the idea or breaking flow.

2.  **Query overhead.** Answering "what do I have pending today?" or "how is the
    huerto automático going?" requires opening Home.md or navigating to
    `03 Projects/` and reading the file. There is no way to ask the vault a
    question from outside Obsidian.

The MCP server eliminates the GUI dependency for the six operations that the
research document and the `_elephant` rules identified as the core interaction
surface: capture to Inbox, query tasks, check project status, search
knowledge, start a study timer, and save a study record.

## Goals

*   **G1:** Expose six MCP tools (`capture_inbox`, `get_tasks_today`,
    `get_project_status`, `search_knowledge`, `start_study_session`,
    `save_study_record`) that any MCP client can call.
*   **G2:** Every tool must produce output whose structure matches what
    VitaOS already stores — same YAML frontmatter keys, same folder
    placement, same file naming conventions — so that Dataview, Tasks,
    Analytics, and Home.md continue working without modification.
*   **G3:** Read operations (`get_tasks_today`, `get_project_status`,
    `search_knowledge`) must never create or modify vault files.
*   **G4:** Write operations (`capture_inbox`, `save_study_record`) must
    respect the four-level action model from `_elephant`:
    *   `capture_inbox` writes directly to `01 Inbox/` (captura provisional:
        high confidence, low irreversibility).
    *   `save_study_record` writes to a staging area first and returns a
        draft for the user to confirm before the file is moved to its final
        location inside `04 Estudios/` (registro de evidencia: never invent
        data, prepare draft and confirm).
*   **G5:** The server must run as a local process on the same machine as
    Obsidian, communicating with Obsidian Local REST API over `localhost`.
*   **G6:** Configuration (API key, vault base URL, staging directory) must
    live in a single `.env` or config file, not hardcoded.

## Non-Goals

*   **NG1:** Voice interface. That is Phase 2.
*   **NG2:** ESP32 hardware integration. That is Phase 3.
*   **NG3:** Modifying, moving, or deleting existing vault notes (modificación
    estructural). The MCP server in Phase 1 only creates new notes and reads
    existing ones.
*   **NG4:** Replacing or duplicating Obsidian automation (Dataview queries,
    Templater scripts, Charts View). The server writes raw markdown with
    correct YAML frontmatter; Obsidian renders it.
*   **NG5:** Multi-user or remote access. The server binds to `localhost` only.
*   **NG6:** Managing Obsidian plugins, settings, or CSS. The server treats
    the vault as a file store, not as an application.

## Open Questions

*   **OQ1:** Obsidian Local REST API requires the Obsidian desktop app to be
    running. If Obsidian is closed, all tools fail. Should the server detect
    this and return a clear error, or should it try to launch Obsidian?
*   **OQ2:** The Tasks plugin uses inline emoji syntax (`📅`, `🛫`, `✅`) inside
    markdown checkboxes. The REST API returns raw markdown. Should
    `get_tasks_today` parse this syntax on the server side, or return raw
    markdown and let the client parse it?
*   **OQ3:** `start_study_session` starts a timer. Where does the timer run?
    Options: (a) server-side timer that tracks elapsed time and notifies the
    client when done, (b) server returns a session ID and start timestamp and
    the client manages the countdown, (c) the server writes a "session in
    progress" marker file and the client polls or uses a local timer.

## Critical User Journeys (CUJs)

### CUJ 1: Voice-capture an idea to Inbox

*   **Given**: Obsidian is running with Local REST API enabled. The MCP server
    is running. The user is away from their keyboard.
*   **When**: The MCP client calls `capture_inbox` with
    `title="Aprender Rust"` and `body="Vi un tutorial interesante, evaluar si
    vale la pena."`.
*   **Then**: A file `01 Inbox/Inbox - Aprender Rust.md` appears in the vault
    with YAML frontmatter `type: inbox`, `status: raw`,
    `captured: 2026-11-20`, and body sections `## Entrada`, `## Contexto`,
    `## Procesamiento`. The tool returns the created file path and a
    confirmation message. Home.md's Inbox Dataview table picks it up on its
    next refresh.

### CUJ 2: Ask "what do I have pending today?"

*   **Given**: The vault contains projects and notes with Tasks-plugin
    checkboxes bearing date annotations (`📅`, `🛫`).
*   **When**: The MCP client calls `get_tasks_today`.
*   **Then**: The server reads all vault files, filters uncompleted tasks whose
    due or scheduled date matches today, and returns a structured list of task
    objects (description, source file, due date, scheduled date). No files are
    created or modified.

### CUJ 3: Check project status

*   **Given**: `03 Projects/Project - Huerto automático.md` exists with tasks
    and metadata.
*   **When**: The MCP client calls `get_project_status` with
    `project_name="Huerto automático"`.
*   **Then**: The server returns the project's YAML frontmatter (status,
    priority, life_area), its full task list with completion states, and the
    body content. No files are created or modified.

### CUJ 4: Search knowledge in the vault

*   **Given**: The vault contains knowledge notes, study records, and
    references scattered across folders.
*   **When**: The MCP client calls `search_knowledge` with
    `query="JavaScript"`.
*   **Then**: The server performs a full-text search via the REST API and
    returns a list of matching notes with their paths, titles, and relevant
    excerpts.

### CUJ 5: Record a completed study session

*   **Given**: The user just finished 45 minutes studying "Algebra superior".
*   **When**: The MCP client calls `save_study_record` with
    `subject="Algebra superior"`, `hours=0.75`, `difficulty=6`,
    `performance=80`, `activity="Ejercicios del capítulo 3"`,
    `result="Completé 15 de 20 ejercicios"`,
    `understood="Factorización básica"`,
    `not_understood="Factorización de trinomios complejos"`,
    `next_step="Revisar trinomios con profesor"`.
*   **Then**: The server writes a draft file to the staging directory
    `.mcp_staging/study_records/Record - Estudio Algebra superior 2026-11-20.md`
    with the correct YAML frontmatter (`type: study-record`, `date`,
    `study: Ingeniería en Sistemas Computacionales`, `period: C1`,
    `subject`, `hours`, `difficulty`, `performance`,
    `life_area: Educación`) and body sections matching the TPL - Study Record
    template. The tool returns the draft content and a `staging_path`. The
    file does **not** appear inside `04 Estudios/` until the user explicitly
    calls `confirm_study_record` (or the MCP client confirms on the user's
    behalf).

### CUJ 6: Start a timed study session

*   **Given**: The user wants to study "Conciencia Medioambiental" for 25
    minutes.
*   **When**: The MCP client calls `start_study_session` with
    `subject="Conciencia Medioambiental"`, `duration_minutes=25`.
*   **Then**: The server records the session start time and subject in memory,
    returns a `session_id`, the start timestamp, and the target end timestamp.
    The client is responsible for the countdown timer and for calling
    `save_study_record` when the session ends. The server does not create any
    vault files at this point.

--------------------------------------------------------------------------------

## Technical Plan (Architecture)

### System boundary diagram

```text
┌─────────────────────────────────────────────────────────────┐
│                       User Machine                          │
│                                                             │
│  ┌──────────────┐    stdio/SSE    ┌─────────────────────┐   │
│  │  MCP Client  │ ◄────────────► │   MCP VitaOS Server  │   │
│  │ (Antigravity,│                │   (Python/FastMCP)    │   │
│  │  voice agent,│                │                       │   │
│  │  CLI)        │                │  ┌─────────────────┐  │   │
│  └──────────────┘                │  │  ObsidianClient  │  │   │
│                                  │  │  (httpx async)   │  │   │
│                                  │  └───────┬─────────┘  │   │
│                                  │          │ HTTP       │   │
│                                  └──────────┼───────────┘   │
│                                             │               │
│                                  ┌──────────▼───────────┐   │
│                                  │  Obsidian Desktop     │   │
│                                  │  + Local REST API     │   │
│                                  │  (127.0.0.1:27124)    │   │
│                                  └──────────┬───────────┘   │
│                                             │               │
│                                  ┌──────────▼───────────┐   │
│                                  │  VitaOS Vault         │   │
│                                  │  (filesystem)         │   │
│                                  └──────────────────────┘   │
└─────────────────────────────────────────────────────────────┘
```

### Component breakdown

The server is structured as four layers:

1.  **MCP tool layer** (`server.py`): The FastMCP instance. Registers six tools
    with Pydantic input/output models. Each tool function is `async def`,
    delegates to the domain layer, and returns a typed response. This layer
    contains no HTTP calls and no vault path logic.

2.  **Domain layer** (`tools/`): One module per tool group. Contains the
    business logic: constructing YAML frontmatter, building file names
    following VitaOS conventions, parsing Tasks-plugin markdown syntax, and
    managing the staging workflow for study records. Each function receives a
    typed input and an `ObsidianClient` instance, and returns a typed output.

3.  **Obsidian client layer** (`obsidian_client.py`): A thin async HTTP client
    wrapping the Obsidian Local REST API. Methods: `read_file(path)`,
    `create_file(path, content)`, `list_directory(path)`,
    `search_text(query)`, `search_jsonlogic(query)`, `patch_file(path, ...)`,
    `get_server_status()`. All methods raise a typed `ObsidianAPIError` on
    failure. The client uses `httpx.AsyncClient` with a persistent connection
    pool, the Bearer token from config, and TLS verification disabled (self-
    signed cert on localhost).

4.  **Configuration layer** (`config.py`): Reads a `.env` file or environment
    variables. Pydantic `BaseSettings` model with fields: `OBSIDIAN_API_KEY`,
    `OBSIDIAN_BASE_URL` (default `https://127.0.0.1:27124`),
    `VAULT_ROOT` (absolute path to the VitaOS vault directory, used for
    staging operations), `STAGING_DIR` (default
    `{VAULT_ROOT}/.mcp_staging`).

### Data flow: write operations

```text
capture_inbox:
  Client ──► MCP Server ──► build markdown string ──► ObsidianClient.create_file("01 Inbox/Inbox - {title}.md", content)
                                                       ──► Obsidian REST API PUT /vault/01%20Inbox/Inbox%20-%20{title}.md
                                                       ◄── 204 Created
             ◄── InboxCaptureResult(path, title, captured_date)

save_study_record:
  Client ──► MCP Server ──► build markdown string ──► write to filesystem: {STAGING_DIR}/study_records/{filename}
                                                       (bypasses Obsidian REST API — file is outside vault)
             ◄── StudyRecordDraft(staging_path, content_preview, confirm_instructions)

confirm_study_record:
  Client ──► MCP Server ──► read staged file from filesystem
                         ──► resolve target path: "04 Estudios/{study}/{period}/{subject}/{filename}"
                         ──► ObsidianClient.create_file(target_path, content)
                         ──► delete staged file from filesystem
             ◄── StudyRecordConfirmed(final_path)
```

### Data flow: read operations

```text
get_tasks_today:
  Client ──► MCP Server ──► ObsidianClient.search_text(" ") or list+read all .md files
                         ──► parse Tasks-plugin emoji syntax (📅 due, 🛫 scheduled, ✅ done)
                         ──► filter: not done AND (due_date == today OR scheduled_date <= today)
             ◄── TasksResult(tasks: list[TaskItem], date: str)

get_project_status:
  Client ──► MCP Server ──► ObsidianClient.read_file("03 Projects/Project - {name}.md")
                         ──► parse YAML frontmatter + markdown body
                         ──► extract task list with completion states
             ◄── ProjectStatus(name, status, priority, life_area, tasks, body)

search_knowledge:
  Client ──► MCP Server ──► ObsidianClient.search_text(query)
             ◄── SearchResult(matches: list[SearchMatch])
```

### Staging mechanism for safety

The staging directory `.mcp_staging/` lives inside the vault root but is
excluded from Obsidian indexing by adding it to `.obsidian/app.json`'s
`userIgnoreFilters` (or by prefixing with `.` which Obsidian ignores by
default). This directory is a holding area for files that require user
confirmation before they become part of VitaOS.

The staging workflow:

1.  `save_study_record` writes the complete markdown file (with correct YAML
    frontmatter and body sections) to
    `.mcp_staging/study_records/<filename>.md`.
2.  The tool returns the draft content, the staging path, and instructions for
    the user/client to review and confirm.
3.  `confirm_study_record` reads the staged file, resolves the correct target
    directory inside `04 Estudios/` based on the `study`, `period`, and
    `subject` YAML fields, creates the file via the Obsidian REST API (which
    makes it visible to Dataview and Tasks immediately), and deletes the
    staged copy.
4.  If the user rejects the draft, they can call `discard_study_record` or
    simply ignore it. A cleanup mechanism can periodically remove staged files
    older than 24 hours.

This approach means: the server never writes a study record directly into the
VitaOS folder structure without explicit confirmation, satisfying the
`_elephant` rule #4 (registro de evidencia).

### Project file structure

```text
mcp-vitaos/
├── pyproject.toml              ← project metadata, dependencies
├── .env.example                ← template for environment variables
├── README.md                   ← usage, installation, configuration
├── src/
│   └── mcp_vitaos/
│       ├── __init__.py
│       ├── server.py           ← FastMCP instance + tool registration
│       ├── config.py           ← Pydantic BaseSettings configuration
│       ├── obsidian_client.py  ← async HTTP client for Obsidian REST API
│       ├── models/
│       │   ├── __init__.py
│       │   ├── inbox.py        ← InboxCaptureInput, InboxCaptureResult
│       │   ├── tasks.py        ← TaskItem, TasksResult
│       │   ├── projects.py     ← ProjectStatusInput, ProjectStatus
│       │   ├── search.py       ← SearchInput, SearchMatch, SearchResult
│       │   ├── study.py        ← StudySessionInput, StudySessionResult,
│       │   │                     StudyRecordInput, StudyRecordDraft,
│       │   │                     StudyRecordConfirmed
│       │   └── common.py       ← shared types (VitaOSError, etc.)
│       ├── tools/
│       │   ├── __init__.py
│       │   ├── inbox.py        ← capture_inbox logic
│       │   ├── tasks.py        ← get_tasks_today logic + Tasks parser
│       │   ├── projects.py     ← get_project_status logic
│       │   ├── search.py       ← search_knowledge logic
│       │   └── study.py        ← start_study_session, save_study_record,
│       │                         confirm_study_record logic
│       └── utils/
│           ├── __init__.py
│           ├── frontmatter.py  ← YAML frontmatter parser/builder
│           └── tasks_parser.py ← Tasks-plugin emoji syntax parser
├── tests/
│   ├── __init__.py
│   ├── conftest.py             ← shared fixtures (mock ObsidianClient)
│   ├── test_inbox.py
│   ├── test_tasks.py
│   ├── test_projects.py
│   ├── test_search.py
│   └── test_study.py
└── .mcp_staging/               ← created at runtime inside vault root
    └── study_records/
```

### Dependencies

| Package | Purpose | Version Constraint |
| :--- | :--- | :--- |
| `fastmcp` | MCP server framework | `>=2.0` |
| `httpx` | Async HTTP client for Obsidian REST API | `>=0.27` |
| `pydantic` | Input/output validation, config | `>=2.0` |
| `pydantic-settings` | `.env` file loading | `>=2.0` |
| `pyyaml` | YAML frontmatter parsing | `>=6.0` |
| `python-dotenv` | `.env` support | `>=1.0` |
| **Dev** | | |
| `pytest` | Test runner | `>=8.0` |
| `pytest-asyncio` | Async test support | `>=0.23` |
| `respx` | Mock httpx requests | `>=0.21` |
| `ruff` | Linting and formatting | `>=0.5` |

### Transport

FastMCP defaults to `stdio` transport, which is what Antigravity and most MCP
clients expect. The server can also be started with `--transport sse` for
network-accessible clients (future voice agent in Phase 2). No changes to the
tool code are required to switch transport.

## Alternatives Considered

### Alternative A: Use `mcp-obsidian` (MarkusPfundstein) directly

*   **Mechanism**: `mcp-obsidian` is an existing open-source MCP server
    (MIT license) that wraps Obsidian Local REST API. It already exposes
    generic vault read/write tools.
*   **Pros**: Zero development effort. Already handles authentication,
    file CRUD, and search.
*   **Cons**:
    *   The tools are generic (`read_file`, `write_file`, `search`). They
        know nothing about VitaOS's folder structure, YAML frontmatter
        schemas, Templater conventions, or the four-level action model.
    *   An LLM client using `mcp-obsidian` would need to reconstruct the
        Study Record template, resolve the correct folder path
        (`04 Estudios/{study}/{period}/{subject}/`), set the right YAML
        properties, and name the file correctly — every time, from prompt
        context alone. This is fragile, error-prone, and consumes tokens
        that a domain-aware server avoids.
    *   No staging mechanism. Any write goes straight to the vault.
    *   No Tasks-plugin parsing. The client receives raw markdown with
        emoji symbols and must parse them itself.
*   **Reason for Rejection**: Rejected by author: the whole point of
    MCP VitaOS is to encode VitaOS domain knowledge into the server so
    that clients (voice, CLI, hardware) can interact with the vault
    without needing to understand its internal structure. A generic file
    API pushes that complexity onto every client.

### Alternative B: Direct filesystem access instead of Obsidian REST API

*   **Mechanism**: The MCP server reads and writes `.md` files directly
    on disk, bypassing the Obsidian Local REST API entirely. The vault is
    just a directory of markdown files.
*   **Pros**: No dependency on the Obsidian desktop app being open. Simpler
    deployment: no REST API plugin to install, no API key to manage, no
    self-signed certificate to handle.
*   **Cons**:
    *   Obsidian caches vault metadata in memory. Files created or modified
        on disk while Obsidian is running may not appear in Dataview queries,
        Tasks lists, or the file explorer until Obsidian detects the change.
        Detection timing is inconsistent (sometimes instant on Linux with
        inotify, sometimes delayed).
    *   Search would require scanning all files and building an index,
        duplicating work that the REST API already does.
    *   The REST API's `PATCH` endpoint allows surgical edits (by heading,
        by block reference) which are hard to replicate reliably with raw
        file I/O.
    *   Future operations (Phase 2+) that need Obsidian commands
        (e.g., triggering Templater, opening a note) have no path without
        the REST API.
*   **Reason for Rejection**: Rejected by author: the REST API provides
    reliable cache invalidation, full-text search, and a path toward
    command execution. Direct filesystem access is a viable fallback if
    Obsidian is closed, but should not be the primary interface.

### Alternative C: Staging via Obsidian REST API (inside the vault) instead of filesystem staging

*   **Mechanism**: Instead of writing staged study records to
    `.mcp_staging/` on the filesystem, write them to a vault folder
    (e.g., `01 Inbox/Drafts/`) via the REST API and move them to their
    final location on confirmation.
*   **Pros**: The staged file is immediately visible in Obsidian, so the
    user can review it in the app. No filesystem access needed; the server
    only uses the REST API.
*   **Cons**:
    *   A staged file inside the vault is indexed by Dataview. If the YAML
        frontmatter has `type: study-record`, the staged draft will
        appear in Analytics, Home.md, and all study queries as if it were
        a real record — polluting data before the user confirms.
    *   Adding a `status: draft` field to prevent this requires all
        existing Dataview queries to filter on `status != "draft"`. This
        modifies VitaOS's query layer, violating Non-Goal NG4.
    *   The REST API has no "move file" operation. Confirmation requires
        reading the file, creating it at the new path, and deleting the
        original — three API calls instead of one `os.rename()`.
*   **Reason for Rejection**: Rejected by author: filesystem staging
    with a dot-prefixed directory avoids Dataview contamination without
    modifying any existing VitaOS queries or templates. The staged file
    is invisible to Obsidian, which is the correct behavior until the
    user confirms.

### Alternative D: SQLite or external database for session tracking

*   **Mechanism**: Use a SQLite database to track study sessions
    (`start_study_session` state), staged records, and potentially cache
    vault metadata.
*   **Pros**: Reliable state persistence across server restarts. Easy
    querying. Standard tooling.
*   **Cons**:
    *   Introduces a second data store alongside the vault, violating
        VitaOS principle #3 ("Una sola fuente de verdad").
    *   Session state (a timer with a subject and start time) is trivial
        enough to hold in server memory or a JSON file. It does not
        justify a database.
    *   Adds a dependency and migration complexity for a Phase 1 tool.
*   **Reason for Rejection**: Rejected by author: session state is held
    in server memory (lost on restart, which is acceptable for a timer).
    Staged files are on the filesystem. No database is needed.

## Non-Functional Requirements

### Security & Privacy

*   The Obsidian REST API key is sensitive. It is stored in `.env` (never
    committed) and loaded via `pydantic-settings`. The `.env.example` file
    documents required variables without real values.
*   The MCP server binds to `stdio` by default. If SSE transport is used in
    Phase 2, it must bind to `127.0.0.1` only. No remote access.
*   The staging directory `.mcp_staging/` is inside the vault root, which may
    be synced (Syncthing is active based on `.stfolder`). Staged files should
    not be synced. Add `.mcp_staging/` to `.stignore`.

### Performance & Latency

*   `get_tasks_today` is the most expensive read: it must scan all vault files
    for uncompleted tasks. If the REST API's `POST /search/` supports
    JsonLogic filtering by content patterns, use that. Otherwise, fetch a
    directory listing and read files in `03 Projects/` and any other folders
    that contain tasks. Avoid reading the entire vault on every call.
*   `httpx.AsyncClient` should be instantiated once (at server startup) and
    reused across tool calls to avoid connection overhead.

### Rollout & Rollback

*   The server is a standalone Python process. Rolling back means stopping the
    process. No vault files are modified except staged drafts and confirmed
    study records.
*   If a confirmed study record is incorrect, the user corrects it in
    Obsidian. The MCP server does not provide an undo mechanism.

--------------------------------------------------------------------------------

## Additional Resources

*   [Obsidian Local REST API — GitHub](https://github.com/coddingtonbear/obsidian-local-rest-api)
*   [Obsidian Local REST API — Interactive docs](https://coddingtonbear.github.io/obsidian-local-rest-api/)
*   [FastMCP documentation](https://gofastmcp.com/)
*   [mcp-obsidian (reference implementation)](https://github.com/MarkusPfundstein/mcp-obsidian)
*   [investigacion_troko_vitaos.pdf](./docs/investigacion_troko_vitaos.pdf)
*   [VitaOS Architecture](../VitaOS/00%20System/Architecture.md)
*   [_elephant rules](../.agents/skills/_elephant/SKILL.md)

### Future Improvements

*   **Modify/move notes**: Add tools for processing Inbox items (move from
    `01 Inbox/` to their target context). Requires the confirmation gate
    since it is a structural modification.
*   **Study session notifications**: Desktop notifications via `notify-send`
    or D-Bus when a timed session ends.
*   **Batch task queries**: Query tasks by project, by date range, or by
    status.
*   **Review workflow**: Create review entries in `07 Reviews/`.
*   **Offline fallback**: If Obsidian is not running, fall back to direct
    filesystem writes for Inbox captures (with a reconciliation step when
    Obsidian restarts).

--------------------------------------------------------------------------------

## Detailed Implementation Plan

### Target Files to Create/Modify

#### 1. `mcp-vitaos/pyproject.toml` (Create)

*   **Type / Scope**: Project configuration (PEP 621)
*   **Proposed Changes**: Define project metadata (`name: mcp-vitaos`,
    `version: 0.1.0`, `python: >=3.11`). Declare runtime dependencies:
    `fastmcp>=2.0`, `httpx>=0.27`, `pydantic>=2.0`, `pydantic-settings>=2.0`,
    `pyyaml>=6.0`, `python-dotenv>=1.0`. Declare dev dependencies:
    `pytest>=8.0`, `pytest-asyncio>=0.23`, `respx>=0.21`, `ruff>=0.5`.
    Configure `[tool.ruff]` for linting and `[tool.pytest.ini_options]` for
    asyncio mode.

#### 2. `mcp-vitaos/.env.example` (Create)

*   **Type / Scope**: Configuration template
*   **Proposed Changes**: Document all required environment variables:
    ```
    OBSIDIAN_API_KEY=your-api-key-here
    OBSIDIAN_BASE_URL=https://127.0.0.1:27124
    VAULT_ROOT=/absolute/path/to/VitaOS
    STAGING_DIR=  # defaults to {VAULT_ROOT}/.mcp_staging
    ```

#### 3. `mcp-vitaos/src/mcp_vitaos/__init__.py` (Create)

*   **Type / Scope**: Package init
*   **Proposed Changes**: Empty file. Package version is in `pyproject.toml`.

#### 4. `mcp-vitaos/src/mcp_vitaos/config.py` (Create)

*   **Type / Scope**: Configuration module
*   **Proposed Changes**: Define `Settings(BaseSettings)` with:
    ```
    class Settings(BaseSettings):
        obsidian_api_key: str
        obsidian_base_url: str = "https://127.0.0.1:27124"
        vault_root: Path
        staging_dir: Path | None = None  # computed as vault_root/.mcp_staging

        model_config = SettingsConfigDict(env_file=".env")

        @model_validator(mode="after")
        def set_staging_dir(self) -> Self:
            if self.staging_dir is None:
                self.staging_dir = self.vault_root / ".mcp_staging"
            return self
    ```
    Export a `get_settings()` function that caches a singleton.

#### 5. `mcp-vitaos/src/mcp_vitaos/obsidian_client.py` (Create)

*   **Type / Scope**: HTTP client wrapper
*   **Proposed Changes**: Define `ObsidianClient` class with:
    *   `__init__(self, base_url: str, api_key: str)`: Creates
        `httpx.AsyncClient` with `verify=False`, `base_url`, and
        `Authorization: Bearer {api_key}` default header.
    *   `async get_status(self) -> dict`: `GET /`
    *   `async read_file(self, vault_path: str) -> str`: `GET /vault/{path}`
        Returns raw markdown content.
    *   `async create_file(self, vault_path: str, content: str) -> None`:
        `PUT /vault/{path}` with `Content-Type: text/markdown` body.
        Raises `FileExistsError` if the API returns 409.
    *   `async list_directory(self, vault_path: str) -> list[dict]`:
        `GET /vault/{path}/` Returns list of `{name, type}` entries.
    *   `async search_text(self, query: str) -> list[dict]`:
        `POST /search/simple/` with `query` parameter. Returns list of
        matches with `filename`, `score`, and `matches` (context excerpts).
    *   `async search_jsonlogic(self, logic: dict) -> list[dict]`:
        `POST /search/` with JsonLogic body for structured metadata queries.
    *   `async close(self)`: Closes the `httpx.AsyncClient`.
    *   Error handling: All methods catch `httpx.HTTPStatusError` and raise
        `ObsidianAPIError(status_code, message, vault_path)`.

#### 6. `mcp-vitaos/src/mcp_vitaos/models/common.py` (Create)

*   **Type / Scope**: Shared Pydantic types
*   **Proposed Changes**:
    ```
    class ObsidianAPIError(Exception):
        status_code: int
        message: str
        vault_path: str | None

    class VitaOSToolError(Exception):
        tool_name: str
        detail: str
    ```

#### 7. `mcp-vitaos/src/mcp_vitaos/models/inbox.py` (Create)

*   **Type / Scope**: Inbox tool models
*   **Proposed Changes**:
    ```
    class InboxCaptureInput(BaseModel):
        title: str                    # e.g. "Aprender Rust"
        body: str = ""                # optional initial body text
        context: str = ""             # optional context text

    class InboxCaptureResult(BaseModel):
        path: str                     # "01 Inbox/Inbox - Aprender Rust.md"
        title: str
        captured_date: str            # "2026-11-20"
        status: Literal["created"]
    ```

#### 8. `mcp-vitaos/src/mcp_vitaos/models/tasks.py` (Create)

*   **Type / Scope**: Tasks tool models
*   **Proposed Changes**:
    ```
    class TaskItem(BaseModel):
        description: str              # task text without emoji markers
        source_file: str              # vault path of the containing note
        source_title: str             # note title (from filename or H1)
        due_date: str | None          # from 📅 emoji, ISO format
        scheduled_date: str | None    # from 🛫 emoji, ISO format
        done: bool                    # True if ✅ marker present
        done_date: str | None         # from ✅ emoji, ISO format
        priority: str | None          # from ⏫🔼🔽 emoji if present

    class TasksResult(BaseModel):
        date: str                     # today's date, ISO format
        tasks: list[TaskItem]
        total_count: int
    ```

#### 9. `mcp-vitaos/src/mcp_vitaos/models/projects.py` (Create)

*   **Type / Scope**: Project tool models
*   **Proposed Changes**:
    ```
    class ProjectStatusInput(BaseModel):
        project_name: str             # e.g. "Huerto automático"

    class ProjectStatus(BaseModel):
        name: str
        path: str                     # vault path
        status: str                   # from YAML: "active", "completed", etc.
        priority: str                 # from YAML: "low", "medium", "high"
        life_area: str                # from YAML
        expected_result: str          # ## Resultado esperado
        tasks: list[TaskItem]         # parsed from ## Próximas acciones
        notes: str                    # ## Notas section content
        evidence: str                 # ## Evidencia section content
    ```

#### 10. `mcp-vitaos/src/mcp_vitaos/models/search.py` (Create)

*   **Type / Scope**: Search tool models
*   **Proposed Changes**:
    ```
    class SearchInput(BaseModel):
        query: str                    # free-text search query
        max_results: int = 10

    class SearchMatch(BaseModel):
        path: str                     # vault path
        title: str                    # note title
        score: float                  # relevance score from API
        excerpt: str                  # text excerpt with match context

    class SearchResult(BaseModel):
        query: str
        matches: list[SearchMatch]
        total_count: int
    ```

#### 11. `mcp-vitaos/src/mcp_vitaos/models/study.py` (Create)

*   **Type / Scope**: Study session and record models
*   **Proposed Changes**:
    ```
    class StudySessionInput(BaseModel):
        subject: str                  # e.g. "Algebra superior"
        duration_minutes: int = 25    # default Pomodoro

    class StudySessionResult(BaseModel):
        session_id: str               # UUID
        subject: str
        started_at: str               # ISO datetime
        ends_at: str                  # ISO datetime
        duration_minutes: int

    class StudyRecordInput(BaseModel):
        subject: str                  # must match a known subject folder
        hours: float                  # e.g. 0.75
        difficulty: int               # 1-10
        performance: int              # 0-100
        activity: str = ""            # ## Actividad
        result: str = ""              # ## Resultado
        understood: str = ""          # ## Qué entendí
        not_understood: str = ""      # ## Qué no entendí
        next_step: str = ""           # ## Siguiente paso
        session_id: str | None = None # optional: link to a previous session

    class StudyRecordDraft(BaseModel):
        staging_path: str             # filesystem path to staged file
        filename: str                 # e.g. "Record - Estudio Algebra superior 2026-11-20.md"
        content_preview: str          # first ~500 chars of the rendered markdown
        target_vault_path: str        # where it will go on confirmation
        message: str                  # human-readable confirmation instructions

    class ConfirmStudyRecordInput(BaseModel):
        staging_path: str             # path returned by save_study_record

    class StudyRecordConfirmed(BaseModel):
        final_path: str               # vault path of the confirmed record
        filename: str
        status: Literal["confirmed"]
    ```

#### 12. `mcp-vitaos/src/mcp_vitaos/utils/frontmatter.py` (Create)

*   **Type / Scope**: YAML frontmatter utility
*   **Proposed Changes**:
    *   `parse_frontmatter(content: str) -> tuple[dict, str]`:
        Splits markdown content on the `---` delimiters. Returns the parsed
        YAML dict and the remaining body. Uses `yaml.safe_load`.
    *   `build_frontmatter(fields: dict) -> str`:
        Serializes a dict to YAML and wraps it in `---` delimiters. Uses
        `yaml.dump` with `default_flow_style=False`, `allow_unicode=True`.
    *   `build_note(frontmatter: dict, body: str) -> str`:
        Combines `build_frontmatter(frontmatter)` + body into a complete
        markdown string.

#### 13. `mcp-vitaos/src/mcp_vitaos/utils/tasks_parser.py` (Create)

*   **Type / Scope**: Tasks plugin syntax parser
*   **Proposed Changes**:
    *   `parse_task_line(line: str) -> TaskItem | None`:
        Given a markdown line like
        `- [x] Diseñar sistema de regado 📅 2026-08-24 ✅ 2026-09-06`,
        returns a `TaskItem` with extracted fields. Returns `None` if the
        line is not a task.
    *   Regex patterns:
        *   Checkbox: `r"^- \[([ xX])\] (.+)$"`
        *   Due date: `r"📅\s*(\d{4}-\d{2}-\d{2})"`
        *   Scheduled: `r"🛫\s*(\d{4}-\d{2}-\d{2})"`
        *   Done date: `r"✅\s*(\d{4}-\d{2}-\d{2})"`
        *   Priority: `r"(⏫|🔼|🔽)"`
    *   `extract_tasks_from_markdown(content: str, source_file: str) -> list[TaskItem]`:
        Splits content by lines, applies `parse_task_line` to each, returns
        all matched tasks.

#### 14. `mcp-vitaos/src/mcp_vitaos/tools/inbox.py` (Create)

*   **Type / Scope**: Inbox capture domain logic
*   **Proposed Changes**:
    *   `async capture_inbox(input: InboxCaptureInput, client: ObsidianClient) -> InboxCaptureResult`:
        1.  Compute `today = date.today().isoformat()`.
        2.  Build YAML frontmatter: `type: inbox`, `status: raw`,
            `captured: {today}`.
        3.  Build body:
            ```
            # {input.title}
            ## Entrada
            {input.body}
            ## Contexto
            {input.context}
            ## Procesamiento
            ```
        4.  Build filename: `Inbox - {input.title}.md`.
        5.  Build vault path: `01 Inbox/{filename}`.
        6.  Call `client.create_file(vault_path, note_content)`.
        7.  Return `InboxCaptureResult(path=vault_path, title=input.title,
            captured_date=today, status="created")`.

#### 15. `mcp-vitaos/src/mcp_vitaos/tools/tasks.py` (Create)

*   **Type / Scope**: Tasks query domain logic
*   **Proposed Changes**:
    *   `async get_tasks_today(client: ObsidianClient) -> TasksResult`:
        1.  Compute `today = date.today().isoformat()`.
        2.  List all `.md` files across the vault (or restrict to folders
            known to contain tasks: `03 Projects/`, `04 Estudios/`,
            `01 Inbox/`).
        3.  Read each file content via `client.read_file()`.
        4.  Extract tasks using `extract_tasks_from_markdown()`.
        5.  Filter: `not task.done AND (task.due_date == today OR
            (task.scheduled_date is not None AND task.scheduled_date <= today))`.
        6.  Return `TasksResult(date=today, tasks=filtered, total_count=len(filtered))`.
    *   Performance note: To avoid reading the entire vault, first attempt
        `client.search_text("- [ ]")` to narrow down files containing
        uncompleted tasks, then read only those files.

#### 16. `mcp-vitaos/src/mcp_vitaos/tools/projects.py` (Create)

*   **Type / Scope**: Project status domain logic
*   **Proposed Changes**:
    *   `async get_project_status(input: ProjectStatusInput, client: ObsidianClient) -> ProjectStatus`:
        1.  Build vault path: `03 Projects/Project - {input.project_name}.md`.
        2.  Read file via `client.read_file(vault_path)`.
        3.  Parse YAML frontmatter via `parse_frontmatter()`.
        4.  Extract section contents by splitting on `##` headings.
        5.  Parse tasks from `## Próximas acciones` section.
        6.  Return `ProjectStatus(...)` with all fields populated.

#### 17. `mcp-vitaos/src/mcp_vitaos/tools/search.py` (Create)

*   **Type / Scope**: Knowledge search domain logic
*   **Proposed Changes**:
    *   `async search_knowledge(input: SearchInput, client: ObsidianClient) -> SearchResult`:
        1.  Call `client.search_text(input.query)`.
        2.  Map API response to `SearchMatch` objects, limiting to
            `input.max_results`.
        3.  Derive `title` from the file path (strip folder prefix and
            `.md` extension).
        4.  Return `SearchResult(query=input.query, matches=..., total_count=...)`.

#### 18. `mcp-vitaos/src/mcp_vitaos/tools/study.py` (Create)

*   **Type / Scope**: Study session and record domain logic
*   **Proposed Changes**:
    *   Module-level dict `_active_sessions: dict[str, StudySessionResult]`
        for in-memory session tracking.
    *   `async start_study_session(input: StudySessionInput) -> StudySessionResult`:
        1.  Generate `session_id = uuid4().hex[:12]`.
        2.  Compute `started_at = datetime.now()` and
            `ends_at = started_at + timedelta(minutes=input.duration_minutes)`.
        3.  Store in `_active_sessions`.
        4.  Return `StudySessionResult(...)`.
    *   `async save_study_record(input: StudyRecordInput, settings: Settings, client: ObsidianClient) -> StudyRecordDraft`:
        1.  Read `current_period` from
            `client.read_file("00 System/VitaOS Config.md")` by parsing YAML
            frontmatter.
        2.  Compute `today = date.today().isoformat()`.
        3.  Build YAML frontmatter:
            ```yaml
            type: study-record
            date: {today}
            study: Ingeniería en Sistemas Computacionales
            period: {current_period}
            subject: {input.subject}
            hours: {input.hours}
            difficulty: {input.difficulty}
            performance: {input.performance}
            life_area: Educación
            ```
        4.  Build body:
            ```markdown
            # Record — Estudio {input.subject} — {today}

            ## Actividad
            {input.activity}

            ## Resultado
            {input.result}

            ## Qué entendí
            {input.understood}

            ## Qué no entendí
            {input.not_understood}

            ## Siguiente paso
            {input.next_step}
            ```
        5.  Build filename: `Record - Estudio {input.subject} {today}.md`.
        6.  Build staging path:
            `{settings.staging_dir}/study_records/{filename}`.
        7.  Create staging directory if it does not exist
            (`os.makedirs(..., exist_ok=True)`).
        8.  Write the markdown file to the staging path
            (`Path(staging_path).write_text(content, encoding="utf-8")`).
        9.  Compute target vault path:
            `04 Estudios/{study}/{period}/{subject}/{filename}`.
        10. Return `StudyRecordDraft(staging_path=..., filename=...,
            content_preview=content[:500], target_vault_path=...,
            message="Review the draft and call confirm_study_record to save
            it to VitaOS, or discard it.")`.
        11. If `input.session_id` is provided, remove the session from
            `_active_sessions`.
    *   `async confirm_study_record(input: ConfirmStudyRecordInput, settings: Settings, client: ObsidianClient) -> StudyRecordConfirmed`:
        1.  Read the staged file from `input.staging_path`.
        2.  Parse its YAML frontmatter to extract `study`, `period`,
            `subject`.
        3.  Resolve target vault path:
            `04 Estudios/{study}/{period}/{subject}/{filename}`.
        4.  Call `client.create_file(target_vault_path, content)`.
        5.  Delete the staged file from the filesystem.
        6.  Return `StudyRecordConfirmed(final_path=target_vault_path,
            filename=..., status="confirmed")`.

#### 19. `mcp-vitaos/src/mcp_vitaos/server.py` (Create)

*   **Type / Scope**: MCP server entry point
*   **Proposed Changes**:
    *   Create `FastMCP("MCP VitaOS")` instance.
    *   On startup: instantiate `Settings`, create `ObsidianClient`,
        verify connectivity via `client.get_status()`.
    *   Register tools using `@mcp.tool()` decorators:
        *   `capture_inbox(title: str, body: str = "", context: str = "") -> str`
        *   `get_tasks_today() -> str`
        *   `get_project_status(project_name: str) -> str`
        *   `search_knowledge(query: str, max_results: int = 10) -> str`
        *   `start_study_session(subject: str, duration_minutes: int = 25) -> str`
        *   `save_study_record(subject: str, hours: float, difficulty: int, performance: int, activity: str = "", result: str = "", understood: str = "", not_understood: str = "", next_step: str = "", session_id: str | None = None) -> str`
        *   `confirm_study_record(staging_path: str) -> str`
    *   Each tool function: construct the Pydantic input model from args,
        call the domain function, serialize the result model to JSON string,
        return it.
    *   `if __name__ == "__main__": mcp.run()`.
    *   On shutdown: call `client.close()`.

#### 20. `mcp-vitaos/tests/conftest.py` (Create)

*   **Type / Scope**: Shared test fixtures
*   **Proposed Changes**:
    *   `mock_client` fixture: Creates a `respx`-mocked `ObsidianClient`
        with preset responses for common vault operations.
    *   `sample_settings` fixture: Returns a `Settings` instance pointing
        to a temporary directory as `vault_root`.
    *   `staging_dir` fixture: Creates and cleans up a temporary staging
        directory.

#### 21. `mcp-vitaos/tests/test_inbox.py` (Create)

*   **Type / Scope**: Unit tests for `capture_inbox`
*   **Proposed Changes**:
    *   Test: creates file with correct path, frontmatter, and body.
    *   Test: title with special characters is sanitized in filename.
    *   Test: `ObsidianAPIError` on 409 (file already exists) is propagated.

#### 22. `mcp-vitaos/tests/test_tasks.py` (Create)

*   **Type / Scope**: Unit tests for `get_tasks_today` and `tasks_parser`
*   **Proposed Changes**:
    *   Test: `parse_task_line` extracts due date, scheduled date, done
        status, and priority from a standard Tasks-plugin line.
    *   Test: `get_tasks_today` filters correctly for today's date.
    *   Test: completed tasks are excluded.
    *   Test: tasks with only `🛫` (scheduled, no due) are included if
        scheduled_date <= today.

#### 23. `mcp-vitaos/tests/test_projects.py` (Create)

*   **Type / Scope**: Unit tests for `get_project_status`
*   **Proposed Changes**:
    *   Test: parses YAML frontmatter from a sample project file.
    *   Test: extracts tasks from `## Próximas acciones`.
    *   Test: returns 404-equivalent error when project does not exist.

#### 24. `mcp-vitaos/tests/test_search.py` (Create)

*   **Type / Scope**: Unit tests for `search_knowledge`
*   **Proposed Changes**:
    *   Test: maps REST API search response to `SearchResult`.
    *   Test: respects `max_results` limit.
    *   Test: empty query returns empty results without error.

#### 25. `mcp-vitaos/tests/test_study.py` (Create)

*   **Type / Scope**: Unit tests for study session and record tools
*   **Proposed Changes**:
    *   Test: `start_study_session` returns valid session with correct
        timestamps.
    *   Test: `save_study_record` creates staged file with correct YAML
        frontmatter matching TPL - Study Record template.
    *   Test: `save_study_record` reads `current_period` from VitaOS Config.
    *   Test: `confirm_study_record` moves staged file to correct vault
        path and deletes the staged copy.
    *   Test: `confirm_study_record` fails cleanly if staging_path does not
        exist.
    *   Test: difficulty validation (1-10), performance validation (0-100).

#### 26. `mcp-vitaos/README.md` (Create)

*   **Type / Scope**: Project documentation
*   **Proposed Changes**: Installation instructions (`pip install -e .`),
    configuration steps (copy `.env.example`, fill in API key), usage
    examples (run with `fastmcp run src/mcp_vitaos/server.py` or
    `python -m mcp_vitaos.server`), Antigravity integration config
    (MCP server entry in `mcp_config.json`).

#### 27. `VitaOS/.stignore` (Modify — if exists, or Create)

*   **Type / Scope**: Syncthing ignore file
*   **Proposed Changes**: Add `.mcp_staging/` pattern to prevent staged
    draft files from being synced to other devices.

### Verification Plan

*   **Build/Install**: `pip install -e ".[dev]"` succeeds without errors.
*   **Unit Tests**: `pytest tests/ -v` — all 25+ tests pass.
*   **Static Analysis & Linting**: `ruff check src/ tests/` — zero violations.
*   **Formatting**: `ruff format --check src/ tests/` — no diffs.
*   **Test Coverage Requirement**: 90%+ branch coverage on `tools/` and
    `utils/` modules (`pytest --cov=mcp_vitaos --cov-branch`).
*   **Integration Smoke Test (Manual)**:
    1.  Start Obsidian with Local REST API enabled.
    2.  Run `fastmcp run src/mcp_vitaos/server.py`.
    3.  From an MCP client, call `capture_inbox` → verify file appears in
        `01 Inbox/`.
    4.  Call `get_tasks_today` → verify task list matches vault state.
    5.  Call `save_study_record` → verify staged file exists in
        `.mcp_staging/study_records/`.
    6.  Call `confirm_study_record` → verify file appears in
        `04 Estudios/` and staged copy is deleted.
    7.  Verify Home.md Dataview queries reflect the new record.

--------------------------------------------------------------------------------

*Drafted with EGM*
