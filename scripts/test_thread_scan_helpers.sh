#!/usr/bin/env bash
# Tests for scripts/lib/thread_scan_helpers.sh (bd sat-ax0).
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/thread_scan_helpers.sh
source "$SCRIPT_DIR/lib/thread_scan_helpers.sh"

WORKDIR="$(mktemp -d)"
trap 'rm -rf "$WORKDIR"' EXIT
STATE="$WORKDIR/.last-full-thread-sweep"
FAILED=0

assert_eq() {
    local name="$1" expected="$2" actual="$3"
    if [[ "$expected" == "$actual" ]]; then
        echo "PASS: $name"
    else
        echo "FAIL: $name (expected '$expected', got '$actual')" >&2
        FAILED=1
    fi
}

assert_eq "missing state file -> full" full "$(thread_scan_mode "$STATE" 2026-12-05)"

thread_scan_record "$STATE" 2026-12-05
assert_eq "record writes the date" 2026-12-05 "$(cat "$STATE")"
assert_eq "same day -> recent" recent "$(thread_scan_mode "$STATE" 2026-12-05)"
assert_eq "29 days later -> recent" recent "$(thread_scan_mode "$STATE" 2027-01-03)"
assert_eq "30 days later -> full" full "$(thread_scan_mode "$STATE" 2027-01-04)"
assert_eq "long overdue -> full" full "$(thread_scan_mode "$STATE" 2027-06-01)"

echo "garbage" > "$STATE"
assert_eq "unparseable state -> full" full "$(thread_scan_mode "$STATE" 2026-12-05)"
: > "$STATE"
assert_eq "empty state -> full" full "$(thread_scan_mode "$STATE" 2026-12-05)"

# Weekday must not matter (a manual Saturday run is not special).
thread_scan_record "$STATE" 2026-12-01
assert_eq "Saturday inside window -> recent" recent "$(thread_scan_mode "$STATE" 2026-12-05)"

if [[ "$FAILED" -eq 0 ]]; then
    echo "All thread-scan helper tests passed."
else
    echo "Some thread-scan helper tests FAILED." >&2
    exit 1
fi
