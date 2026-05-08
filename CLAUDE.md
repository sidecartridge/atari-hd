# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working
with code in this repository.

`atari-hd` is a standalone, stdlib-only Python tool that builds raw Atari
ST hard-disk images in three on-disk formats: AHDI (ICD), PPDRIVER (Peter
Putnik), and HDDRIVER (Uwe Seimet). Output is a `.img` file that boots on
real hardware (via SidecarTridge / ACSI2STM / SatanDisk / direct media)
or in emulators (Hatari, STeem). The tool ships both a curses-free
terminal UI (`tui/`) and a scriptable CLI mode in `atari_hd.py`.

This repository was extracted from `scripts/atari-hd/` of
`sidecartridge/md-drives-emulator` and now lives as its own repo.

## Build & test commands

There is no build step — Python 3.10+ on `PATH` is the only requirement.

```bash
# Run the TUI (default).
python3 atari_hd.py

# Run the CLI in prompt or scripted mode (see README "CLI" section).
python3 atari_hd.py --size 256M --format ahdi --auto-partition out.img

# Print version (sourced from version.txt, the single source of truth).
python3 atari_hd.py --version

# Stdlib unittest suite. 68 tests, ~3 s.
python3 -m unittest discover tests -v
```

The driver-binary integration test
(`tests/test_auto_partition.py::test_plan_image_accepts_default_output`)
is gated behind `ATARI_HD_TEST_DRIVER` because `ICDBOOT.PRG` is
third-party freeware that can't be redistributed. Set
`ATARI_HD_TEST_DRIVER=/path/to/ICDBOOT.PRG` to opt in; otherwise the
test cleanly skips.

The real-hardware byte-parity harness lives at `tests/realhw_parity.py`
and runs *manually* against user-supplied reference images formatted by
genuine ICD / PPDRIVER tools — see its module docstring for usage.

## Releases and installer scripts

Releases are tag-driven. The flow is:

1. Bump `version.txt` and commit (e.g. `0.1.1`).
2. `make tag` — Makefile prefixes with `v` and pushes
   `v$(cat version.txt)` to origin.
3. `.github/workflows/release.yml` triggers on tags matching
   `v[0-9]*`. It runs `sed` on the in-tree `install.sh` /
   `install.ps1` to replace the `__RELEASE_REF__` placeholder with
   the tag (so `releases/download/v0.1.0/install.sh` self-installs
   `v0.1.0` with no extra flags), packages a runtime tarball
   (everything except `tests/`, `drivers/`, `epics/`, `.github/`,
   `Makefile`, `CLAUDE.md`, `__pycache__/`) under a single
   `atari-hd/` wrapper directory, and uploads three release assets:
   - `atari-hd.tar.gz` (the runtime package, with substituted
     installers inside it for the offline-uninstall path)
   - `install.sh` (POSIX bootstrap, substituted)
   - `install.ps1` (Windows bootstrap, substituted)
4. The release is marked `latest`, so the URLs in the README
   (`releases/latest/download/...`) automatically point at the new
   version.

`install.sh` and `install.ps1` only accept release tags as `--ref` /
`$env:ATARI_HD_REF` — branches and commit SHAs are explicitly
rejected with a clear error pointing at `git clone`. When `--ref` is
unset, the installer falls back to the substituted default ref (the
release tag, when running from a release asset) or to `latest` (when
the placeholder is still present, i.e. running from a clone or the
unsubstituted file). Both installers are idempotent and support
`--uninstall` / `-Uninstall` to remove what they installed.

