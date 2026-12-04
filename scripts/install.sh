#!/usr/bin/env bash
# Probe-first one-command installer & updater for NetX + EDA toolchain
# (Yosys / ABC / Bitwuzla / Arisca), global CLI wrappers (`netx`, `netx-mcp`),
# and cross-agent MCP + Skill registration (Claude Code, Codex CLI, DeepSeek DSH).
#
# Standalone one-line install (no manual git clone required):
#   curl -fsSL https://raw.githubusercontent.com/FORMiND-Lab/NetX/main/scripts/install.sh | bash
#   curl -fsSL https://raw.githubusercontent.com/FORMiND-Lab/NetX/main/scripts/install.sh | bash -s -- --agents claude,codex,dsh
#
# Local checkout usage:
#   bash scripts/install.sh
#   bash scripts/install.sh --agents claude,codex,dsh
#   bash scripts/install.sh --update
#   bash scripts/install.sh --check-only
set -euo pipefail

NETX_REPO="${NETX_REPO:-https://github.com/FORMiND-Lab/NetX.git}"
NETX_VERSION="${NETX_VERSION:-}"
NETX_HOME="${NETX_HOME:-$HOME/.local/share/netx}"
PREFIX="${NETX_INSTALL_PREFIX:-$HOME/.local}"
BIN_DIR="$PREFIX/bin"
OPT_DIR="$PREFIX/opt"
ARISCA_REPO="https://github.com/LittleBlackCQ/arisca.git"
ARISCA_REV="ba259cd574a38e1770acd5edca18f4658183bb03"

INSTALL_DIR=""
AGENTS=""
AGENT_SCOPE="user"
DSH_DIR=""
DSH_PROFILE=""
PYTHON_BIN=""
CHECK_ONLY=0
DO_UPDATE=0
SKIP_PYTHON=0
SKIP_EDA=0
SKIP_ARISCA=0
SKIP_WRAPPERS=0
USE_UV=1

usage() {
  cat <<'EOF'
NetX one-command installer & updater (reuses existing local EDA tools; installs only what is missing)

Quick install:
  curl -fsSL https://raw.githubusercontent.com/FORMiND-Lab/NetX/main/scripts/install.sh | bash
  curl -fsSL https://raw.githubusercontent.com/FORMiND-Lab/NetX/main/scripts/install.sh | bash -s -- --agents claude,codex,dsh

Options:
  --dir DIR            NetX checkout directory for remote installs (default: ~/.local/share/netx)
  --version REF        Pin to a git tag, branch, or commit (e.g. v1.0.0; default: main)
  --update             Fetch and fast-forward/checkout latest NetX before syncing
  --prefix DIR         Install prefix for CLI wrappers & EDA binaries (default: ~/.local)
  --python PATH        Use an explicit Python interpreter (e.g. conda env python) instead of uv
  --agents LIST        Register MCP + Skill after install: comma-separated claude,codex,dsh,all
  --scope user|project Agent registration scope (default: user)
  --dsh-dir DIR        DeepSeek Harness (DSH) home (~/.dsh) or profile directory
  --dsh-profile NAME   DeepSeek Harness (DSH) profile name (default: auto-detect desktop/web)
  --check-only         Only probe local tools and print status (make no changes)
  --skip-python        Skip Python/NetX package installation
  --skip-eda           Skip OSS CAD Suite (yosys, yosys-abc, bitwuzla) installation
  --skip-arisca        Skip Arisca arithmetic verifier installation
  --skip-wrappers      Do not install netx/netx-mcp wrappers into <prefix>/bin
  -h, --help           Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir) INSTALL_DIR="$2"; shift 2 ;;
    --version) NETX_VERSION="$2"; shift 2 ;;
    --update) DO_UPDATE=1; shift ;;
    --prefix) PREFIX="$2"; BIN_DIR="$PREFIX/bin"; OPT_DIR="$PREFIX/opt"; shift 2 ;;
    --python) PYTHON_BIN="$2"; USE_UV=0; shift 2 ;;
    --agents) AGENTS="$2"; shift 2 ;;
    --scope) AGENT_SCOPE="$2"; shift 2 ;;
    --dsh-dir) DSH_DIR="$2"; shift 2 ;;
    --dsh-profile) DSH_PROFILE="$2"; shift 2 ;;
    --check-only) CHECK_ONLY=1; shift ;;
    --skip-python) SKIP_PYTHON=1; shift ;;
    --skip-eda) SKIP_EDA=1; shift ;;
    --skip-arisca) SKIP_ARISCA=1; shift ;;
    --skip-wrappers) SKIP_WRAPPERS=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

