# mwt-sessions

A local terminal browser for saved Codex, Claude Code, OpenCode, OMP, and Cline
sessions. Search and sort metadata, inspect recorded working directories, export
lists, or resume a selected session in the terminal or, on macOS, in its desktop app.

Current version: `v00.00.14`. See [CHANGELOG.md](CHANGELOG.md) for what changed.

## Homebrew installation

Install from the Machines With Thoughts tap:

```sh
brew tap MachinesWithThoughts/tap
brew install machineswiththoughts/tap/mwt-sessions
sessions                  # interactive TUI browser
sessions --list           # CLI plain-text listing
sessions --version
```

`mwt-sessions` is the primary command; `sessions` is a symlink to it. Homebrew
installs Python and the pinned Textual dependencies in a private environment;
normal launches do not need uv or download dependencies. The relevant agent CLI
is still required on `PATH` to resume a session, except to open a Codex or OpenCode
session in its desktop app. If another package already owns
`sessions`, resolve that conflict deliberately rather than using force-overwrite.

Source-checkout usage is documented below.

## Requirements and running from source

- `uv`, which manages Python and dependencies automatically.
- The relevant agent CLI on `PATH` only when resuming sessions in the terminal, and
  for Claude Code and Cline also when opening their desktop apps.

The script declares Python 3.11+ and Textual (`>=6,<9`) in its inline metadata.
On first launch, uv downloads Python if needed and installs the dependencies;
subsequent launches reuse its cache. Normal uv configuration applies. For an
optional offline launch after setup, use `UV_OFFLINE=1 ./run.sh`.

The application reads session metadata locally. A resumed agent can use the
network and modify files under its normal settings. The examples below use
`sessions`, the Homebrew-installed command; from a source checkout use
`./run.sh` (or `uv run --script mwt-sessions.py`) in its place.

Source-checkout command equivalents:

```sh
./build.sh                   # compile-check the Python source without executing it
./run.sh --version          # version, build timestamp, and relative age
./run.sh                    # interactive TUI browser; requires a terminal
./run.sh --list             # CLI plain-text listing
./run.sh --json             # full metadata; sensitive, not anonymized
./run.sh --tsv              # full metadata; sensitive, not spreadsheet-sanitized
```

The equivalent direct invocation is:

```sh
uv run --script mwt-sessions.py --list
```

## Regression checks

After the dependencies are cached, run the regression tests offline:

```sh
UV_OFFLINE=1 uv run --with 'textual>=6,<9' --no-project python -m unittest discover -s tests -v
```

The tests use temporary fixture stores, not real session stores or network access.

## Example sessions

![Session browser showing Codex, Claude Code, OpenCode, OMP, and Cline sessions with provider colors, origin labels, and emoji task titles](docs/screenshots/sessions.png)

Launch the TUI with `sessions`; browse by tool, project, or task with
`sessions --list`:

```sh
sessions
sessions --list
sessions --tool codex --list
sessions --tool claude --list
sessions --tool opencode --list
sessions --tool omp --list
sessions --tool cline --list
sessions --tool codex --tool claude --list
sessions --directory inventory-api --list
sessions --search 'health-check rollout' --sort directory --list
sessions --all --include-subagents --limit 20 --list
```

Missing stores are normal and produce no sessions. By default, the app shows
active, non-subagent sessions, newest first. `--all` includes archived sessions;
`--include-subagents` includes subagents. These are saved sessions, not a list of
currently running processes.

## Session origin

The `Origin` column reports `CLI`, `Desktop`, `IDE`, `SDK`, or `Unknown` using
explicit provider metadata: Codex `source`/`originator`, Claude Code
`entrypoint`, and Cline `source` when recorded. A Codex Desktop or
terminal `originator` takes precedence, because both can record `source` as `vscode`. OMP sessions
are always `CLI`, because OMP runs only in the terminal. OpenCode and older
records without an explicit field show `Unknown`; the app never guesses from
titles, directories, or installed applications. Origin is included in the
details pane, search, sorting, and JSON/TSV exports, and is shown in plain
listings.

