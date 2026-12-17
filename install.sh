#!/usr/bin/env bash
# Basejump installer / checker.
# Usage:
#   ./install.sh              set up .venv, requirements, .env checks, app-menu launcher
#   ./install.sh --with-system  also install missing Ubuntu/Debian system packages with apt-get
#   ./install.sh --check      only verify prerequisites (no changes)
#   ./install.sh --no-desktop skip creating the application-menu shortcut
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

CHECK=0
WITH_SYSTEM=0
DESKTOP_ENTRY=1
for arg in "$@"; do
  case "$arg" in
    --check) CHECK=1 ;;
    --with-system) WITH_SYSTEM=1 ;;
    --no-desktop) DESKTOP_ENTRY=0 ;;
    -h|--help)
      sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *) echo "Unknown option: $arg (try --help)" >&2; exit 2 ;;
  esac
done

MISSING_SYSTEM=()
WARNINGS=()

ok() { printf '  [ok]      %s\n' "$*"; }
info() { printf '  [info]    %s\n' "$*"; }
warn() { printf '  [warn]    %s\n' "$*"; WARNINGS+=("$*"); }
missing() { printf '  [missing] %s\n' "$*"; MISSING_SYSTEM+=("$*"); }

echo "Basejump setup ($ROOT)"
if [ "$CHECK" = 1 ]; then echo "Mode: check only (no changes will be made)"; fi

# ---------- Python + base tools ----------
PYTHON_BIN="${PYTHON:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "ERROR: python3 is required." >&2
  exit 1
fi
ok "Python: $($PYTHON_BIN --version 2>&1)"

APT_PKGS=()
need_apt_tool() {
  local tool="$1" pkg="$2"
  if command -v "$tool" >/dev/null 2>&1; then
    ok "Tool: $tool ($(command -v "$tool"))"
  else
    missing "$tool (package: $pkg)"
    APT_PKGS+=("$pkg")
  fi
}
need_apt_tool curl curl
need_apt_tool xwininfo x11-utils
need_apt_tool xprop x11-utils
need_apt_tool fuser psmisc
need_apt_tool pkill procps
if command -v ffmpeg >/dev/null 2>&1 || [ -x "$HOME/.local/bin/ffmpeg" ]; then
  ok "ffmpeg available (optional legacy audio converter)"
else
  warn "ffmpeg not found (only needed for non-16k audio uploads/legacy formats)"
fi

# python3-venv availability
if "$PYTHON_BIN" -m venv --help >/dev/null 2>&1; then
  ok "python3 venv module available"
else
  missing "python3 venv module (package: python3-venv)"
  APT_PKGS+=("python3-venv")
fi

# Optional overlay dependencies
OVERLAY_OK=1
if "$PYTHON_BIN" -c 'import gi; gi.require_version("Gtk","3.0"); from gi.repository import Gtk' >/dev/null 2>&1; then
  ok "GTK3 PyGObject available (screen overlay)"
else
  OVERLAY_OK=0
  warn "GTK3 PyGObject missing — screen annotations will fall back to the console mirror"
  MISSING_SYSTEM+=("python3-gi / gir1.2-gtk-3.0")
  APT_PKGS+=("python3-gi" "gir1.2-gtk-3.0")
fi
if "$PYTHON_BIN" -c 'import cairo' >/dev/null 2>&1; then
  ok "pycairo available (screen overlay)"
else
  OVERLAY_OK=0
  MISSING_SYSTEM+=("python3-cairo")
  APT_PKGS+=("python3-cairo")
fi
if ldconfig -p 2>/dev/null | grep -q 'libXfixes\.so'; then
  ok "libXfixes available (click-through overlay)"
else
  OVERLAY_OK=0
  MISSING_SYSTEM+=("libXfixes")
  APT_PKGS+=("libxfixes3")
fi