export PATH="$BIN_DIR:$OPT_DIR/oss-cad-suite/bin:/opt/oss-cad-suite/bin:/usr/local/bin:/opt/homebrew/bin:$HOME/.cargo/bin:$PATH"

log()  { printf '[netx-install] %s\n' "$*"; }
warn() { printf '[netx-install] WARN: %s\n' "$*" >&2; }

# Determine whether running from a local git checkout or standalone via `curl | bash`
SCRIPT_SRC="${BASH_SOURCE[0]:-}"
REMOTE_MODE=0
REPO_ROOT=""
if [[ -n "$INSTALL_DIR" ]]; then
  REPO_ROOT="$INSTALL_DIR"
  REMOTE_MODE=1
elif [[ -n "$SCRIPT_SRC" && -f "$SCRIPT_SRC" ]]; then
  CAND_ROOT="$(cd "$(dirname "$SCRIPT_SRC")/.." && pwd)"
  if [[ -f "$CAND_ROOT/pyproject.toml" && -f "$CAND_ROOT/netx/__init__.py" ]]; then
    REPO_ROOT="$CAND_ROOT"
  fi
fi
if [[ -z "$REPO_ROOT" ]]; then
  REPO_ROOT="$NETX_HOME"
  REMOTE_MODE=1
fi

resolve_latest_release_tag() {
  if ! command -v curl >/dev/null 2>&1 || ! command -v python3 >/dev/null 2>&1; then
    return 1
  fi
  local auth_hdr=()
  local tok="${GITHUB_TOKEN:-${GH_TOKEN:-}}"
  if [[ -n "$tok" ]]; then
    auth_hdr=(-H "Authorization: Bearer $tok")
  fi
  curl -fsSL -H "User-Agent: netx-install" "${auth_hdr[@]}" "https://api.github.com/repos/FORMiND-Lab/NetX/releases/latest" 2>/dev/null \
    | python3 -c "import json, sys; d = json.load(sys.stdin); print(d.get('tag_name') or '')" 2>/dev/null || true
}

ensure_repo_checkout() {
  if ! command -v git >/dev/null 2>&1; then
    echo "[netx-install] ERROR: git is required to install or update NetX." >&2
    exit 1
  fi
  local desired_ref="$NETX_VERSION"
  if [[ -z "$desired_ref" && "$REMOTE_MODE" -eq 1 ]]; then
    desired_ref="$(resolve_latest_release_tag || true)"
  fi
  if [[ ! -d "$REPO_ROOT/.git" ]]; then
    mkdir -p "$(dirname "$REPO_ROOT")"
    log "Cloning NetX ($NETX_REPO) into $REPO_ROOT ..."
    git clone "$NETX_REPO" "$REPO_ROOT"
    if [[ -n "$desired_ref" ]]; then
      log "Checking out release $desired_ref ..."
      git -C "$REPO_ROOT" checkout "$desired_ref"
    fi
    return 0
  fi
  if [[ "$REMOTE_MODE" -eq 1 || "$DO_UPDATE" -eq 1 || -n "$desired_ref" ]]; then
    if [[ -n "$(git -C "$REPO_ROOT" status --porcelain)" ]]; then
      warn "Working tree at $REPO_ROOT has local modifications; skipping git update."
      return 0
    fi
    log "Fetching latest NetX revisions in $REPO_ROOT ..."
    git -C "$REPO_ROOT" fetch --tags --prune origin
    if [[ -n "$desired_ref" ]]; then
      log "Checking out $desired_ref ..."
      git -C "$REPO_ROOT" checkout "$desired_ref"
    else
      local branch
      branch="$(git -C "$REPO_ROOT" symbolic-ref --short HEAD 2>/dev/null || true)"
      if [[ -n "$branch" ]]; then
        log "Fast-forwarding branch $branch from origin/$branch ..."
        git -C "$REPO_ROOT" merge --ff-only "origin/$branch" || warn "Could not fast-forward $branch; keeping current HEAD."
      else
        log "Checking out origin/main ..."
        git -C "$REPO_ROOT" checkout -B main origin/main
      fi
    fi
  fi
}

