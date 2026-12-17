#!/usr/bin/env bash
# =============================================================================
# build_inside_container.sh — runs INSIDE the matter-sdk-builder container
# =============================================================================
# One nightly build, executed by the Mac mini runner via:
#   docker run --rm \
#     -v ~/matter-output:/output \
#     -v "$GITHUB_WORKSPACE/Matter_CI":/matter-ci:ro \
#     matter-sdk-builder:master \
#     bash /matter-ci/docker/build_inside_container.sh
#
# Flow (bootstrap is BAKED into the image — never re-run here):
#   1. git fetch + hard-reset the SDK to origin/<branch>  (latest SDK code)
#   2. sync submodules
#   3. source scripts/activate.sh
#   4. resolve enabled apps via discover_targets.py
#   5. build each app + chip-tool + python controller (live ninja progress,
#      per-app pass/fail + diagnose_error)
#   6. copy binaries + wheels + build-info.json + build_status.json to /output
#
# Reads (read-only): /matter-ci/config/build_config.yaml, /matter-ci/scripts/*
# Writes:            /output  (→ ~/matter-output on the Mac mini host)
#
# Resilient: one app failing does NOT stop others. chip-tool and the python
# controller ARE fatal (tests need them).
#
# EXIT CODE — deliberately tolerant of PARTIAL builds, because
# google_drive.upload_on_partial=true wants the apps that DID build to ship, and
# the workflow only uploads when this job succeeds:
#   0  every app built, OR some apps failed but at least one binary was produced
#   1  chip-tool / python controller failed (fatal, exits early), OR apps were
#      enabled and NOT ONE produced a binary — an empty bundle is never useful,
#      and reporting that as success is how a no-app bundle used to reach the RPi
#      and make every TC fail with "binary not built".
# =============================================================================

set -o pipefail   # no -e / -u — activate.sh has unbound vars; app failures are non-fatal

# ── Paths (overridable via env for local testing) ───────────────────────────
MATTER_CI="${MATTER_CI:-/matter-ci}"
SDK_DIR="${SDK_DIR:-/connectedhomeip}"
OUTPUT="${OUTPUT:-/output}"
CONFIG_FILE="${CONFIG_FILE:-${MATTER_CI}/config/build_config.yaml}"
DISCOVER="${MATTER_CI}/scripts/discover_targets.py"
SUBMODULE_JOBS="${SUBMODULE_JOBS:-4}"

LOG_DIR="${OUTPUT}/build_logs"
DISCOVERED_APPS_JSON="${LOG_DIR}/discovered_apps.json"
mkdir -p "${LOG_DIR}" "${OUTPUT}/apps" "${OUTPUT}/wheels"

# ── Build mode ───────────────────────────────────────────────────────────────
# Build modes (like the legacy native RPi build), adapted to the container:
#   full        → re-clone SDK + clean + bootstrap + build   (ignore baked SDK)
#   skip-clone  → git-pull SDK   + clean + bootstrap + build  (DEFAULT)
#   skip-all    → build only, using the SDK + env baked into the image as-is
# The image already has a clone + bootstrap baked; full/skip-clone re-do them so
# the environment matches freshly-pulled code, skip-all is the fast path.
BUILD_MODE="skip-clone"
while [[ $# -gt 0 ]]; do
    case "$1" in
        --mode) BUILD_MODE="$2"; shift 2 ;;
        *) echo "[WARN] Unknown arg: $1"; shift ;;
    esac
done
case "${BUILD_MODE}" in
    full|skip-clone|skip-all) ;;
    *) echo "[ERROR] Invalid --mode '${BUILD_MODE}' (full|skip-clone|skip-all)"; exit 1 ;;
esac

# ── Colours / logging ────────────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
CYAN='\033[0;36m'; BOLD='\033[1m'; NC='\033[0m'
log()  { echo -e "${CYAN}[BUILD]${NC} $*"; }
ok()   { echo -e "${GREEN}[  OK ]${NC} $*"; }
warn() { echo -e "${YELLOW}[ WARN]${NC} $*"; }
fail() { echo -e "${RED}[FAIL ]${NC} $*" >&2; exit 1; }
banner() {
    echo -e "\n${BOLD}${CYAN}══════════════════════════════════════${NC}"
    echo -e "${BOLD}${CYAN}  $*${NC}"
    echo -e "${BOLD}${CYAN}══════════════════════════════════════${NC}\n"
}

# ── Config helpers ───────────────────────────────────────────────────────────
cfg_get() {
    python3 - "${CONFIG_FILE}" "$@" <<'PY'
import sys, yaml
cfg = yaml.safe_load(open(sys.argv[1]))
val = cfg
for k in sys.argv[2:]:
    val = val.get(k, "") if isinstance(val, dict) else ""
print("" if val is None else val)
PY
}
cfg_bool() { [[ "$(cfg_get "$@")" =~ ^[Tt]rue$ ]]; }