### Desktop or CLI

When a session can open in both places, the resume dialog lets you choose
**Desktop** (`d`) or **CLI** (`c`). The session's origin is selected first, and the
command shown is the one COPY and SAVE keep. For `--run` and `--last`, use
`--launch desktop` or `--launch cli`; the default, `auto`, follows the origin. In the
TUI, `--launch` changes which choice is selected first.

![Resume dialog with Desktop selected, a CLI alternative, the launch command, and COPY, SAVE, Run and Cancel buttons](docs/screenshots/resume.png)

| Tool | Desktop choice | Offered for |
| --- | --- | --- |
| Claude Code | `claude --desktop --resume <id>` | All sessions on macOS; Desktop-origin sessions elsewhere |
| Codex | `codex://threads/<id>` link | All sessions in the default store, on macOS |
| OpenCode | `opencode://session/<id>` link | All sessions in the default store, on macOS with `OpenCode.app` installed |
| Cline | Opens the app only; select the named session there | Desktop-origin sessions in the default store, on macOS with `Cline.app` installed |

Subagents and OMP always use the terminal. OpenCode does not record where a session
started, so its origin is `Unknown` and CLI is selected first. Claude Desktop must
be signed in, and Claude refuses to open a session there while it is still open
elsewhere. Cline has no way to open a chosen session in its app, so COPY and SAVE
keep the terminal command for it.

## Supported stores

| Tool | Default root | Sources | Resume executable |
| --- | --- | --- | --- |
| Codex | `~/.codex` | SQLite thread metadata, JSONL index and rollouts | `codex` |
| Claude Code | `~/.claude` | History, project indexes, transcripts and custom titles | `claude` |
| OpenCode | `~/.local/share/opencode` | SQLite `session` / `session_v2` and legacy JSON | `opencode` |
| OMP | `~/.omp/agent` | JSONL sessions, nested subagents and gzip archives | `omp2` |
| Cline | `~/.cline/data` | SQLite sessions, mirrored JSON and search-index titles | `cline` |

Override roots with `--codex-home`, `--claude-home`, `--opencode-home`,
`--omp-home`, `--cline-home`, or `--cline-data-dir`. Environment defaults include
`CODEX_HOME`, `CLAUDE_CONFIG_DIR`, `XDG_DATA_HOME`, `PI_CODING_AGENT_DIR`,
`CLINE_DIR`, and `CLINE_DATA_DIR`. Named OMP profiles use `OMP_PROFILE` or
`PI_PROFILE` and can select a different default agent directory.

Claude Code keeps a separate sign-in for each `CLAUDE_CONFIG_DIR` value, so resume,
COPY, and SAVE set it only for a non-default `--claude-home` and otherwise keep the
value you already use. For the default `~/.claude`, it is left unset.

An explicit `--cline-data-dir` takes precedence over inherited
`CLINE_SESSION_DATA_DIR` and `CLINE_DB_DATA_DIR` for discovery, resume, COPY, and
SAVE. It selects the chosen data directory's `sessions` and `db` subdirectories.
Without that explicit option, the component environment overrides remain
supported. Do not run fixture checks against your real home directory.

## Interactive controls and resuming

Click table headers to sort; use the search box or `/` to filter. Arrow keys and
`h`/`j`/`k`/`l` navigate the table. Ctrl+F or PageDown moves down one page; Ctrl+B
or PageUp moves up one page. `<` selects the first row and `>` selects the last
row. These navigation shortcuts apply while the table has focus; `<` and `>`
remain normal characters in the search box. `s` cycles sort columns, `r`
refreshes, and `q` or Ctrl+Q quits. Enter or double-click opens a resume
confirmation; Run hands the terminal to the selected agent or opens its desktop app.

These commands **immediately launch an agent without the confirmation dialog**:

```sh
sessions --tool codex --run 'Fix duplicate items in paginated responses'
sessions --run inventory-api # newest session in a folder with this name
sessions --last             # newest matching session in the current directory
sessions .                  # shortcut for --last
```