find_tool() {
  local name="$1" env_var="${2:-}"
  if [[ -n "$env_var" && -n "${!env_var:-}" && -x "${!env_var}" ]]; then
    printf '%s\n' "${!env_var}"
    return 0
  fi
  if command -v "$name" >/dev/null 2>&1; then
    command -v "$name"
    return 0
  fi
  for p in "$BIN_DIR/$name" "$OPT_DIR/oss-cad-suite/bin/$name" "/opt/oss-cad-suite/bin/$name" "/usr/local/bin/$name"; do
    if [[ -x "$p" ]]; then
      printf '%s\n' "$p"
      return 0
    fi
  done
  return 1
}

detect_oss_cad_platform() {
  local os arch
  os="$(uname -s)"
  arch="$(uname -m)"
  case "$os:$arch" in
    Linux:x86_64)   printf 'linux-x64\n' ;;
    Linux:aarch64|Linux:arm64) printf 'linux-arm64\n' ;;
    Darwin:arm64)   printf 'darwin-arm64\n' ;;
    Darwin:x86_64)  printf 'darwin-x64\n' ;;
    *) return 1 ;;
  esac
}

install_oss_cad_suite() {
  local plat api_url asset_url tmpdir tarball
  plat="$(detect_oss_cad_platform)" || { warn "Unsupported OS/arch for OSS CAD Suite auto-install; please install yosys + yosys-abc manually."; return 1; }
  log "Querying latest YosysHQ/oss-cad-suite-build release for $plat..."
  local auth_hdr=()
  local tok="${GITHUB_TOKEN:-${GH_TOKEN:-}}"
  if [[ -n "$tok" ]]; then
    auth_hdr=(-H "Authorization: Bearer $tok")
  fi
  api_url="https://api.github.com/repos/YosysHQ/oss-cad-suite-build/releases/latest"
  asset_url="$(
    curl -fsSL -H "User-Agent: netx-install" "${auth_hdr[@]}" "$api_url" | python3 -c "
import json, sys
plat = sys.argv[1]
rel = json.load(sys.stdin)
for a in rel.get('assets', []):
    name = a.get('name', '')
    if f'oss-cad-suite-{plat}-' in name and name.endswith('.tgz'):
        print(a['browser_download_url'])
        break
" "$plat"
  )"
  if [[ -z "$asset_url" ]]; then
    warn "Could not resolve OSS CAD Suite release URL (check GitHub connectivity)."
    return 1
  fi
  mkdir -p "$OPT_DIR" "$BIN_DIR"
  tmpdir="$(mktemp -d)"
  trap 'rm -rf "$tmpdir"' RETURN
  tarball="$tmpdir/oss-cad-suite.tgz"
  log "Downloading $asset_url ..."
  curl -fL --progress-bar "$asset_url" -o "$tarball"
  log "Extracting OSS CAD Suite into $OPT_DIR/oss-cad-suite ..."
  rm -rf "$OPT_DIR/oss-cad-suite"
  tar -xzf "$tarball" -C "$OPT_DIR"
  for tool in yosys yosys-abc bitwuzla sby; do
    if [[ -x "$OPT_DIR/oss-cad-suite/bin/$tool" ]]; then
      cat > "$BIN_DIR/$tool" <<WRAP
#!/bin/sh
exec "$OPT_DIR/oss-cad-suite/bin/$tool" "\$@"
WRAP
      chmod +x "$BIN_DIR/$tool"
    fi
  done
  log "Installed OSS CAD Suite binaries to $BIN_DIR"
}