# ── Build result tracking ────────────────────────────────────────────────────
declare -A BUILD_STATUS
declare -A BUILD_ERROR
declare -A BUILD_SECONDS   # name -> integer build seconds
declare -A BUILD_SIZE      # name -> human binary size (e.g. 179M)
PASSED_APPS=(); FAILED_APPS=()
APPS_EXPECTED=0            # reference apps we attempted (set by build_apps)
APPS_COPIED=0              # binaries actually staged into /output/apps (collect_output)
CCACHE_GN_ARG=""           # 'pw_command_launcher="ccache"' when ccache is usable

# ── Error conclusion helper ──────────────────────────────────────────────────
# Analyses a failed build's log and returns a human-readable conclusion. Covers
# every case the legacy native RPi build diagnosed, plus container-specific ones
# (missing pkg-config lib, missing binary).
diagnose_error() {
    local app_name="$1" error_log="$2" conclusion=""
    if [[ ! -f "${error_log}" ]]; then
        echo "Build log not found — build may have crashed before starting"; return
    fi
    local content; content=$(cat "${error_log}" 2>/dev/null || echo "")
    if echo "${content}" | grep -q "No such file or directory.*source_dir\|does not exist\|source directory"; then
        conclusion="❌ WRONG SOURCE PATH — source_dir for '${app_name}' does not exist in the SDK."
    elif echo "${content}" | grep -q "No such file or directory.*build_dir\|cannot create.*build"; then
        conclusion="❌ WRONG BUILD PATH — the build_dir for '${app_name}' is invalid."
    elif echo "${content}" | grep -q "fatal error:.*No such file or directory"; then
        local mh; mh=$(echo "${content}" | grep "fatal error:" | grep "No such file" | head -1 | sed "s/.*fatal error: //")
        conclusion="❌ MISSING HEADER FILE — ${mh}\n   Fix: add the system package to apt-packages.txt and rebuild the image"
    elif echo "${content}" | grep -q "Package .* was not found in the pkg-config\|No package .* found"; then
        local pkg; pkg=$(echo "${content}" | grep -oiE "Package '[^']+'|package [^ ]+ was not found" | head -1)
        conclusion="❌ MISSING PKG-CONFIG LIB — ${pkg}\n   Fix: add the -dev package to apt-packages.txt and rebuild the image"
    elif echo "${content}" | grep -q "error:.*command not found\|gn: not found\|ninja: not found"; then
        conclusion="❌ TOOL NOT FOUND — gn/ninja not in PATH.\n   Fix: the image bootstrap may be stale — rebuild the image"
    elif echo "${content}" | grep -q "out of memory\|OOM\|std::bad_alloc"; then
        conclusion="❌ OUT OF MEMORY — build ran out of RAM.\n   Fix: raise Docker Desktop memory (Settings → Resources)"
    elif echo "${content}" | grep -q "error:.*undeclared\|error:.*undefined reference"; then
        conclusion="❌ COMPILATION ERROR — likely an SDK version mismatch.\n   Fix: check sdk.branch or rebuild the image against the new SDK"
    elif echo "${content}" | grep -q "subcommand failed\|ninja: build stopped"; then
        conclusion="❌ NINJA BUILD FAILED — one or more compile units failed. See the error log."
    elif echo "${content}" | grep -q "timeout\|timed out"; then
        conclusion="❌ BUILD TIMEOUT — build exceeded its time limit."
    elif echo "${content}" | grep -qi "permission denied"; then
        conclusion="❌ PERMISSION DENIED — file/dir permission issue in the container or on the /output mount."
    else
        conclusion="❌ BUILD FAILED — unknown error. Check the full log."
    fi
    echo -e "${conclusion}"
}

