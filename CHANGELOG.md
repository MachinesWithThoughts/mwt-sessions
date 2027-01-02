# Changelog

Notable changes in each version, newest first.

## v00.00.14 - 2027-01-01

- Recognize Windows package-manager launchers such as `codex.CMD` without crashing
  the resume dialog.
- Use PowerShell for Windows COPY/SAVE commands, including quoted paths and
  arguments, restored shell context, and stopping on a missing working directory.
- Save Windows launchers as UTF-8 `.ps1` files without Unix-only permission calls;
  keep executable private `.sh` files on macOS/Linux.
- Skip missing optional OpenCode session tables without reporting an unsupported
  schema; continue warning about incompatible tables that actually exist.
- Native Windows batch execution still requires Windows validation. This release
  does not repair Codex daemon installation or Windows mount-point errors.

## v00.00.13 - 2026-12-29

- Stop warning when a session transcript reaches a read limit; keep the limits
  and warnings for malformed or unreadable data. Remove the obsolete `--warnings`
  option.

## v00.00.12 - 2026-12-29

- Run `sessions .` to resume the newest matching session in the current directory,
  just like `sessions --last`.

## v00.00.11 - 2026-12-26

- `--run` finds sessions by folder name, folder path, or ID as well as by title.
- Show `CLI` for Codex terminal sessions that were labeled `IDE`.
- Count session files that were only partly read in one warning line. `--warnings`
  lists them.

## v00.00.10 - 2026-12-26

- Choose **Desktop** (`d`) or **CLI** (`c`) in the resume dialog when a session can
  open in both. `--launch desktop` and `--launch cli` do the same for `--run` and
  `--last`, and set the first choice in the TUI.
- Open Codex and OpenCode sessions in their macOS apps.
- Open the Cline app for Cline sessions that started there. Cline cannot open a
  chosen session, so the dialog names the one to select. COPY and SAVE keep the
  terminal command.
- Offer Claude Desktop for all Claude Code sessions on macOS, except subagents.
- Fix Claude Desktop resumes that failed with "--desktop requires signing in".
- Fix Claude Code titles that were missing or out of date after a rename.
- Show forked Claude Code sessions that were hidden behind their parent.
- Show `CLI` as the origin of OMP sessions, and `Desktop` for Codex Desktop sessions.
- Run the regression tests on macOS without touching the clipboard.
- Add the MIT license.

## v00.00.09 - 2026-12-26

- Resume Claude Code sessions that started in Claude Desktop with
  `claude --desktop --resume`.

## v00.00.08 - 2026-12-26

- Add the `Origin` column: `CLI`, `Desktop`, `IDE`, `SDK`, or `Unknown`.

## v00.00.07 - 2026-12-26

- Page with Ctrl+F and Ctrl+B, and jump to the first or last row with `<` and `>`.

## v00.00.06 - 2026-12-26

- First public release, with a Homebrew formula and the `sessions` command.
- Limit how much is read from each session file, and skip malformed records with a
  warning.
- Make an explicit `--cline-data-dir` override inherited Cline settings.
- Find agent executables before changing directory.
- Clear inherited OMP profile settings in saved launch scripts.
- Remove terminal control characters from warnings.
- Add regression tests.
