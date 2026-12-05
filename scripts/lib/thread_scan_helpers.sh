# Sourced helper: when the nightly backup should run a full thread sweep
# (bd sat-ax0). State is one file holding the YYYY-MM-DD of the last
# successful full sweep, so a missed or failed sweep is retried on the next
# scheduled run and a manual run never triggers one by accident.

# Days between full sweeps.
THREAD_SWEEP_INTERVAL_DAYS=30

# thread_scan_mode <state_file> [today=YYYY-MM-DD] -> echoes "full" if the
# state file is missing, unparseable, or >= THREAD_SWEEP_INTERVAL_DAYS old;
# else "recent".
thread_scan_mode() {
    local state_file="$1" today="${2:-$(date +%F)}" last last_s today_s
    last="$(head -n1 "$state_file" 2>/dev/null)"
    if ! last_s="$(date -d "$last" +%s 2>/dev/null)" || [[ ! "$last" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then
        echo full
        return 0
    fi
    today_s="$(date -d "$today" +%s)"
    if (( (today_s - last_s) / 86400 >= THREAD_SWEEP_INTERVAL_DAYS )); then
        echo full
    else
        echo recent
    fi
}

# thread_scan_record <state_file> [today=YYYY-MM-DD] -> stamp a completed
# full sweep. Call only after a successful full run.
thread_scan_record() {
    local state_file="$1" today="${2:-$(date +%F)}"
    echo "$today" > "$state_file"
}
