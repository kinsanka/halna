#!/usr/bin/env bash
# Idempotent one-command installer for the Halna monorepo.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_HOME="${HALNA_HOME:-$HOME}"
HERMES_HOME="${HERMES_HOME:-$TARGET_HOME/.hermes}"
DRY_RUN=0
WITH_PERSONAS=0
FORCE_PERSONAS=0
WITH_RUST=0
WITH_OBSIDIAN=0
WITH_TESTS=0
SYSTEM_ONLY=0
ONLY=""
HERMES_PYTHON=""

VALID_MODULES="phone proactive sleep life plugins skills personas systemd"

usage() {
  cat <<'EOF'
Usage: ./deploy.sh [options]

User-space deployment (run as your normal user, NOT root):
  --dry-run            Preview all file operations without modifying the system
  --only <module>      Deploy one module:
                       phone | proactive | sleep | life | plugins | skills | personas | systemd
  --with-personas      Install SOUL.md / PHONE_SOUL.md if missing (never overwrites existing)
  --force-personas     Overwrite existing SOUL.md / PHONE_SOUL.md (backs up existing files first)
  --with-rust          Install optional Rust systemd drop-in for halna-life (~/.local/bin/halna-life)
  --with-obsidian      Install optional Obsidian rclone bisync systemd units
  --with-tests         Also copy module unit tests to local runtime directories
  --python <path>      Explicit Python interpreter path for a7670-voice-agent.py shebang

System-level unit installation (run with sudo):
  sudo ./deploy.sh --system-only [--with-rust] [--dry-run]
                       ONLY installs /etc/systemd/system/a7670-sms-forwarder.service
                       rendered for $SUDO_USER (never touches /root or user-space files)

  -h, --help           Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --with-personas) WITH_PERSONAS=1; shift ;;
    --force-personas) WITH_PERSONAS=1; FORCE_PERSONAS=1; shift ;;
    --with-rust) WITH_RUST=1; shift ;;
    --with-obsidian) WITH_OBSIDIAN=1; shift ;;
    --with-tests) WITH_TESTS=1; shift ;;
    --system-only) SYSTEM_ONLY=1; shift ;;
    --only) ONLY="${2:?missing value for --only}"; shift 2 ;;
    --python) HERMES_PYTHON="${2:?missing value for --python}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

if [[ -n "$ONLY" ]]; then
  valid=0
  for m in $VALID_MODULES; do
    if [[ "$ONLY" == "$m" ]]; then
      valid=1
      break
    fi
  done
  if [[ "$valid" != "1" ]]; then
    echo "Invalid --only module: '$ONLY'. Valid choices: $VALID_MODULES" >&2
    exit 2
  fi
fi

run_cmd() {
  if [[ "$DRY_RUN" == "1" ]]; then
    printf '[dry-run]'
    printf ' %q' "$@"
    printf '\n'
  else
    "$@"
  fi
}

# Handle system-only installation separately so sudo NEVER writes user files into /root.
if [[ "$SYSTEM_ONLY" == "1" ]]; then
  if [[ "$DRY_RUN" != "1" && "$(id -u)" != "0" ]]; then
    echo "Error: --system-only requires root privileges (run with sudo)." >&2
    exit 1
  fi
  SYS_USER="${SUDO_USER:-$USER}"
  if [[ "$SYS_USER" == "root" ]]; then
    echo "Error: run via 'sudo ./deploy.sh --system-only' from your non-root account (or set SUDO_USER)." >&2
    exit 1
  fi
  SYS_HOME="$(getent passwd "$SYS_USER" | cut -d: -f6 || eval echo "~$SYS_USER")"
  echo "==> Installing system systemd unit for user=$SYS_USER home=$SYS_HOME (dry_run=$DRY_RUN)"
  if [[ "$DRY_RUN" == "1" ]]; then
    echo "[dry-run] render deploy/systemd/system/a7670-sms-forwarder.service -> /etc/systemd/system/a7670-sms-forwarder.service"
    if [[ "$WITH_RUST" == "1" ]]; then
      echo "[dry-run] install deploy/systemd/optional-rust/system/a7670-sms-forwarder.service.d/50-halna-rust.conf"
    fi
    echo "[dry-run] systemctl daemon-reload"
  else
    install -d -m 0755 /etc/systemd/system
    sed -e "s|__HALNA_USER__|$SYS_USER|g" -e "s|__HALNA_HOME__|$SYS_HOME|g" \
      "$REPO_DIR/deploy/systemd/system/a7670-sms-forwarder.service" \
      > /etc/systemd/system/a7670-sms-forwarder.service
    chmod 0644 /etc/systemd/system/a7670-sms-forwarder.service
    if [[ "$WITH_RUST" == "1" ]]; then
      if [[ ! -x /usr/local/bin/halna-phone-listener ]]; then
        echo "Warning: /usr/local/bin/halna-phone-listener not found; install Rust binary before starting service." >&2
      fi
      install -d -m 0755 /etc/systemd/system/a7670-sms-forwarder.service.d
      install -m 0644 "$REPO_DIR/deploy/systemd/optional-rust/system/a7670-sms-forwarder.service.d/50-halna-rust.conf" \
        /etc/systemd/system/a7670-sms-forwarder.service.d/50-halna-rust.conf
    fi
    systemctl daemon-reload
  fi
  echo "==> System unit install complete. Next: sudo systemctl enable --now a7670-sms-forwarder.service"
  exit 0