# ── Generic build runner (live ninja progress + diagnose) ────────────────────
# Usage: do_build <name> <fatal:0|1> <expected_binary|""> -- <command> [args...]
# If expected_binary is non-empty, the app is only PASS when ninja succeeds AND
# that file exists — so a green ninja that produced no/misnamed binary is an
# honest FAIL (not a lie in build_status.json). Pass "" to skip the check
# (e.g. the python controller, which produces a venv + wheels, not one binary).
do_build() {
    local name="$1" fatal="$2" expected_binary="$3"; shift 3
    [[ "$1" == "--" ]] && shift

    local tmp_log="${LOG_DIR}/${name}_build_full.log"
    local err_log="${LOG_DIR}/${name}_build_error.log"
    local start_ts; start_ts=$(date +%s)

    "$@" > "${tmp_log}" 2>&1 &
    local pid=$!

    local last_printed=0 step_num=0 step_total=0 last_step=""
    while kill -0 "${pid}" 2>/dev/null; do
        local latest; latest=$(tail -1 "${tmp_log}" 2>/dev/null || echo "")
        if [[ "${latest}" =~ ^\[([[:space:]0-9]+)/([0-9]+)\] ]]; then
            step_num="${BASH_REMATCH[1]// /}"; step_total="${BASH_REMATCH[2]}"
            if (( step_num - last_printed >= 50 )) || [[ "${latest}" == *"FAILED:"* ]]; then
                echo -e "  ${CYAN}[${step_num}/${step_total}]${NC} ${latest#*\] }"
                last_printed="${step_num}"
            fi
            last_step="${latest}"
        elif [[ "${latest}" == *"Installing"* || "${latest}" == *"Collecting"* ]]; then
            echo -e "  ${CYAN}[pip]${NC} ${latest}"
        elif [[ "${latest}" == *"FAILED:"* ]]; then
            echo -e "  ${RED}[FAIL]${NC} ${latest}"
        fi
        sleep 1
    done

    local rc; if wait "${pid}"; then rc=0; else rc=$?; fi

    [[ -n "${last_step}" ]] && echo -e "  ${CYAN}[${step_num}/${step_total}]${NC} ${last_step#*\] }"
    local elapsed=$(( $(date +%s) - start_ts )) elapsed_str
    if (( elapsed >= 60 )); then elapsed_str="$((elapsed/60))m $((elapsed%60))s"; else elapsed_str="${elapsed}s"; fi
    BUILD_SECONDS["${name}"]="${elapsed}"

    # Honest PASS: ninja succeeded AND the expected binary actually exists.
    local no_binary=0
    if (( rc == 0 )) && [[ -n "${expected_binary}" && ! -f "${expected_binary}" ]]; then
        no_binary=1
    fi

    if (( rc == 0 && no_binary == 0 )); then
        BUILD_STATUS["${name}"]="PASS"; PASSED_APPS+=("${name}")
        ok "└─ ${name} built successfully (${elapsed_str})"
    else
        local conclusion
        if (( no_binary == 1 )); then
            conclusion="❌ BINARY NOT FOUND — ninja succeeded but ${expected_binary} was not produced (binary-name mismatch or unexpected output path)."
            printf '%s\n' "${conclusion}" > "${err_log}"
            echo -e "${RED}[FAIL]${NC} └─ ${name}: ninja OK but binary missing at ${expected_binary}"
        else
            tail -50 "${tmp_log}" > "${err_log}" 2>/dev/null || true
            echo -e "\n${RED}── Build error output ──────────────────────────────${NC}"
            grep -E "error:|FAILED:|fatal error:" "${tmp_log}" 2>/dev/null | tail -20 || tail -20 "${tmp_log}" 2>/dev/null
            echo -e "${RED}────────────────────────────────────────────────────${NC}\n"
            conclusion=$(diagnose_error "${name}" "${err_log}")
            echo -e "${RED}[FAIL]${NC} └─ ${name} build failed after ${elapsed_str}"
        fi
        BUILD_STATUS["${name}"]="FAIL"; BUILD_ERROR["${name}"]="${conclusion}"; FAILED_APPS+=("${name}")
        echo -e "       ${conclusion}"
        echo -e "       Full log : ${tmp_log}"
        if (( fatal == 1 )); then
            fail "❌ ${name} build failed — required for tests, cannot continue.
   Error log: ${err_log}
   ${conclusion}"
        fi
    fi
    return 0   # never abort the caller; fatal handled above
}

# =============================================================================
# STEP 1 — Prepare the SDK (clone / pull / nothing, per --mode)
# =============================================================================
_checkout_submodules() {
    log "Syncing submodules (platform: linux)..."
    for attempt in 1 2 3; do
        python3 scripts/checkout_submodules.py \
            --platform linux --shallow --recursive \
            --jobs "${SUBMODULE_JOBS}" --allow-changing-global-git-config \
            && break || { warn "submodule checkout attempt ${attempt}/3 failed — retrying in 5s"; sleep 5; }
    done
    ok "Submodules synced."
}

# full — re-clone the SDK fresh (ignore the baked checkout entirely)
sdk_clone() {
    banner "Step 1 — Clone SDK (full)"
    local repo branch
    repo=$(cfg_get sdk repo); branch=$(cfg_get sdk branch); branch="${branch:-master}"
    [[ -n "${repo}" ]] || fail "❌ sdk.repo is empty in build_config.yaml"
    log "Repo   : ${repo}"
    log "Branch : ${branch}"
    warn "full mode: re-cloning + re-bootstrapping inside the container (slow — "
    warn "this re-does the work baked into the image)."
    rm -rf "${SDK_DIR}"
    git clone --branch "${branch}" "${repo}" "${SDK_DIR}" \
        || fail "❌ Clone failed: ${repo} (${branch})"
    cd "${SDK_DIR}"
    local sha; sha=$(cfg_get sdk sha)
    [[ -n "${sha}" ]] && { log "Pinning to SHA: ${sha}"; git checkout -f "${sha}" || fail "❌ checkout ${sha} failed"; }
    ok "SDK cloned → $(git rev-parse --short HEAD)"
    _checkout_submodules
}