install_arisca() {
  if ! command -v git >/dev/null 2>&1; then
    warn "git not found; skipping Arisca build."
    return 1
  fi
  if ! command -v cargo >/dev/null 2>&1; then
    log "cargo not found; installing Rust toolchain via rustup (minimal profile)..."
    curl -fsSL https://sh.rustup.rs | sh -s -- -y --profile minimal --no-modify-path
    export PATH="$HOME/.cargo/bin:$PATH"
  fi
  mkdir -p "$OPT_DIR" "$BIN_DIR"
  local src_dir="$OPT_DIR/arisca"
  if [[ ! -d "$src_dir/.git" ]]; then
    log "Cloning Arisca ($ARISCA_REPO) with submodules into $src_dir ..."
    git clone --recursive "$ARISCA_REPO" "$src_dir"
  fi
  log "Building Arisca release binary at $ARISCA_REV ..."
  git -C "$src_dir" fetch --all --tags >/dev/null 2>&1 || true
  git -C "$src_dir" checkout "$ARISCA_REV" >/dev/null 2>&1 || true
  log "Initializing Arisca git submodules..."
  git -C "$src_dir" submodule sync --recursive
  git -C "$src_dir" submodule update --init --recursive
  (cd "$src_dir" && cargo build --release)
  if [[ -x "$src_dir/target/release/arisca" ]]; then
    ln -sf "$src_dir/target/release/arisca" "$BIN_DIR/arisca"
    log "Installed arisca -> $BIN_DIR/arisca"
  else
    warn "Arisca build finished without target/release/arisca"
    return 1
  fi
}

install_wrappers() {
  local py_exe="$1"
  mkdir -p "$BIN_DIR"
  for entry in "netx:netx.cli" "netx-mcp:netx.server.mcp"; do
    local name="${entry%%:*}" mod="${entry##*:}"
    cat > "$BIN_DIR/$name" <<WRAP
#!/bin/sh
export PYTHONPATH="$REPO_ROOT\${PYTHONPATH:+:\$PYTHONPATH}"
exec "$py_exe" -m $mod "\$@"
WRAP
    chmod +x "$BIN_DIR/$name"
  done
  log "Installed CLI wrappers into $BIN_DIR: netx, netx-mcp"
}

# --- 1. Probe local EDA tools ---
YOSYS_PATH="$(find_tool yosys NETX_YOSYS || true)"
ABC_PATH="$(find_tool yosys-abc NETX_ABC || true)"
BITWUZLA_PATH="$(find_tool bitwuzla NETX_BITWUZLA || true)"
ARISCA_PATH="$(find_tool arisca NETX_ARISCA || true)"

log "Install directory: $REPO_ROOT"
log "Local tool probe:"
log "  yosys     : ${YOSYS_PATH:-MISSING}"
log "  yosys-abc : ${ABC_PATH:-MISSING}"
log "  bitwuzla  : ${BITWUZLA_PATH:-MISSING}"
log "  arisca    : ${ARISCA_PATH:-MISSING}"

if [[ "$CHECK_ONLY" -eq 1 ]]; then
  if [[ -n "$PYTHON_BIN" && -f "$REPO_ROOT/netx/__init__.py" ]]; then
    PYTHONPATH="$REPO_ROOT" "$PYTHON_BIN" -m netx.cli doctor || true
  elif [[ -x "$REPO_ROOT/.venv/bin/python" ]]; then
    PYTHONPATH="$REPO_ROOT" "$REPO_ROOT/.venv/bin/python" -m netx.cli doctor || true
  elif command -v python3 >/dev/null 2>&1 && [[ -f "$REPO_ROOT/netx/__init__.py" ]]; then
    PYTHONPATH="$REPO_ROOT" python3 -m netx.cli doctor || true
  fi
  exit 0
fi

# --- 2. Ensure NetX checkout is present (and updated if requested / remote mode) ---
ensure_repo_checkout

# --- 3. Install missing OSS CAD Suite (yosys / yosys-abc / bitwuzla) ---
if [[ "$SKIP_EDA" -eq 0 ]]; then
  if [[ -n "$YOSYS_PATH" && -n "$ABC_PATH" && -n "$BITWUZLA_PATH" ]]; then
    log "[OK] Reusing local yosys, yosys-abc, and bitwuzla."
  else
    install_oss_cad_suite || warn "OSS CAD Suite auto-install failed."
    YOSYS_PATH="$(find_tool yosys NETX_YOSYS || true)"
    ABC_PATH="$(find_tool yosys-abc NETX_ABC || true)"
    if [[ -z "$YOSYS_PATH" || -z "$ABC_PATH" ]]; then
      echo "[netx-install] ERROR: required EDA binaries (yosys, yosys-abc) are still missing; aborting install." >&2
      exit 1
    fi
  fi
