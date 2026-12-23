#!/usr/bin/env bash
# Run the hardware scripts that don't depend on board-specific behavior against
# grblHAL/Simulator instead of the Pico - real grblHAL core, no board needed.
#
#     scripts/simulator_suite.sh <path-to-grblHAL_sim> [script ...]
#
# Linux/macOS (the simulator's telnet mode also builds on Windows, but this runner
# is bash). CI runs it on every push/PR - see .github/workflows/test.yml. Each
# script gets a fresh simulator on its own port, started from a copy of one seeded
# settings file (see below):
#   - grblHAL_sim ignores SIGTERM (its handler only closes the EEPROM file), so it
#     is killed with -9;
#   - a separate port per script avoids a new instance failing to bind while the
#     previous one's port is still in use - which otherwise fails silently, leaving
#     the next script talking to a stale simulator.
# `-n` is required: without it every response line gets a '#' prefix and GrblLink
# never sees its `ok`. `-t 0` runs as fast as possible - except the scripts that need
# motion to take real time, which run at `-t 1`: limits_test (samples a rapid's speed
# while it runs; and at `-t 0` this simulator sometimes goes Idle a few steps short of the
# target, see PLAN.md item 31), program_test (its cancel_job check
# needs a dwell-padded job still running when the cancel arrives),
# startup_while_moving_test (needs the controller still in Run when the server starts)
# late_reply_test (its dwells have to outlast a cancel, a reset and a timeout), and stop_test
# and device_connect_test (stop a dwell or a program that is still running).
# device_connect_test also needs the device-connect extra and Arm's agent tools; see its header.
# startup_while_moving_test was left out of the default list at first: upstream
# grblHAL/Simulator silently drops ~1.6% of `?` status requests during motion (its
# "atomic" flag helpers weren't atomic across its two threads), which failed it 4 of
# 14 runs. Fixed in the DavidLDawes/Simulator fork that CI builds - see PLAN.md item 21.
# Against an unfixed upstream build, expect it to fail intermittently.
#
# Not covered here, still Pico-only: reconnect_test.py and native_autoreport_test.py
# (the simulator has no hal.reboot - $REBOOT answers error:3 and never drops the
# connection), $PINS/aux ports, and real timing. See PLAN.md item 19.

set -u

SIM="${1:?usage: $0 <path-to-grblHAL_sim> [script ...]}"
shift
SIM="$(cd "$(dirname "$SIM")" && pwd)/$(basename "$SIM")"
SCRIPTS=("$@")
if [ ${#SCRIPTS[@]} -eq 0 ]; then
    SCRIPTS=(smoke_test ownership_test subscribe_test program_test confirm_test limits_test startup_while_moving_test late_reply_test stop_test device_connect_test)
fi

HERE="$(cd "$(dirname "$0")" && pwd)"
PYTHON="${PYTHON:-python}"
PORT=5000
FAILED=()

# start_sim <workdir> <port> <time-factor>: sets SIM_PID; returns non-zero if the
# simulator never starts listening.
start_sim() {
    (cd "$1" && exec "$SIM" -p "$2" -n -t "$3" -e "$1/EEPROM.DAT" \
        -s /dev/null -b /dev/null >"$1/sim.log" 2>&1) &
    SIM_PID=$!
    for _ in $(seq 1 50); do
        if "$PYTHON" -c "import socket; socket.create_connection(('127.0.0.1', $2), 0.2).close()" 2>/dev/null; then
            return 0
        fi
        sleep 0.1
    done
    return 1
}

stop_sim() {
    # If the simulator already exited on its own, say so and how - a mid-run crash
    # otherwise just looks like our link seeing "Disconnected".
    if ! kill -0 "$SIM_PID" 2>/dev/null; then
        wait "$SIM_PID" 2>/dev/null
        echo "NOTE: simulator had already exited on its own (exit code $?) before the script finished"
        return
    fi
    kill -9 "$SIM_PID" 2>/dev/null
    wait "$SIM_PID" 2>/dev/null
}

# Seed one valid settings file up front and give every script a copy. A simulator
# started on a blank settings file restores defaults byte by byte on first boot; in
# real-time mode (-t 1) the server's startup `$$` was consistently rejected with
# error:7 (Status_SettingReadFail) when it wasn't the first simulator started in the
# run. Starting every instance from an already-valid file avoids first boot entirely.
SEED="$(mktemp -d)"
if ! start_sim "$SEED" "$PORT" 0; then
    echo "simulator never started listening (seeding run):"
    cat "$SEED/sim.log"
    exit 1
fi
"$PYTHON" - "$PORT" <<'EOF'
import serial, sys, time
link = serial.serial_for_url(f"socket://127.0.0.1:{sys.argv[1]}", timeout=0.2)
link.write(b"$$\n")
seen, deadline = b"", time.monotonic() + 10
while b"ok\r\n" not in seen and time.monotonic() < deadline:
    seen += link.read(4096)
sys.exit(0 if b"ok\r\n" in seen else "seeding: no ok to $$")
EOF
seed_rc=$?
stop_sim
if [ "$seed_rc" -ne 0 ]; then
    echo "could not seed a settings file"
    exit 1
fi

for name in "${SCRIPTS[@]}"; do
    PORT=$((PORT + 1))
    TIME_FACTOR=0
    case "$name" in limits_test|program_test|startup_while_moving_test|late_reply_test|stop_test|device_connect_test) TIME_FACTOR=1 ;; esac
    WORK="$(mktemp -d)"
    cp "$SEED/EEPROM.DAT" "$WORK/EEPROM.DAT"
    ready=0
    start_sim "$WORK" "$PORT" "$TIME_FACTOR" && ready=1

    echo "::group::$name (port $PORT)"
    if [ "$ready" -ne 1 ]; then
        echo "simulator never started listening on port $PORT:"
        cat "$WORK/sim.log"
        rc=1
    else
        timeout 180 "$PYTHON" "$HERE/$name.py" "socket://127.0.0.1:$PORT"
        rc=$?
    fi
    echo "::endgroup::"

    stop_sim
    rm -rf "$WORK"

    if [ "$rc" -eq 0 ]; then
        echo "PASS  $name"
    else
        echo "FAIL  $name (exit $rc)"
        FAILED+=("$name")
    fi
done

rm -rf "$SEED"

if [ ${#FAILED[@]} -ne 0 ]; then
    echo "simulator suite failed: ${FAILED[*]}"
    exit 1
fi
echo "simulator suite passed: ${SCRIPTS[*]}"