# skip-clone — update the baked SDK checkout to latest (git pull)
sdk_update() {
    banner "Step 1 — Update SDK (skip-clone / git pull)"
    [[ -d "${SDK_DIR}/.git" ]] || fail "❌ SDK not found at ${SDK_DIR} — image built correctly?"
    local branch sha image_branch
    branch=$(cfg_get sdk branch); branch="${branch:-master}"
    sha=$(cfg_get sdk sha)
    image_branch=""; [[ -f /image-sdk-branch ]] && image_branch=$(cat /image-sdk-branch)
    log "Config branch: ${branch}"
    if [[ -n "${image_branch}" && "${image_branch}" != "${branch}" ]]; then
        warn "Config branch (${branch}) != image branch (${image_branch}) — consider rebuilding the image."
    fi
    cd "${SDK_DIR}"
    log "Image baked commit (before pull): $(git rev-parse --short HEAD 2>/dev/null || echo '?')"
    git fetch --tags origin "${branch}" || fail "❌ git fetch failed for '${branch}'"
    if [[ -n "${sha}" ]]; then
        log "Pinning to SHA: ${sha}"
        git checkout -f "${sha}" || fail "❌ checkout ${sha} failed"
    else
        git checkout -f "${branch}" 2>/dev/null || git checkout -B "${branch}" "origin/${branch}"
        git reset --hard "origin/${branch}" || fail "❌ reset to origin/${branch} failed"
    fi
    ok "SDK updated → BUILDING AT COMMIT: $(git rev-parse --short HEAD) (branch ${branch})"
    _checkout_submodules
}

# clean — remove build outputs + the pigweed env (forces a clean bootstrap),
# (removes build outputs + the pigweed env). Used by full + skip-clone.
clean_builds() {
    banner "Step 1b — Clean old builds + environment"
    cd "${SDK_DIR}"
    [[ -d out ]] && { log "Removing out/ ..."; rm -rf out; }
    [[ -d .environment ]] && { log "Removing .environment/ ..."; rm -rf .environment; }
    ok "Clean complete."
}

# bootstrap — recreate the pigweed env. Used by full + skip-clone (after clean),
# so the environment matches freshly-cloned/pulled code.
bootstrap_sdk() {
    banner "Step 1c — Bootstrap"
    cd "${SDK_DIR}"
    log "Running scripts/bootstrap.sh (this is the slow step)..."
    bash scripts/bootstrap.sh || fail "❌ bootstrap.sh failed — check apt-packages.txt / SDK deps."
    ok "Bootstrap complete."
}

# =============================================================================
# STEP 2 — Activate the (baked) build environment
# =============================================================================
activate_env() {
    banner "Step 2 — Activate Environment"
    cd "${SDK_DIR}"
    [[ -f scripts/activate.sh ]] || fail "❌ scripts/activate.sh missing — image bootstrap incomplete."
    set +u; source scripts/activate.sh   # activate.sh references unbound vars
    command -v gn    >/dev/null || fail "❌ gn not found — image bootstrap is stale; rebuild the image."
    command -v ninja >/dev/null || fail "❌ ninja not found — image bootstrap is stale; rebuild the image."
    ok "Environment active. gn=$(command -v gn)  ninja=$(command -v ninja)"
}

# =============================================================================
# STEP 2b — Compiler cache
# =============================================================================
# The workflow mounts a persistent host dir (~/matter-ccache) at /root/.ccache,
# but mounting it alone did nothing: ccache was neither installed in the image
# nor wired into the build, so every nightly compiled cold. Pigweed's
# pw_command_launcher is the SDK's supported hook — it prefixes every compile
# command, so ccache sees them all. Cache hits survive `clean_builds` (which only
# removes out/ and .environment/) and survive the --rm container.
setup_ccache() {
    banner "Step 2b — Compiler cache (ccache)"
    if ! command -v ccache >/dev/null 2>&1; then
        warn "ccache not installed in this image — building WITHOUT a compiler cache."
        warn "Add 'ccache' to apt-packages.txt and rebuild the image:"
        warn "  ./Matter_CI/docker/build_image.sh <branch>"
        CCACHE_GN_ARG=""
        return
    fi
    export CCACHE_DIR="${CCACHE_DIR:-/root/.ccache}"
    export CCACHE_MAXSIZE="${CCACHE_MAXSIZE:-20G}"
    # Compiler paths come from the pigweed env and change between bootstraps;
    # hashing content instead of mtime/path keeps hits across a re-bootstrap.
    export CCACHE_COMPILERCHECK="${CCACHE_COMPILERCHECK:-content}"
    export CCACHE_SLOPPINESS="${CCACHE_SLOPPINESS:-time_macros,include_file_mtime,include_file_ctime}"
    mkdir -p "${CCACHE_DIR}"
    if ! mkdir -p "${CCACHE_DIR}/tmp" 2>/dev/null; then
        warn "${CCACHE_DIR} is not writable — is the host dir mounted? Disabling ccache."
        CCACHE_GN_ARG=""
        return
    fi
    # Only pass the gn arg if this SDK/pigweed actually DECLARES it. gn treats an
    # unknown build arg as a hard error ("Build argument has no effect"), which
    # would fail EVERY app instead of just skipping the cache — never worth it.
    if ! grep -rqs --include='*.gni' --include='*.gn' \
            'declare_args' "${SDK_DIR}/third_party/pigweed" 2>/dev/null || \
       ! grep -rqs --include='*.gni' --include='*.gn' \
            'pw_command_launcher' "${SDK_DIR}/third_party/pigweed" "${SDK_DIR}/build" 2>/dev/null; then
        warn "This SDK checkout does not declare pw_command_launcher — skipping the"
        warn "ccache gn arg (an undeclared gn arg is a hard build error)."
        CCACHE_GN_ARG=""
        return
    fi
    ccache --max-size="${CCACHE_MAXSIZE}" >/dev/null 2>&1 || true
    ccache --zero-stats >/dev/null 2>&1 || true   # per-run stats, printed at the end
    CCACHE_GN_ARG='pw_command_launcher="ccache"'
    ok "ccache enabled: dir=${CCACHE_DIR} max=${CCACHE_MAXSIZE} ($(ccache --version 2>/dev/null | head -1))"
    log "gn arg: ${CCACHE_GN_ARG}"
}