# ---------- Install apt packages (opt-in) ----------
if [ "${#APT_PKGS[@]}" -gt 0 ] && [ "$CHECK" = 0 ] && [ "$WITH_SYSTEM" = 1 ]; then
  if command -v apt-get >/dev/null 2>&1; then
    SUDO=""
    if [ "$(id -u)" != "0" ]; then SUDO="sudo"; fi
    info "Installing system packages: ${APT_PKGS[*]}"
    $SUDO apt-get update -y
    $SUDO apt-get install -y "${APT_PKGS[@]}"
    if [ "$OVERLAY_OK" = 0 ]; then
      # re-check overlay after apt install
      if "$PYTHON_BIN" -c 'import gi; gi.require_version("Gtk","3.0"); from gi.repository import Gtk; import cairo' >/dev/null 2>&1; then
        OVERLAY_OK=1
      fi
    fi
  else
    warn "apt-get not found; install the missing system packages with your distro package manager"
  fi
elif [ "${#APT_PKGS[@]}" -gt 0 ] && [ "$CHECK" = 1 ]; then
  :
elif [ "${#APT_PKGS[@]}" -gt 0 ]; then
  info "To install missing system packages on Ubuntu/Debian run: ./install.sh --with-system"
  info "(or: sudo apt-get install -y ${APT_PKGS[*]})"
fi

# ---------- Python virtualenv + requirements ----------
PY_RUN=""
if [ "$CHECK" = 1 ]; then
  if [ -x "$ROOT/.venv/bin/python" ]; then
    PY_RUN="$ROOT/.venv/bin/python"
    ok "Using existing virtualenv: .venv"
  else
    PY_RUN="$(command -v "$PYTHON_BIN")"
    info "No .venv yet (install.sh will create it)"
  fi
  if "$PY_RUN" -c 'import fastapi, uvicorn, multipart, playwright, PIL, httpx' >/dev/null 2>&1; then
    ok "Python runtime dependencies available"
  else
    warn "Python runtime dependencies missing — run ./install.sh (creates .venv from requirements.txt)"
  fi
else
  if [ ! -x "$ROOT/.venv/bin/python" ]; then
    info "Creating virtualenv .venv (with system site-packages for GTK/Cairo)"
    "$PYTHON_BIN" -m venv --system-site-packages "$ROOT/.venv"
  fi
  PY_RUN="$ROOT/.venv/bin/python"
  info "Installing Python requirements from requirements.txt"
  "$ROOT/.venv/bin/python" -m pip install --disable-pip-version-check -q -r "$ROOT/requirements.txt"
  if "$PY_RUN" -c 'import fastapi, uvicorn, multipart, playwright, PIL, httpx' >/dev/null 2>&1; then
    ok "Python requirements installed in .venv"
  else
    echo "ERROR: Python requirements failed to import after install." >&2
    exit 1
  fi
fi

# ---------- Browser (Brave / Chromium via CDP) ----------
detect_browser() {
  local cands=()
  [ -n "${BRAVE_BIN:-}" ] && cands+=("$BRAVE_BIN")
  cands+=(
    /snap/bin/brave
    /snap/brave/current/opt/brave.com/brave/brave
    /usr/bin/brave-browser
    /usr/bin/brave
    /opt/brave.com/brave/brave-browser
    /usr/bin/chromium
    /usr/bin/chromium-browser
    /usr/bin/google-chrome
  )
  local c
  for c in "${cands[@]}"; do
    if [ -n "$c" ] && [ -x "$c" ]; then echo "$c"; return 0; fi
  done
  return 1
}
BROWSER_PATH="$(detect_browser || true)"
if [ -n "$BROWSER_PATH" ]; then
  ok "Browser binary: $BROWSER_PATH"
  if [ "$BROWSER_PATH" != "/snap/bin/brave" ] && [ "$BROWSER_PATH" != "/snap/brave/current/opt/brave.com/brave/brave" ] && [ "$CHECK" = 0 ]; then
    if [ -f .env ] && grep -q '^BRAVE_BIN=' .env; then
      :
    else
      echo "BRAVE_BIN=$BROWSER_PATH" >> .env
      info "Wrote BRAVE_BIN=$BROWSER_PATH to .env"
    fi
  fi