fi

# Prevent accidentally installing user-space files as root into /root
if [[ "$DRY_RUN" != "1" && "$(id -u)" == "0" ]]; then
  echo "Error: do not run user-space deploy as root. Use normal user for user-space, or 'sudo ./deploy.sh --system-only' for system units." >&2
  exit 1
fi

want() {
  [[ -z "$ONLY" || "$ONLY" == "$1" ]]
}

install_file() {
  local mode="$1" src="$2" dst="$3"
  run_cmd mkdir -p "$(dirname "$dst")"
  run_cmd install -m "$mode" "$src" "$dst"
}

sync_dir() {
  local src="$1" dst="$2"
  run_cmd mkdir -p "$dst"
  if command -v rsync >/dev/null 2>&1; then
    run_cmd rsync -a \
      --exclude='__pycache__' --exclude='*.pyc' --exclude='*.pyo' \
      --exclude='runtime' --exclude='state' --exclude='target' --exclude='.git' \
      "$src/" "$dst/"
  else
    if [[ "$DRY_RUN" == "1" ]]; then
      echo "[dry-run] python-copy $src/ -> $dst/ (excluding caches/state/runtime/target)"
    else
      PYTHONDONTWRITEBYTECODE=1 python3 - "$src" "$dst" <<'PY'
import shutil, sys
from pathlib import Path
src, dst = Path(sys.argv[1]), Path(sys.argv[2])
skip = {"__pycache__", "runtime", "state", "target", ".git"}
for p in src.rglob("*"):
    if not p.is_file():
        continue
    rel = p.relative_to(src)
    if any(part in skip for part in rel.parts) or p.suffix in {".pyc", ".pyo"}:
        continue
    out = dst / rel
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(p, out)
PY
    fi
  fi
}

detect_hermes_python() {
  if [[ -n "$HERMES_PYTHON" ]]; then
    echo "$HERMES_PYTHON"
    return
  fi
  local found
  found="$(ls -1d "$HERMES_HOME"/tools/python-*/bin/python3 2>/dev/null | sort -V | tail -n 1 || true)"
  if [[ -n "$found" && -x "$found" ]]; then
    echo "$found"
  else
    echo "/usr/bin/env python3"
  fi
}

echo "==> Halna user-space deploy (repo=$REPO_DIR, home=$TARGET_HOME, dry_run=$DRY_RUN)"

# 1. Phone agent
if want phone; then
  echo "--> Installing phone-agent"
  run_cmd mkdir -p "$TARGET_HOME/.local/state/a7670-call-mode"
  install_file 0755 "$REPO_DIR/apps/phone-agent/bin/a7670-voice-agent.py" "$TARGET_HOME/.local/bin/a7670-voice-agent.py"
  install_file 0755 "$REPO_DIR/apps/phone-agent/bin/a7670-sms-forwarder.py" "$TARGET_HOME/.local/bin/a7670-sms-forwarder.py"
  sync_dir "$REPO_DIR/apps/phone-agent/lib" "$TARGET_HOME/.local/lib/a7670-phone"
  if [[ "$WITH_TESTS" == "1" ]]; then
    sync_dir "$REPO_DIR/apps/phone-agent/tests" "$TARGET_HOME/.local/lib/a7670-phone"
  fi

  PY_BIN="$(detect_hermes_python)"
  if [[ "$PY_BIN" != "/usr/bin/env python3" ]]; then
    if [[ "$DRY_RUN" == "1" ]]; then
      echo "[dry-run] update shebang of $TARGET_HOME/.local/bin/a7670-voice-agent.py -> #!$PY_BIN"
    else
      sed -i "1s|^#!.*$|#!$PY_BIN|" "$TARGET_HOME/.local/bin/a7670-voice-agent.py"
    fi
  fi