# Print this run's hit/miss stats so the cache's value is visible in the CI log.
report_ccache() {
    [[ -n "${CCACHE_GN_ARG}" ]] || return 0
    banner "ccache statistics (this build)"
    ccache --show-stats 2>/dev/null || true
}

# =============================================================================
# STEP 3 — Resolve enabled apps (dynamic discovery)
# =============================================================================
discover_apps() {
    banner "Step 3 — Discover Reference Apps"
    [[ -f "${DISCOVER}" ]] || fail "❌ discover_targets.py not found at ${DISCOVER} (is /matter-ci mounted?)"

    log "Resolving apps from SDK via discover_targets.py..."
    if ! python3 "${DISCOVER}" --sdk-dir "${SDK_DIR}" --config "${CONFIG_FILE}" \
            --emit-apps-json > "${DISCOVERED_APPS_JSON}" 2> "${LOG_DIR}/discover.log"; then
        cat "${LOG_DIR}/discover.log" >&2
        fail "❌ App discovery failed — see log above. Log: ${LOG_DIR}/discover.log"
    fi
    local n; n=$(python3 -c "import json,sys;print(len(json.load(open(sys.argv[1]))))" "${DISCOVERED_APPS_JSON}" 2>/dev/null || echo 0)
    if [[ "${n}" -eq 0 ]]; then
        cat "${LOG_DIR}/discover.log" >&2
        fail "❌ App discovery returned 0 apps — check discovery.apps enabled flags in build_config.yaml."
    fi
    grep -E "^\[(INFO|WARN)\]" "${LOG_DIR}/discover.log" >&2 || true
    ok "Discovered ${n} reference app(s)."
    python3 - "${DISCOVERED_APPS_JSON}" <<'PY'
import json, sys
for a in json.load(open(sys.argv[1])):
    print(f"   • {a['name']:24} {a['source_dir']:44} -> {a['binary_name']}")
PY
}

# Emit TSV (name, source_dir, build_dir, binary_name, extra_gn_args) per enabled app.
apps_tsv() {
    python3 - "${DISCOVERED_APPS_JSON}" <<'PY'
import json, sys
for a in json.load(open(sys.argv[1])):
    if a.get("enabled", True):
        # cols: name  source_dir  build_dir  binary_name(deployed)  built_binary(real file)  extra_gn_args
        bin_deployed = a["binary_name"]
        bin_built = a.get("built_binary", bin_deployed)
        print("\t".join([a["name"], a["source_dir"], a["build_dir"], bin_deployed, bin_built, a.get("extra_gn_args", "")]))
PY
}

# =============================================================================
# STEP 4 — Build reference apps
# =============================================================================
build_apps() {
    banner "Step 4 — Reference Apps"
    cd "${SDK_DIR}"
    local count=0
    while IFS=$'\t' read -r name src bdir bin bbin gnargs; do
        [[ -z "${name}" ]] && continue
        count=$((count+1))
        # Append the ccache launcher (empty string when ccache is unavailable).
        gnargs="${gnargs}${CCACHE_GN_ARG:+ ${CCACHE_GN_ARG}}"
        log "┌─ Building : ${name}"
        log "│  source   : ${src}"
        log "│  output   : ${bdir}"
        log "│  gn_args  : ${gnargs:-<none>}"
        log "│  command  : cd ${SDK_DIR} && scripts/examples/gn_build_example.sh ${src} ${bdir} ${gnargs}"
        if [[ ! -d "${src}" ]]; then
            echo "Source directory not found: ${SDK_DIR}/${src}" > "${LOG_DIR}/${name}_build_error.log"
            BUILD_STATUS["${name}"]="FAIL"
            BUILD_ERROR["${name}"]="❌ WRONG SOURCE PATH — '${src}' does not exist in SDK"
            FAILED_APPS+=("${name}")
            echo -e "${RED}[FAIL]${NC} ${name} — source directory not found: ${src}"
            continue
        fi
        # shellcheck disable=SC2086 — gnargs must word-split into separate gn args
        do_build "${name}" 0 "${SDK_DIR}/${bdir}/${bbin}" -- scripts/examples/gn_build_example.sh "${src}" "${bdir}" ${gnargs}
        echo ""
    done < <(apps_tsv)
    APPS_EXPECTED="${count}"
    (( count == 0 )) && warn "No reference apps enabled — nothing built."
}