else
  if [ "$BROWSER_PATH" = "" ]; then
    warn "No Brave/Chromium binary found — install Brave or set BRAVE_BIN=/path/to/brave in .env"
    if [ "$CHECK" = 0 ] && [ "$WITH_SYSTEM" = 1 ] && command -v snap >/dev/null 2>&1; then
      SUDO=""; [ "$(id -u)" != "0" ] && SUDO="sudo"
      $SUDO snap install brave || true
    fi
  fi
fi

# ---------- OpenCode planner access ----------
if [ -n "${OPENCODE_API_KEY:-}" ]; then
  ok "OpenCode planner key set via OPENCODE_API_KEY"
elif [ -f "$HOME/.local/share/opencode/auth.json" ]; then
  ok "OpenCode login found: ~/.local/share/opencode/auth.json"
else
  warn "OpenCode login not found — install OpenCode and log in (creates ~/.local/share/opencode/auth.json) or set OPENCODE_API_KEY"
fi

# ---------- Optional local voice ----------
STT_BIN="${CRISPASR_BIN:-$HOME/.kimaki/bin/crispasr/crispasr}"
STT_MODEL="${COHERE_MODEL:-$HOME/.kimaki/models/cohere-transcribe-2-nano-q8_0.gguf}"
TTS_PY="${PIPER_PY:-$HOME/.kimaki/projects/kimaki/voice-agent/local/.venv/bin/python}"
TTS_MODEL="${PIPER_MODEL:-$HOME/.kimaki/models/piper/en_US-lessac-medium.onnx}"
if [ -x "$STT_BIN" ] && [ -f "$STT_MODEL" ]; then
  ok "Local STT available (CrispASR + Cohere model)"
else
  warn "Local STT not configured — voice input disabled; set CRISPASR_BIN and COHERE_MODEL (text/vision still work)"
fi
if [ -x "$TTS_PY" ] && [ -f "$TTS_MODEL" ]; then
  ok "Local TTS available (Piper)"
else
  warn "Local TTS not configured — spoken replies disabled; set PIPER_PY and PIPER_MODEL"
fi

# ---------- Desktop/app-menu launcher ----------
if [ "$CHECK" = 0 ] && [ "$DESKTOP_ENTRY" = 1 ]; then
  mkdir -p "$HOME/.local/share/applications"
  cat > "$HOME/.local/share/applications/basejump.desktop" <<EOF
[Desktop Entry]
Version=1.0
Type=Application
Name=Basejump
Comment=Realtime Linux computer-use agent
Exec="$ROOT/start.sh"
Path=$ROOT
Icon=$ROOT/public/static/icon.svg
Terminal=false
Categories=Utility;
StartupNotify=false
EOF
  chmod +x "$ROOT/start.sh" "$ROOT/stop.sh" "$ROOT/scripts/ensure_brave.sh" "$ROOT/install.sh" 2>/dev/null || true
  if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$HOME/.local/share/applications" >/dev/null 2>&1 || true
  fi
  ok "Application-menu shortcut installed: ~/.local/share/applications/basejump.desktop"
fi

echo
if [ "${#MISSING_SYSTEM[@]}" -gt 0 ]; then
  echo "Optional/system items still missing:"
  for m in "${MISSING_SYSTEM[@]}"; do echo "  - $m"; done
fi
if [ "${#WARNINGS[@]}" -gt 0 ]; then
  echo "Notes:"
  for w in "${WARNINGS[@]}"; do echo "  - $w"; done
fi
if [ "$CHECK" = 1 ]; then
  echo "Check complete."
else
  echo "Setup complete. Start Basejump with:  ./start.sh"
  echo "Stop with: ./stop.sh    Console: http://127.0.0.1:4180"
fi
