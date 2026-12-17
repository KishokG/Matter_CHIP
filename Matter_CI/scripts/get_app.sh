#!/usr/bin/env bash
# =============================================================================
# get_app.sh: download ONE Matter app from the CI builds (no login needed)
# =============================================================================
#   ./get_app.sh --list                      builds and apps available
#   ./get_app.sh chip-lock-app               from the latest build
#   ./get_app.sh chip-lock-app 412ab5fba     from a specific build (SDK commit)
#
# Part of the name is enough if only one app matches (e.g. "lock").
#
# Without saving the script first:
#   curl -fsSL https://raw.githubusercontent.com/KishokG/Matter_CHIP/main/Matter_CI/scripts/get_app.sh | bash -s -- chip-lock-app
#
# The app is saved in the current folder, ready to run on an ARM64 Raspberry Pi.
# Only the newest few builds are kept on Google Drive.
#
# How it finds the files: LATEST.txt (fixed Drive ID) has an "Apps index" line
# → APPS_INDEX.tsv lists every app file. Both are written by upload_artifacts.py.
# =============================================================================
set -euo pipefail

# Drive ID of LATEST.txt. It is updated in place, so the ID stays the same. If the
# file is ever deleted from Drive, put the new file's ID here.
LATEST_ID="${MATTER_LATEST_ID:-1kJF6j1n-D2hyf1a0JqrJXHAtnAprs1LD}"
DRIVE_URL="${MATTER_DRIVE_URL:-https://drive.usercontent.google.com/download?export=download&confirm=t&id=}"

die() { echo "❌ $*" >&2; exit 1; }

usage() {
    cat <<'EOF'
Download one Matter app from the CI builds.

  get_app.sh --list                 show the builds and apps available
  get_app.sh <app>                  download from the latest build
  get_app.sh <app> <commit>         download from a specific build

Example: get_app.sh chip-lock-app 412ab5fba
EOF
}

fetch() { curl -fsSL --retry 3 --connect-timeout 20 "${DRIVE_URL}$1"; }

md5_of() {
    if command -v md5sum >/dev/null; then md5sum "$1" | cut -d' ' -f1
    elif command -v md5 >/dev/null; then md5 -q "$1"      # macOS
    fi
}

load_index() {
    local latest index_id
    latest="$(fetch "${LATEST_ID}")" \
        || die "Could not reach the builds on Google Drive. Check the internet connection."
    index_id="$(sed -n 's/^Apps index : *\([A-Za-z0-9_-]*\).*/\1/p' <<<"${latest}")"
    [[ -n "${index_id}" ]] \
        || die "The latest build has no single-app files. Use the full bundle from the build email."
    INDEX="$(fetch "${index_id}")" || die "Could not download the app list from Google Drive."
    [[ -n "${INDEX}" ]] || die "No single-app files are available right now."
}

# Index columns: commit branch date app file-id size md5 (newest build first)
list_builds() {
    awk -F'\t' '
        { key = $1 FS $2 }
        key != last { printf "%s%s  (%s, %s)%s\n", (NR > 1 ? "\n" : ""), $1, $2, $3,
                             (NR == 1 ? "  ← latest" : ""); last = key }
        { printf "    %-40s %6.1f MB\n", $4, $6 / 1048576 }' <<<"${INDEX}"
}

# Says why if the app can't run here (returns 1). The download is still fine.
check_runs_here() {
    local file="$1" missing
    if [[ "$(uname -s)" != "Linux" || "$(uname -m)" != "aarch64" ]]; then
        echo "⚠️  This machine is $(uname -s) $(uname -m). The app only runs on 64-bit ARM Linux"
        echo "   (Raspberry Pi). Copy it there."
        return 1
    fi
    missing="$( (ldd "${file}" 2>&1 || true) | grep 'not found' | sort -u || true)"
    [[ -n "${missing}" ]] || return 0
    echo "⚠️  The app needs libraries this machine doesn't have:"
    sed 's/^[[:space:]]*/     /' <<<"${missing}"
    if grep -q 'GLIBC' <<<"${missing}"; then
        echo "   A missing GLIBC version means this OS is too old for the app (use Ubuntu 24.04)."
    fi
    echo "   To find the package for a library:  sudo apt install apt-file && sudo apt-file update"
    echo "                                       apt-file search <library name>"
    return 1
}

main() {
    case "${1:-}" in
        -h|--help) usage; return 0 ;;
        "")        usage; exit 1 ;;
    esac
    command -v curl >/dev/null || die "curl is not installed (sudo apt install curl)."
    load_index

    if [[ "$1" == "--list" || "$1" == "-l" ]]; then
        list_builds
        return 0
    fi
    [[ "$1" != -* ]] || { usage; exit 1; }

    local app="$1" commit="${2:-}" build rows match count
    # Choose the build: the given commit (short or full), or the newest.
    build="$(awk -F'\t' -v c="${commit}" '
        c == "" || index($1, c) == 1 || index(c, $1) == 1 { print $1 FS $2 FS $3; exit }' <<<"${INDEX}")"
    if [[ -z "${build}" ]]; then
        echo "❌ No build found for commit '${commit}'. Available builds:" >&2
        awk -F'\t' '!seen[$1 FS $2]++ { print "     " $1 "  (" $2 ", " $3 ")" }' <<<"${INDEX}" >&2
        exit 1
    fi
    rows="$(awk -F'\t' -v b="${build}" '($1 FS $2 FS $3) == b' <<<"${INDEX}")"

    # Exact name first, then part of a name.
    match="$(awk -F'\t' -v a="${app}" '$4 == a' <<<"${rows}")"
    [[ -n "${match}" ]] || match="$(awk -F'\t' -v a="${app}" 'index($4, a)' <<<"${rows}")"
    count="$(grep -c . <<<"${match}" || true)"
    if [[ "${count}" -ne 1 ]]; then
        if [[ "${count}" -eq 0 ]]; then
            echo "❌ '${app}' is not in build ${build%%$'\t'*}. Apps in this build:" >&2
            match="${rows}"
        else
            echo "❌ '${app}' matches more than one app. Use the full name:" >&2
        fi
        cut -f4 <<<"${match}" | sed 's/^/     /' >&2
        exit 1
    fi

    local sha branch date name id size md5
    IFS=$'\t' read -r sha branch date name id size md5 <<<"${match}"
    echo "Downloading ${name} from build ${sha} (${branch}, ${date})"

    # Download next to the target, then rename: a failed download never replaces
    # a good file, and a copy that is currently running can be replaced.
    TMP_FILE="$(mktemp "./.${name}.XXXXXX")" || die "Cannot write to this folder: ${PWD}"
    trap 'rm -f "${TMP_FILE}"' EXIT
    curl -fL --retry 3 --connect-timeout 20 --progress-bar -o "${TMP_FILE}" "${DRIVE_URL}${id}" \
        || die "Download failed. Please try again."
    local got
    got="$(md5_of "${TMP_FILE}")"
    if [[ "${md5}" != "-" && -n "${got}" && "${got}" != "${md5}" ]]; then
        die "The downloaded file is damaged (checksum mismatch). Please try again."
    fi
    chmod 755 "${TMP_FILE}"
    mv -f "${TMP_FILE}" "./${name}"

    echo "✅ Saved ./${name}"
    if check_runs_here "./${name}"; then
        echo "   Run it with:  ./${name}"
    fi
    if [[ "${name}" != "chip-tool" ]]; then
        echo "   For test scripts, use connectedhomeip at the same commit:  git checkout ${sha}"
    fi
}

# Called on the last line so a half-downloaded script never runs partially.
main "$@"
