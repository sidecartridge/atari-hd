#!/usr/bin/env sh
# atari-hd one-line installer (macOS / Linux).
#
# Downloads the runtime tarball from a tagged GitHub Release and
# installs it under $prefix. The trust boundary is HTTPS to
# github.com.
#
# Usage (always-latest):
#     curl -fsSL https://github.com/sidecartridge/atari-hd/releases/latest/download/install.sh | sh
#
# Usage (pinned to a specific release):
#     curl -fsSL https://github.com/sidecartridge/atari-hd/releases/latest/download/install.sh \
#         | ATARI_HD_REF=v0.1.0 sh
#
# Optional environment / flags:
#     ATARI_HD_REF=v0.1.0           (or --ref=v0.1.0)
#         Install a specific release tag (must exist on GitHub
#         Releases). When unset, the installer pulls the *latest*
#         release. Branches / commit SHAs are NOT supported in this
#         model -- clone the repo for development installs.
#     ATARI_HD_PREFIX=/opt          (or --prefix=/opt)
#         Install root. Defaults to ~/.local. Tarball lands under
#         $prefix/share/atari-hd/, shim at $prefix/bin/atari-hd.
#     ATARI_HD_UNINSTALL=1          (or --uninstall)
#         Run uninstall mode: remove $prefix/share/atari-hd/ and
#         $prefix/bin/atari-hd (only). Leaves user data and the
#         drivers/ tree alone.
#     ATARI_HD_YES=1                (or --yes / -y)
#         Skip the uninstall confirmation prompt. Required when
#         running uninstall mode through `curl ... | sh` (no TTY
#         on stdin to read a y/N from).
#
# The script:
#   1. Downloads the release tarball (latest by default, or $REF).
#   2. Extracts the package into the install dir.
#   3. Writes a shim at $prefix/bin/atari-hd that exec's atari_hd.py.
#   4. Tells the user how to add $prefix/bin to PATH if it isn't.
#
# Idempotent. No sudo for the default prefix. Re-running fetches
# whatever the latest release currently points at and replaces the
# install in place.

set -eu

REPO="sidecartridge/atari-hd"
DEFAULT_PREFIX="${HOME}/.local"

# DEFAULT_REF is rewritten by the release CI (release.yml) before this
# script is uploaded as a release asset. After substitution it becomes
# the release tag (e.g. v0.1.0), so a user fetching install.sh from
# releases/download/v0.1.0/install.sh installs that exact version with
# no extra flags. When the placeholder is still here (running from a
# clone, or fetched off main / a feature branch), the value won't look
# like a tag and we fall back to "latest". Note: don't reference the
# placeholder string itself in the fall-back check -- sed would rewrite
# it too and the check would clear the just-substituted ref.
DEFAULT_REF="__RELEASE_REF__"
case "$DEFAULT_REF" in
    v[0-9]*) ;;
    *) DEFAULT_REF="" ;;
esac

REF="${ATARI_HD_REF:-$DEFAULT_REF}"
PREFIX="${ATARI_HD_PREFIX:-$DEFAULT_PREFIX}"
UNINSTALL="${ATARI_HD_UNINSTALL:-}"
ASSUME_YES="${ATARI_HD_YES:-}"

# Parse argv flags (overrides env).
while [ $# -gt 0 ]; do
    case "$1" in
        --ref=*)    REF="${1#*=}" ;;
        --ref)      REF="${2:?}"; shift ;;
        --prefix=*) PREFIX="${1#*=}" ;;
        --prefix)   PREFIX="${2:?}"; shift ;;
        --uninstall) UNINSTALL=1 ;;
        --yes|-y)   ASSUME_YES=1 ;;
        -h|--help)
            sed -n '2,/^set -eu/p' "$0" | sed 's/^# \{0,1\}//; /^set -eu/d'
            exit 0
            ;;
        *)
            echo "atari-hd installer: unknown argument $1" >&2
            echo "  Try --help for usage." >&2
            exit 2
            ;;
    esac
    shift
done

