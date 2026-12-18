#!/usr/bin/env bash
# Install the versioned BMI30 Agent carried by a cloud firmware archive.
# Device credentials stay local; they are never taken from another Raspberry.

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
PROJECT_ROOT="${BMI30_AGENT_PROJECT_ROOT:-$(cd -- "$SCRIPT_DIR/.." && pwd)}"
BACKUP_ROOT="${BMI30_AGENT_BACKUP_ROOT:-/var/backups/bmi30-agent}"
CHECK_ONLY=0
PACKAGE_ROOT=""
EXTRACT_DIR=""

log() {
    printf '[BMI30 Agent] %s\n' "$*"
}

warn() {
    printf '[BMI30 Agent][WARN] %s\n' "$*" >&2
}

fail() {
    printf '[BMI30 Agent][ERROR] %s\n' "$*" >&2
    exit 1
}

cleanup() {
    if [[ -n "$EXTRACT_DIR" && -d "$EXTRACT_DIR" ]]; then
        rm -rf -- "$EXTRACT_DIR"
    fi
}

trap cleanup EXIT

usage() {
    cat <<'EOF'
Usage:
  sudo ./utilities/install_bmi30_agent_from_project.sh
  ./utilities/install_bmi30_agent_from_project.sh --check

Options:
  --check               Validate the bundled Agent without changing the system.
  --project-root PATH   Use another extracted project root (test/recovery only).
EOF
}

while (($#)); do
    case "$1" in
        --check)
            CHECK_ONLY=1
            shift
            ;;
        --project-root)
            [[ $# -ge 2 ]] || fail "После --project-root нужен путь"
            PROJECT_ROOT="$(cd -- "$2" && pwd)"
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            fail "Неизвестный параметр: $1"
            ;;
    esac
done

[[ -d "$PROJECT_ROOT" ]] || fail "Корень проекта не найден: $PROJECT_ROOT"
command -v python3 >/dev/null 2>&1 || fail "python3 не установлен"
command -v sha256sum >/dev/null 2>&1 || fail "sha256sum не установлен"

read_package_version() {
    local version_file="$PROJECT_ROOT/host/BMI30_Agent/VERSION"
    [[ -f "$version_file" ]] || return 1
    tr -d '\r\n[:space:]' < "$version_file"
}

validate_package_tree() {
    local root="$1"
    local version="$2"
    [[ -f "$root/SHA256SUMS.txt" ]] || return 1
    [[ -x "$root/install_bmi30_agent.sh" ]] || return 1
    (cd "$root" && echo "b0125dcf410a38c5ddff78c2f9084170ce6da0f8b75e5405368f8b632334cf31  install_bmi30_agent.sh" | sha256sum -c --status) || return 1
    [[ -f "$root/src/bmi30_agent.py" ]] || return 1
    [[ -f "$root/systemd/bmi30-agent.service" ]] || return 1
    [[ -f "$root/systemd/bmi30-tunnel.service" ]] || return 1
    (cd "$root" && sha256sum -c SHA256SUMS.txt >/dev/null 2>&1) || return 1
    grep -Fqx "AGENT_VERSION = \"$version\"" "$root/src/bmi30_agent.py" || return 1
    grep -Fqx "PACKAGE_VERSION=\"$version\"" "$root/install_bmi30_agent.sh" || return 1
    grep -Eq '^ReadWritePaths=.*(^|[[:space:]])/var/backups/bmi30-agent([[:space:]]|$)' \
        "$root/systemd/bmi30-agent.service" || return 1
}

extract_package_archive() {
    local archive="$1"
    EXTRACT_DIR="$(mktemp -d /tmp/bmi30-agent-cloud.XXXXXXXX)"
    python3 - "$archive" "$EXTRACT_DIR" <<'PY'
from pathlib import Path, PurePosixPath
import stat
import sys
import zipfile

archive = Path(sys.argv[1])
destination = Path(sys.argv[2])
with zipfile.ZipFile(archive) as handle:
    for item in handle.infolist():
        member = PurePosixPath(item.filename)
        if member.is_absolute() or ".." in member.parts:
            raise SystemExit(f"unsafe archive member: {item.filename}")
        if not member.parts or member.parts[0] != "BMI30_Agent":
            raise SystemExit(f"unexpected archive root: {item.filename}")
        mode = item.external_attr >> 16
        if stat.S_ISLNK(mode):
            raise SystemExit(f"symlink is not permitted in package: {item.filename}")
    handle.extractall(destination)
    for item in handle.infolist():
        mode = (item.external_attr >> 16) & 0o777
        target = destination / PurePosixPath(item.filename)
        if mode and target.exists():
            target.chmod(mode)
PY
    PACKAGE_ROOT="$EXTRACT_DIR/BMI30_Agent"
}

PACKAGE_VERSION="$(read_package_version || true)"
[[ "$PACKAGE_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] \
    || fail "Некорректная версия Agent в проекте: ${PACKAGE_VERSION:-<empty>}"

EXPANDED_PACKAGE="$PROJECT_ROOT/host/BMI30_Agent"
PACKAGE_ARCHIVE="$PROJECT_ROOT/host/BMI30_Agent_${PACKAGE_VERSION}.zip"
if validate_package_tree "$EXPANDED_PACKAGE" "$PACKAGE_VERSION"; then
    PACKAGE_ROOT="$EXPANDED_PACKAGE"
elif [[ -f "$PACKAGE_ARCHIVE" ]]; then
    warn "Развёрнутый package неполон; использую целостный ZIP для совместимости со старым updater"
    extract_package_archive "$PACKAGE_ARCHIVE"
    validate_package_tree "$PACKAGE_ROOT" "$PACKAGE_VERSION" \
        || fail "Проверка SHA-256 пакета из ZIP не прошла: $PACKAGE_ARCHIVE"
else
    fail "Проверенный пакет BMI30 Agent $PACKAGE_VERSION не найден"
fi

log "Пакет BMI30 Agent $PACKAGE_VERSION проверен: $PACKAGE_ROOT"
if (( CHECK_ONLY == 1 )); then
    exit 0
fi

(( EUID == 0 )) || fail "Установка Agent должна выполняться через sudo/root"
bash "$PACKAGE_ROOT/install_bmi30_agent.sh"