# =============================================================================
# STEP 5 — chip-tool (fatal)
# =============================================================================
build_chip_tool() {
    banner "Step 5 — chip-tool"
    if ! cfg_bool chip_tool enabled; then warn "chip-tool disabled — skipping."; return; fi
    cd "${SDK_DIR}"
    local src bdir bin gnargs
    src=$(cfg_get chip_tool source_dir); bdir=$(cfg_get chip_tool build_dir)
    bin=$(cfg_get chip_tool binary_name); gnargs=$(cfg_get chip_tool extra_gn_args)
    gnargs="${gnargs}${CCACHE_GN_ARG:+ ${CCACHE_GN_ARG}}"
    [[ -d "${src}" ]] || fail "❌ chip-tool source_dir '${src}' does not exist in SDK"
    log "command : cd ${SDK_DIR} && scripts/examples/gn_build_example.sh ${src} ${bdir} ${gnargs}"
    # shellcheck disable=SC2086
    do_build "chip-tool" 1 "${SDK_DIR}/${bdir}/${bin}" -- scripts/examples/gn_build_example.sh "${src}" "${bdir}" ${gnargs}
}

# =============================================================================
# STEP 6 — Python controller (fatal)
# =============================================================================
build_python_controller() {
    banner "Step 6 — Python Controller"
    if ! cfg_bool python_controller enabled; then warn "python controller disabled — skipping."; return; fi
    cd "${SDK_DIR}"
    local venv extra
    venv=$(cfg_get python_controller install_venv_name); venv="${venv:-python_env}"
    extra=$(cfg_get python_controller extra_args)
    # Remove any stale venv / python_lib so the build is fresh + complete.
    [[ -d "${venv}" ]] && rm -rf "${venv}"
    [[ -d out/python_lib ]] && rm -rf out/python_lib
    log "command : cd ${SDK_DIR} && source scripts/activate.sh && scripts/build_python.sh -m platform -d true -i ${venv} ${extra}"
    # shellcheck disable=SC2086
    # No single-binary check for the python controller — venv + wheels, not one exe.
    do_build "python-controller" 1 "" -- scripts/build_python.sh -m platform -d true -i "${venv}" ${extra}
}

# =============================================================================
# STEP 7 — Copy outputs to /output + write manifests
# =============================================================================
# Copy a built binary into the bundle WITHOUT its debug symbols, using the same
# command as the Matter Test Harness (chip-cert-bins Dockerfile). The SDK builds
# with full debug info by default, which made each app ~100-200 MB and the bundle
# ~1.35 GB. Only the copy is stripped: the build tree stays intact for incremental
# builds. A strip failure is not fatal; the unstripped copy is shipped instead.
# Sets COPIED_SIZE to the size of the file that ships.
COPIED_SIZE=""
copy_stripped() {
    local src="$1" dst="$2" before after
    cp -f "${src}" "${dst}" || return 1
    before=$(du -h "${dst}" | cut -f1)
    # Strip to a temp file so a failed strip can never leave a damaged binary.
    if strip --strip-unneeded -o "${dst}.stripped" "${dst}" \
            && chmod --reference="${src}" "${dst}.stripped" \
            && mv -f "${dst}.stripped" "${dst}"; then
        after=$(du -h "${dst}" | cut -f1)
        log "strip $(basename "${dst}"): ${before} → ${after}"
    else
        rm -f "${dst}.stripped"
        warn "strip failed for $(basename "${dst}") — shipping it unstripped (${before})"
        after="${before}"
    fi
    COPIED_SIZE="${after}"
}