INSTALL_DIR="$PREFIX/share/atari-hd"
BIN_DIR="$PREFIX/bin"
SHIM_PATH="$BIN_DIR/atari-hd"
# Refs in the new model are release tags only (e.g. v0.1.0). Reject
# anything that doesn't look like one early -- branches / SHAs do not
# have release artefacts and would just 404 from GitHub.
if [ -n "$REF" ]; then
    case "$REF" in
        v[0-9]*) ;;
        *)
            echo "atari-hd installer: '$REF' is not a release tag." >&2
            echo "  This installer only supports release tags (e.g." >&2
            echo "  v0.1.0). For development installs, clone the repo:" >&2
            echo "    git clone https://github.com/$REPO.git" >&2
            exit 2
            ;;
    esac
    REF_LABEL="$REF"
    TARBALL_URL="https://github.com/$REPO/releases/download/$REF/atari-hd.tar.gz"
else
    REF_LABEL="latest"
    TARBALL_URL="https://github.com/$REPO/releases/latest/download/atari-hd.tar.gz"
fi

say() { printf '%s\n' "$*"; }
warn() { printf '%s\n' "$*" >&2; }


# -----------------------------------------------------------------
# Uninstall path. Runs early so we don't need any of the install-
# side machinery (downloader, tar, etc.) when we're just removing
# files.
# -----------------------------------------------------------------
if [ -n "$UNINSTALL" ]; then
    say "atari-hd uninstaller"
    say "  prefix : $PREFIX"
    say "  package: $INSTALL_DIR"
    say "  shim   : $SHIM_PATH"
    say ""

    if [ ! -f "$INSTALL_DIR/version.txt" ] && \
       [ ! -e "$SHIM_PATH" ]; then
        say "atari-hd doesn't appear to be installed at $PREFIX."
        say "  Nothing to remove. (If you used --prefix at install"
        say "  time, pass the same value here.)"
        exit 0
    fi

    if [ -f "$INSTALL_DIR/version.txt" ]; then
        installed_version=$(cat "$INSTALL_DIR/version.txt")
        say "Found atari-hd v$installed_version at $INSTALL_DIR."
    fi

    # Confirm. In TTY mode, prompt unless --yes. In pipe mode, the
    # user must pass --yes / ATARI_HD_YES=1 explicitly so a typo
    # in a one-liner can't silently delete the install.
    if [ -z "$ASSUME_YES" ]; then
        if [ -t 0 ]; then
            printf "Remove? [y/N]: "
            read -r answer
            case "$answer" in
                [Yy]*) ;;
                *)
                    say "Cancelled. Nothing was removed."
                    exit 0
                    ;;
            esac
        else
            warn "atari-hd uninstaller: refusing to remove without"
            warn "  confirmation. Pipe mode can't read a TTY prompt;"
            warn "  pass --yes (or ATARI_HD_YES=1) to acknowledge."
            warn ""
            warn "  curl -fsSL <install.sh> | ATARI_HD_UNINSTALL=1 ATARI_HD_YES=1 sh"
            exit 1
        fi
    fi

    # Remove only what we installed. Never touch $PREFIX, $BIN_DIR,
    # or any other parent -- those may belong to the user / OS.
    if [ -d "$INSTALL_DIR" ]; then
        rm -rf "$INSTALL_DIR"
        say "  removed $INSTALL_DIR"
    fi
    if [ -e "$SHIM_PATH" ] || [ -L "$SHIM_PATH" ]; then
        rm -f "$SHIM_PATH"
        say "  removed $SHIM_PATH"
    fi

    say ""
    say "atari-hd uninstalled."
    exit 0
fi

require() {
    if ! command -v "$1" >/dev/null 2>&1; then
        warn "atari-hd installer: required command '$1' not found on PATH."
        warn "  Install it via your package manager and re-run."
        exit 127
    fi
}

# Pick a downloader (curl preferred; wget as fallback).
if command -v curl >/dev/null 2>&1; then
    DL_CMD="curl -fsSL --retry 3 -o"
elif command -v wget >/dev/null 2>&1; then
    DL_CMD="wget -q -O"
else
    warn "atari-hd installer: need curl or wget on PATH; neither found."
    exit 127
fi
require tar

# Workspace.
TMPDIR=$(mktemp -d "${TMPDIR:-/tmp}/atari-hd-install.XXXXXX")
trap 'rm -rf "$TMPDIR"' EXIT INT TERM

say "atari-hd installer"
say "  source : github.com/$REPO release $REF_LABEL"
say "  prefix : $PREFIX"