fi

# 2. Proactive call CLI + default config template
if want proactive; then
  echo "--> Installing proactive-call"
  install_file 0755 "$REPO_DIR/apps/proactive-call/bin/halna-proactive-call" "$TARGET_HOME/.local/bin/halna-proactive-call"
  if [[ "$WITH_TESTS" == "1" ]]; then
    sync_dir "$REPO_DIR/apps/proactive-call/tests" "$TARGET_HOME/.local/state/halna-proactive-call/tests"
  fi
  if [[ ! -f "$TARGET_HOME/.local/state/halna-proactive-call/config.json" ]]; then
    install_file 0600 "$REPO_DIR/config.examples/proactive-call.config.json" "$TARGET_HOME/.local/state/halna-proactive-call/config.json"
  else
    echo "    keeping existing $TARGET_HOME/.local/state/halna-proactive-call/config.json"
  fi
fi

# 3. Nightly sleep consolidation
if want sleep; then
  echo "--> Installing sleep-consolidation"
  install_file 0755 "$REPO_DIR/apps/sleep-consolidation/bin/halna-sleep-consolidate" "$TARGET_HOME/.local/bin/halna-sleep-consolidate"
  sync_dir "$REPO_DIR/apps/sleep-consolidation/lib" "$TARGET_HOME/.local/lib/halna-sleep-consolidation"
  if [[ "$WITH_TESTS" == "1" ]]; then
    sync_dir "$REPO_DIR/apps/sleep-consolidation/tests" "$TARGET_HOME/.local/state/halna-sleep-consolidation/tests"
  fi
  if [[ "$ONLY" == "sleep" && ! -d "$HERMES_HOME/plugins/halna_proactive" ]]; then
    echo "    note: sleep-consolidation imports halna_proactive; installing halna_proactive plugin too"
    sync_dir "$REPO_DIR/hermes/plugins/halna_proactive" "$HERMES_HOME/plugins/halna_proactive"
  fi
fi

# 4. Standalone Halna Life engine
if want life; then
  echo "--> Installing halna-life"
  sync_dir "$REPO_DIR/apps/halna-life" "$TARGET_HOME/.local/share/halna-life"
fi

# 5. All Hermes plugins (~/.hermes/plugins/)
if want plugins; then
  echo "--> Installing Hermes plugins"
  sync_dir "$REPO_DIR/hermes/plugins" "$HERMES_HOME/plugins"
fi

# 6. Hermes skills & scripts (~/.hermes/skills/, ~/.hermes/scripts/)
if want skills; then
  echo "--> Installing Hermes skills & scripts"
  sync_dir "$REPO_DIR/hermes/skills" "$HERMES_HOME/skills"
  sync_dir "$REPO_DIR/hermes/scripts" "$HERMES_HOME/scripts"
fi

# 7. Optional personas (never clobber existing unless --force-personas, with backup)
if [[ "$WITH_PERSONAS" == "1" || "$ONLY" == "personas" ]]; then
  echo "--> Installing personas (SOUL.md / PHONE_SOUL.md)"
  for fname in SOUL.md PHONE_SOUL.md; do
    dst="$HERMES_HOME/$fname"
    if [[ -f "$dst" && "$FORCE_PERSONAS" != "1" ]]; then
      echo "    keeping existing $dst (use --force-personas to overwrite with backup)"
    else
      if [[ -f "$dst" && "$FORCE_PERSONAS" == "1" ]]; then
        run_cmd cp -a "$dst" "$dst.bak-$(date -u +%Y%m%dT%H%M%SZ)"
      fi
      install_file 0644 "$REPO_DIR/hermes/personas/$fname" "$dst"
    fi
  done
fi

# 8. User systemd units (~/.config/systemd/user/)
if want systemd; then
  echo "--> Installing user systemd units"
  sync_dir "$REPO_DIR/deploy/systemd/user" "$TARGET_HOME/.config/systemd/user"
  if [[ "$WITH_RUST" == "1" ]]; then
    echo "--> Installing optional Rust drop-in for halna-life.service"
    sync_dir "$REPO_DIR/deploy/systemd/optional-rust/user" "$TARGET_HOME/.config/systemd/user"
  fi
  if [[ "$WITH_OBSIDIAN" == "1" ]]; then
    echo "--> Installing optional Obsidian bisync systemd units"
    sync_dir "$REPO_DIR/deploy/systemd/optional-obsidian" "$TARGET_HOME/.config/systemd/user"
  fi
  if command -v systemctl >/dev/null 2>&1; then
    run_cmd systemctl --user daemon-reload || true
  fi
fi

echo "==> Done."