collect_output() {
    banner "Step 7 — Collect Output → ${OUTPUT}"
    cd "${SDK_DIR}"

    # 7a. Reference app binaries
    local copied=0
    while IFS=$'\t' read -r name src bdir bin bbin gnargs; do
        [[ -z "${name}" ]] && continue
        # Locate the real built file by its produced name (bbin); deploy it
        # under bin (the override name when set) so colliding binaries stay
        # distinct in the bundle (e.g. light vs light-data-model-no-unique-id).
        local path="${SDK_DIR}/${bdir}/${bbin}"
        if [[ -f "${path}" ]]; then
            copy_stripped "${path}" "${OUTPUT}/apps/${bin}"
            local sz="${COPIED_SIZE}"
            BUILD_SIZE["${name}"]="${sz}"
            ok "app  ${bin} (${sz})"; copied=$((copied+1))
        else
            warn "app  ${bin} not found at ${path} — skipping (build likely failed)"
        fi
    done < <(apps_tsv)
    APPS_COPIED="${copied}"
    log "Copied ${copied} app binary(ies) → ${OUTPUT}/apps/"

    # 7b. chip-tool
    if cfg_bool chip_tool enabled; then
        local ct="${SDK_DIR}/$(cfg_get chip_tool build_dir)/$(cfg_get chip_tool binary_name)"
        if [[ -f "${ct}" ]]; then copy_stripped "${ct}" "${OUTPUT}/chip-tool"; \
             BUILD_SIZE["chip-tool"]="${COPIED_SIZE}"; ok "chip-tool copied (${BUILD_SIZE[chip-tool]})"; \
        else warn "chip-tool not found at ${ct}"; fi
    fi

    # 7c. Python wheels (same locations upload_artifacts.py expects)
    local wheel_dirs=(
        "out/python_lib/obj/src/controller/python/matter-controller-wheels"
        "out/python_lib/obj/src/python_testing/matter_testing_infrastructure/matter-testing._build_wheel"
        "out/python_lib/obj/scripts/matter_yamltests_distribution._build_wheel"
    )
    local wcount=0
    for d in "${wheel_dirs[@]}"; do
        [[ -d "${d}" ]] || continue
        while IFS= read -r whl; do
            cp -f "${whl}" "${OUTPUT}/wheels/"; wcount=$((wcount+1))
        done < <(find "${d}" -maxdepth 1 -name '*.whl' 2>/dev/null)
    done
    log "Copied ${wcount} wheel(s) → ${OUTPUT}/wheels/"

    # 7c-2. SDK python_testing requirements — the authoritative, evolving list of
    #       per-test-case deps (pycountry, validators, zeroconf, …). Ship them so
    #       the bundle's install.sh can install exactly what THIS SDK commit needs
    #       (a hardcoded dep list can't keep up as upstream TCs add imports).
    mkdir -p "${OUTPUT}/test-requirements"
    local rcount=0
    for req in src/python_testing/requirements.txt src/python_testing/requirements.nfc.txt; do
        if [[ -f "${req}" ]]; then
            cp -f "${req}" "${OUTPUT}/test-requirements/"; rcount=$((rcount+1))
        fi
    done
    if (( rcount > 0 )); then ok "Copied ${rcount} test-requirements file(s) → ${OUTPUT}/test-requirements/"
    else warn "No src/python_testing/requirements*.txt found in SDK"; fi

    # 7d. build-info.json (branch/commit/date) — host upload reads this since
    #     the SDK is not available on the Mac mini host.
    local commit branch date
    commit=$(git rev-parse HEAD 2>/dev/null || echo "unknown")
    branch=$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo "unknown")
    date=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
    python3 - "$commit" "$branch" "$date" "${OUTPUT}/build-info.json" <<'PY'
import json, sys
commit, branch, date, out = sys.argv[1:5]
json.dump({"commit": commit, "commit_short": commit[:9], "branch": branch,
           "date": date, "arch": "arm64", "platform": "linux"},
          open(out, "w"), indent=2)
PY
    ok "Wrote build-info.json (commit ${commit:0:9}, branch ${branch})"

    # 7e. build_status.json — per-target PASS/FAIL (used by summary/notify)
    {
        echo "{"
        local first=1
        for k in "${!BUILD_STATUS[@]}"; do
            [[ ${first} -eq 0 ]] && echo ","
            printf '  "%s": "%s"' "${k}" "${BUILD_STATUS[$k]}"
            first=0
        done
        echo ""
        echo "}"
    } > "${OUTPUT}/build_status.json"
    cp -f "${DISCOVERED_APPS_JSON}" "${OUTPUT}/discovered_apps.json" 2>/dev/null || true

    # 7f. build_report.json (machine) + build_summary.md (human table) — rich
    #     per-target details (status, build time, size). build_status.json stays
    #     the simple {name: status} map notify.py / upload_artifacts.py consume.
    #     build_summary.md is cat'd verbatim into the GitHub job summary.
    # Write the per-target data to a TSV, then let python read it from that file
    # (NOT stdin — `python3 -` reads its program from stdin via the heredoc).
    local report_tsv="${LOG_DIR}/build_report.tsv"
    {
        for k in "${!BUILD_STATUS[@]}"; do
            printf '%s\t%s\t%s\t%s\n' \
                "${k}" "${BUILD_STATUS[$k]}" "${BUILD_SECONDS[$k]:-}" "${BUILD_SIZE[$k]:-}"
        done
    } > "${report_tsv}"
    python3 - "${report_tsv}" "${OUTPUT}/build_report.json" "${OUTPUT}/build_summary.md" <<'PY'