fi

# --- 4. Install missing Arisca ---
if [[ "$SKIP_ARISCA" -eq 0 ]]; then
  if [[ -n "$ARISCA_PATH" ]]; then
    log "[OK] Reusing local arisca ($ARISCA_PATH)."
  else
    install_arisca || warn "Arisca install skipped/failed; core NetX still works, wide multiplier/squarer SCA requires Arisca."
  fi
fi

# --- 5. Install Python environment + NetX ---
NETX_PY=""
if [[ "$SKIP_PYTHON" -eq 0 ]]; then
  if [[ -n "$PYTHON_BIN" ]]; then
    NETX_PY="$PYTHON_BIN"
    log "Installing NetX into explicit Python ($NETX_PY)..."
    "$NETX_PY" -m pip install -e "$REPO_ROOT"
  elif [[ -n "${CONDA_PREFIX:-}" && -x "$CONDA_PREFIX/bin/python" ]]; then
    NETX_PY="$CONDA_PREFIX/bin/python"
    log "Active conda env detected ($CONDA_PREFIX); installing NetX..."
    "$NETX_PY" -m pip install -e "$REPO_ROOT"
  elif [[ "$USE_UV" -eq 1 ]]; then
    if ! command -v uv >/dev/null 2>&1; then
      log "uv not found; installing uv..."
      curl -LsSf https://astral.sh/uv/install.sh | sh
      export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
    fi
    log "Syncing NetX environment with uv..."
    (cd "$REPO_ROOT" && uv sync --locked)
    NETX_PY="$REPO_ROOT/.venv/bin/python"
  fi
else
  if [[ -n "$PYTHON_BIN" ]]; then
    NETX_PY="$PYTHON_BIN"
  elif [[ -x "$REPO_ROOT/.venv/bin/python" ]]; then
    NETX_PY="$REPO_ROOT/.venv/bin/python"
  else
    NETX_PY="$(command -v python3)"
  fi
fi

# --- 6. Install global CLI wrappers into <prefix>/bin ---
if [[ "$SKIP_WRAPPERS" -eq 0 && -n "$NETX_PY" ]]; then
  install_wrappers "$NETX_PY"
fi

# --- 7. Run netx doctor ---
log "Running netx doctor..."
if [[ "$SKIP_EDA" -eq 0 && "$SKIP_PYTHON" -eq 0 ]]; then
  PYTHONPATH="$REPO_ROOT" "$NETX_PY" -m netx.cli doctor
else
  PYTHONPATH="$REPO_ROOT" "$NETX_PY" -m netx.cli doctor || true
fi

# --- 8. Optional cross-agent MCP + Skill registration ---
if [[ -n "$AGENTS" ]]; then
  IFS=',' read -r -a AGENT_ARR <<< "$AGENTS"
  for ag in "${AGENT_ARR[@]}"; do
    ag="${ag// /}"
    [[ -z "$ag" ]] && continue
    log "Installing NetX MCP + Skill integration for agent: $ag (scope=$AGENT_SCOPE)..."
    extra_args=(--agent "$ag" --scope "$AGENT_SCOPE" --install)
    if [[ -n "$DSH_DIR" ]]; then
      extra_args+=(--dsh-dir "$DSH_DIR")
    fi
    if [[ -n "$DSH_PROFILE" ]]; then
      extra_args+=(--dsh-profile "$DSH_PROFILE")
    fi
    PYTHONPATH="$REPO_ROOT" "$NETX_PY" -m netx.cli setup-agent "${extra_args[@]}"
  done
else
  log "Done! Connect NetX MCP + Skill to your installed coding agents:"
  log "  netx setup"
  log "To update NetX later: netx update"
fi

case ":${PATH}:" in
  *":$BIN_DIR:"*) ;;
  *) warn "Add $BIN_DIR to your PATH (e.g. export PATH=\"$BIN_DIR:\$PATH\") to use \`netx\` from any terminal." ;;
esac