`--run` accepts a session title, folder name, folder path, or ID. Exact matches come
before partial ones, and the newest match wins. ID prefixes need at least eight
characters. A name as the first argument also implies `--run`; a lone `.` as the
first argument implies `--last`, honoring the same filters. Use explicit listing flags
when browsing. The selected tool runs with your normal credentials and project
configuration and may read/write files or contact external services. Codex resume
uses the current configured model/provider rather than necessarily retaining the
saved session's settings.

COPY produces a shell-quoted launch expression that changes to the recorded
working directory and runs the command shown, with the relevant environment
overrides and removals. On macOS/Linux, SAVE uses the same context in a unique
executable script (`mwt-sessions-*.sh`) with private `0700` permissions. On Windows,
COPY uses PowerShell and SAVE writes a UTF-8 PowerShell script
(`mwt-sessions-*.ps1`) in the standard temporary directory, using Windows file
access controls rather than Unix permissions. Both preserve tool-specific
settings, including removal of
inherited OMP profile variables when required; neither dumps your environment or
copies unrelated secrets. Cline component overrides that were absent when the
command was prepared are explicitly unset, so a later shell cannot silently
select a different store. Environment setup uses shell built-ins, not an `env`
executable looked up inside the project. Other environment settings are inherited
when the command or script is run. The PowerShell expression stops before launching
if the working directory is unavailable, and restores the calling shell's
working directory and provider environment afterward. Delete saved launchers
when no longer needed.

### Windows source checkout

From PowerShell, run the source with Python 3.11 or newer through uv:

```powershell
uv run .\mwt-sessions.py
uv run .\mwt-sessions.py --list
```

Package-manager launchers such as `codex.CMD` and mixed-case `.exe` names are
recognized. COPY is a PowerShell expression; saved `.ps1` files are subject to
your normal PowerShell execution policy. The app does not weaken that policy.
PowerShell generation and execution are tested using PowerShell 7 on Linux;
native Windows batch-launch execution still needs Windows validation.

Each agent CLI must also work independently. Codex errors about a missing daemon
or an untrusted mount point come from Codex's installation, not the session
browser. This release does not repair that installation or automatically bypass
the daemon.

Executable lookup is anchored to an absolute path before changing directories,
including when `PATH` contains relative entries; the selected symlink pathname is
preserved. Keep your `PATH` and installed agent executables trusted.

## Input limits and warnings

OpenCode stores may contain `session`, `session_v2`, or both. Missing optional
tables are skipped normally; existing tables with incompatible required columns
still produce warnings. No database is modified to address a schema warning.

JSONL readers limit each record to 1 MiB and each file's decompressed scan to
16 MiB, including gzip archives. They stop silently when a byte limit is reached,
so metadata or sessions beyond that point may be missing. JSON documents larger than
16 MiB are skipped with a warning. Records with invalid known metadata field or
container types are skipped with warnings while healthy records continue to be
collected. Validated metadata is limited to 32 levels of nesting. Duplicate
warnings are collapsed as they occur, and each collection retains at most 256
warnings, including a suppression notice if that limit is reached. Claude Code titles
are also read from the last 1 MiB of each transcript, where renames are appended; a
title you chose takes precedence over Claude's generated one. CLI warnings
are sanitized for terminal display. These limits do not make untrusted session
stores safe.

## Privacy and exports

- Session titles and paths are private metadata. Cline can derive a title from the
  first 200 characters of a prompt. The app does not redact secrets in output.
- Full metadata exports remain sensitive, not anonymized. JSON, TSV, screenshots,
  clipboard contents, and saved launch scripts can disclose titles, session IDs,
  local paths, and store locations. Never publish real output.
- TSV output remains raw and lossless: values are not terminal- or
  spreadsheet-sanitized. Treat exported text as untrusted, including spreadsheet
  formulas, and do not open it as an executable document.
- Keep session stores, databases, transcripts, real exports, launchers, credentials,
  personal configuration, logs, and caches out of published files. Use synthetic
  sessions for shared screenshots. `.gitignore` is not a security audit; inspect
  files before distributing them.

## License

[MIT](LICENSE)