say "Downloading release tarball ..."
if ! $DL_CMD "$TMPDIR/repo.tar.gz" "$TARBALL_URL"; then
    warn "atari-hd installer: download failed."
    warn "  URL: $TARBALL_URL"
    warn "  Check that the release exists at"
    warn "  https://github.com/$REPO/releases."
    exit 1
fi

say "Extracting tarball ..."
tar -xzf "$TMPDIR/repo.tar.gz" -C "$TMPDIR"
# CI packages the tarball with a known wrapper directory.
SRC="$TMPDIR/atari-hd"
if [ ! -f "$SRC/atari_hd.py" ] || [ ! -f "$SRC/version.txt" ]; then
    warn "atari-hd installer: tarball doesn't contain the expected files."
    warn "  This usually means the release is corrupt -- file an issue at"
    warn "  https://github.com/$REPO/issues."
    exit 1
fi

NEW_VERSION=$(cat "$SRC/version.txt")
if [ -f "$INSTALL_DIR/version.txt" ]; then
    OLD_VERSION=$(cat "$INSTALL_DIR/version.txt")
    if [ "$OLD_VERSION" = "$NEW_VERSION" ]; then
        say "  installed v$OLD_VERSION; refreshing files."
    else
        say "  installed v$OLD_VERSION -> v$NEW_VERSION"
    fi
else
    say "  fresh install: v$NEW_VERSION"
fi

# Stage a clean tree (skip drivers/ epics/ tests/ __pycache__/).
mkdir -p "$INSTALL_DIR" "$BIN_DIR"
rm -rf "$INSTALL_DIR"
mkdir -p "$INSTALL_DIR"
# Copy the runtime files only. drivers/ epics/ tests/ are deliberately
# excluded -- they're contributor / user-supplied territory. install.sh
# and install.ps1 are kept so the offline uninstall path works.
for item in atari_hd.py tui assets tools \
            atari-hd atari-hd.cmd version.txt \
            README.md BOOTABLE.md LICENSE \
            install.sh install.ps1; do
    if [ -e "$SRC/$item" ]; then
        cp -R "$SRC/$item" "$INSTALL_DIR/"
    fi
done
find "$INSTALL_DIR" -type d -name __pycache__ -prune -exec rm -rf {} +
chmod 755 "$INSTALL_DIR/atari-hd" 2>/dev/null || :

# Shim. Prefer symlink; fall back to a wrapper when the fs doesn't
# support links.
if ln -sfn "$INSTALL_DIR/atari-hd" "$SHIM_PATH" 2>/dev/null; then
    :
else
    cat > "$SHIM_PATH" <<EOF
#!/usr/bin/env sh
exec "$INSTALL_DIR/atari-hd" "\$@"
EOF
    chmod 755 "$SHIM_PATH"
fi

say ""
say "Installed atari-hd v$NEW_VERSION"
say "  package  : $INSTALL_DIR"
say "  shim     : $SHIM_PATH"

# PATH hint.
case ":$PATH:" in
    *":$BIN_DIR:"*)
        say "  $BIN_DIR is already on your PATH; run 'atari-hd' to start."
        ;;
    *)
        say ""
        say "$BIN_DIR is not on your PATH yet. Add it for your shell:"
        case "${SHELL:-}" in
            */zsh)  rcfile="\$HOME/.zshrc" ;;
            */bash) rcfile="\$HOME/.bashrc (Linux) / \$HOME/.bash_profile (macOS)" ;;
            */fish) rcfile="\$HOME/.config/fish/config.fish" ;;
            *)      rcfile="your shell's rc file" ;;
        esac
        case "${SHELL:-}" in
            */fish)
                say "  echo 'set -gx PATH $BIN_DIR \$PATH' >> $rcfile"
                ;;
            *)
                say "  echo 'export PATH=\"$BIN_DIR:\$PATH\"' >> $rcfile"
                ;;
        esac
        say "  Then open a new shell, or 'source' the file."
        ;;
esac

# Python sanity.
if ! command -v python3 >/dev/null 2>&1; then
    say ""
    warn "Note: python3 isn't on your PATH. Install Python 3.10+ before running atari-hd."
    warn "  https://www.python.org/downloads/"
fi