import sys, json
tsv, report_out, md_out = sys.argv[1], sys.argv[2], sys.argv[3]
rows = []
for line in open(tsv):
    line = line.rstrip("\n")
    if not line:
        continue
    name, status, secs, size = (line.split("\t") + ["", "", ""])[:4]
    secs_i = int(secs) if secs.isdigit() else None
    dur = (f"{secs_i//60}m {secs_i%60}s" if secs_i and secs_i >= 60
           else (f"{secs_i}s" if secs_i is not None else ""))
    rows.append({"name": name, "status": status,
                 "seconds": secs_i, "duration": dur, "size": size or "-"})
# failed first, then slowest first
rows.sort(key=lambda r: (r["status"] != "FAIL", -(r["seconds"] or 0)))
json.dump(rows, open(report_out, "w"), indent=2)

npass = sum(1 for r in rows if r["status"] == "PASS")
nfail = sum(1 for r in rows if r["status"] == "FAIL")
total = sum(r["seconds"] or 0 for r in rows)
with open(md_out, "w") as f:
    f.write(f"### Build results — {npass} passed, {nfail} failed "
            f"(total build time {total//60}m {total%60}s)\n\n")
    f.write("| Target | Status | Build time | Binary size |\n")
    f.write("|---|---|---|---|\n")
    for r in rows:
        icon = "✅" if r["status"] == "PASS" else "❌"
        f.write(f"| `{r['name']}` | {icon} {r['status']} | "
                f"{r['duration'] or '—'} | {r['size']} |\n")
PY
}

# =============================================================================
# Summary
# =============================================================================
print_summary() {
    banner "Build Summary"
    echo -e "${BOLD}SDK commit:${NC} $(cd "${SDK_DIR}" && git rev-parse --short HEAD 2>/dev/null)"
    echo -e "${BOLD}Passed (${#PASSED_APPS[@]}):${NC} ${PASSED_APPS[*]:-none}"
    if (( ${#FAILED_APPS[@]} > 0 )); then
        echo -e "${RED}${BOLD}Failed (${#FAILED_APPS[@]}):${NC} ${FAILED_APPS[*]}"
        for a in "${FAILED_APPS[@]}"; do echo -e "  ${RED}✘${NC} ${a} — ${BUILD_ERROR[$a]:-}"; done
    fi
    echo -e "\nOutput bundle staged at: ${OUTPUT} (→ ~/matter-output on the host)"
}

# =============================================================================
main() {
    banner "Matter CI — Docker Build (inside container)"
    log "Host   : $(hostname)  |  arch: $(uname -m)"
    log "Date   : $(date -u)"
    log "Config : ${CONFIG_FILE}"
    log "SDK    : ${SDK_DIR}"
    log "Output : ${OUTPUT}"
    log "Mode   : ${BUILD_MODE}"

    [[ -f "${CONFIG_FILE}" ]] || fail "❌ build_config.yaml not found at ${CONFIG_FILE} (is /matter-ci mounted?)"

    # Mode dispatch:
    #   full       → clone + clean + bootstrap
    #   skip-clone → pull  + clean + bootstrap
    #   skip-all   → nothing (use the SDK + env baked into the image as-is)
    case "${BUILD_MODE}" in
        full)
            sdk_clone; clean_builds; bootstrap_sdk ;;
        skip-clone)
            sdk_update; clean_builds; bootstrap_sdk ;;
        skip-all)
            banner "Step 1 — Skip SDK update (skip-all)"
            [[ -d "${SDK_DIR}/.git" ]] || fail "❌ SDK not found at ${SDK_DIR}"
            cd "${SDK_DIR}"
            warn "skip-all: building the image's baked SDK commit as-is ($(git rev-parse --short HEAD 2>/dev/null)) — no pull, no bootstrap."
            ;;
    esac

    activate_env
    setup_ccache
    discover_apps
    build_apps
    build_chip_tool
    build_python_controller
    report_ccache
    collect_output
    print_summary

    # Exit status (see the EXIT CODE note in the header). A partial build stays
    # green so upload_on_partial can ship what did build; a build that produced
    # NO app binaries at all is a hard failure — an empty bundle would otherwise
    # be uploaded and every TC on the RPi would fail with "binary not built".
    if (( APPS_EXPECTED > 0 && APPS_COPIED == 0 )); then
        echo -e "\n${RED}${BOLD}[FAIL ]${NC} ${APPS_EXPECTED} reference app(s) were enabled but NOT ONE"
        echo -e "        produced a binary — refusing to report this build as successful."
        echo -e "        Nothing would be testable in the resulting bundle."
        echo -e "        See the per-app errors above and ${LOG_DIR}/*_build_error.log"
        return 1
    fi
    if (( ${#FAILED_APPS[@]} > 0 )); then
        warn "Partial build: ${#FAILED_APPS[@]} app(s) failed, ${APPS_COPIED} binary(ies) staged."
        warn "Continuing (exit 0) so the apps that built are still uploaded."
    fi

    ok "Container build finished."
}
main "$@"