The runtime tarball includes `install.sh` / `install.ps1` *inside*
the package too — that's intentional, so `sh
~/.local/share/atari-hd/install.sh --uninstall` works offline after
install.

Smoke-check before committing changes to either:

```bash
sh -n install.sh                              # POSIX syntax check
# Windows: open in pwsh and run -WhatIf, or rely on PR review
```

End-to-end installer behavior can only be verified after a real
release lands on GitHub, since the installers fetch from
`releases/latest/download/...`. Don't claim a fix works until you've
actually re-run `curl ... | sh` against the live endpoint.

## Repository layout

```
atari-hd/
├── atari_hd.py          Top-level entry point, writer + parser
├── tui/                 Curses-free terminal UI (plain ANSI)
├── assets/              ICD + PPDRIVER boot-asset blobs
├── tools/               Stdlib validators for user-supplied drivers
├── tests/               unittest suite + parity harnesses
├── atari-hd, atari-hd.cmd   POSIX / Windows launcher shims
├── install.sh, install.ps1  One-line installers
├── BOOTABLE.md          Per-format bootable-image guide
├── README.md            User-facing docs
├── version.txt          Single-line semver, read by --version
├── drivers/             User-supplied third-party drivers (gitignored)
└── epics/               Local design docs / story trackers (gitignored)
```

`drivers/` and `epics/` are gitignored because the first holds
non-redistributable third-party binaries (`ICDBOOT.PRG`, HDDriver
binaries) and the second holds local working notes that don't need to
be public.

The test suite uses `tests/_support.py` to bootstrap `sys.path` so
`import atari_hd` works regardless of cwd. Don't replace that with a
`pip install -e .` workflow without discussing — the stdlib-only
constraint is intentional.

## Hard-disk specs: validate against the Atari Compendium via `/notebooklm`

When working on Atari ST hard-disk on-disk formats — partition tables
(AHDI / MBR / XGM / EBR), partition idents (GEM / BGM / XGM), the
FAT16 BPB used by TOS, the dual-BPB hybrid layout used by PPDRIVER /
HDDRIVER, partition-size caps and TOS-version rules, or any related
low-level detail — use the `/notebooklm` skill against the **Atari
ST/STE/TT/Falcon — Technical Reference** notebook as the source of
truth before making non-trivial claims in code or docs. The notebook
indexes the Atari Compendium and related references; the skill opens
a fresh browser session per question.

Applies anywhere these surfaces are touched: `atari_hd.py`, `tui/`,
the test suite under `tests/`, and any docstring or `CLAUDE.md` /
`README.md` / `BOOTABLE.md` that describes the on-disk format.

Workflow: ask focused questions, follow up on gaps (each NotebookLM
answer ends with "Is that ALL you need to know?" — read it and
decide), then record the non-obvious conclusions in a docstring or
comment so the next reader doesn't have to re-validate.

Drift example we already caught with this skill: the "first AHDI
partition must be GEM" rule was framed as a TOS boot rule across
`atari_hd.py`, the TUI, the test suite and the README. The Compendium
clarifies that TOS itself only checks the boot flag (bit 7 of the
AHDI flag byte); the GEM-on-slot-0 clamp is a *legacy-driver*
compatibility default (original AHDI / SCSI Tools required it; modern
drivers — HDDRIVER, PPDRIVER, ICD Pro — accept BGM boot up to 512 MB).
The clamp stayed in the code but the framing was corrected. That's
the kind of mistake this validation step exists to catch.

## Editing guardrails

- **Stdlib only.** No `pip install`, no `requirements.txt`, no
  third-party imports in `atari_hd.py`, `tui/`, `tests/`, or `tools/`.
  The promise to users ("Python 3.10+ on PATH and you're done") only
  holds if we never break it.
- **`drivers/` and `epics/` are user territory.** They're gitignored
  on purpose. Don't add files there from code; don't write tests that
  fail when they're empty (gate behind env vars instead — see
  `ATARI_HD_TEST_DRIVER`).
- **`assets/*.bin` are reference blobs**, not source. Only regenerate
  them from a verified-real-hardware capture, with the provenance
  recorded in a comment or commit message.
- **`version.txt` is the source of truth** for `--version`. Bump it
  when the user-visible behavior changes; don't hardcode the version
  string anywhere else.
- **TUI is plain ANSI**, not curses. See `tui/DECISIONS.md` for the
  rationale. Don't reach for `curses` or any TUI library without
  reopening that decision.

## Working style

These behavioral guidelines bias toward caution over speed. For trivial
tasks, use judgment.

### 1. Think before coding

Before implementing:
- State your assumptions explicitly. If uncertain, ask.
- If multiple interpretations exist, present them — don't pick silently.
- If a simpler approach exists, say so. Push back when warranted.
- If something is unclear, stop. Name what's confusing. Ask.

### 2. Simplicity first

Minimum code that solves the problem. Nothing speculative.
- No features beyond what was asked.
- No abstractions for single-use code.
- No "flexibility" or "configurability" that wasn't requested.
- No error handling for impossible scenarios.
- If you write 200 lines and it could be 50, rewrite it.

Ask: "Would a senior engineer say this is overcomplicated?" If yes,
simplify.

### 3. Surgical changes

Touch only what you must. Clean up only your own mess.
- Don't "improve" adjacent code, comments, or formatting.
- Don't refactor things that aren't broken.
- Match existing style, even if you'd do it differently.
- If you notice unrelated dead code, mention it — don't delete it.
- When your changes orphan an import/variable/function, remove it.
  Don't remove pre-existing dead code unless asked.

The test: every changed line should trace directly to the user's request.

### 4. Goal-driven execution

Define success criteria. Loop until verified.
- "Add validation" → "Write tests for invalid inputs, then make them
  pass"
- "Fix the bug" → "Write a test that reproduces it, then make it pass"
- "Refactor X" → "Ensure tests pass before and after"

For multi-step tasks, state a brief plan with a verification check per
step.

### 5. No AI attribution

Never add AI-tool attribution to commits, PR descriptions, code
comments, docs, or any other artifact. This means **no**:
- "Generated with Claude Code", "Co-authored by Claude", "Made with
  ChatGPT", or any similar phrasing.
- `Co-Authored-By: Claude …`, `Co-Authored-By: ChatGPT …`, or any
  other AI co-author trailer.
- "AI-assisted", "written with the help of an LLM", etc., as
  comments or changelog entries.

Write the message as the human author. Do not mention AI tools used
to produce the work.

---

Keep this file updated when new repo-specific workflow rules or
on-disk-format gotchas are discovered.
