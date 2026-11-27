#!/bin/bash
# Test of "dashboard.sh start --new" and of what it needs in fresh.sh, with stand-ins: no VM, no chain, nothing real is
# started, stopped or erased. bash 3.2 compatible.   ./experiments/demo/test_dashboard.sh
# The scripts are copied into a temporary folder. There ssh, rsync, VMware, caffeinate, curl and so on are small
# programs that only write down how they were called; the pid files and the "type yes" answer are files in that folder.
# It shows the order of the calls and what happens after a failure, NOT that the commands work on a real VM.
set -u
SRC=$(cd "$(dirname "$0")" && pwd)
T=$(mktemp -d "${TMPDIR:-/tmp}/test-dashboard.XXXXXX")
DEMO=$T/repo/experiments/demo
export T PORT=18088 CHAIN_HOST=testvm VMRUN=$T/bin/vmrun VMX=$T/vmx
FAILS=0; LISTENER=""
cleanup() {
  [ -n "$LISTENER" ] && kill "$LISTENER" 2> /dev/null
  [ -f "$T/caffeinate.pid" ] && kill "$(cat "$T/caffeinate.pid")" 2> /dev/null
  rm -rf "$T"
}
trap cleanup EXIT
mkdir -p "$T/bin" "$DEMO" "$T/repo/scripts" "$T/repo/experiments/pipeline"
cp "$SRC/../../scripts/config.sh" "$T/repo/scripts/"
cp "$SRC/host.sh" "$DEMO/"
sed -e "s#=/tmp/\(dashboard\)-caffeinate.pid#=$T/caffeinate.pid#" \
    -e "s#=/tmp/sites-tunnel.pid#=$T/sites-tunnel.pid#" -e "s#=/tmp/demo-tunnel.pid#=$T/demo-tunnel.pid#" \
    -e "s#< /dev/tty#< $T/answer#" "$SRC/dashboard.sh" > "$DEMO/dashboard.sh"
chmod +x "$DEMO/dashboard.sh"
# never go on with a copy that could still touch the pid files of a dashboard that really runs
if grep -q '^[A-Z_]*_PID=/tmp/' "$DEMO/dashboard.sh"; then echo "a pid file of dashboard.sh was not redirected"; exit 1; fi

# stub PATH BODY: a stand-in program
stub() { printf '#!/bin/bash\n%s\n' "$2" > "$1"; chmod +x "$1"; }
# The VM: the files in $T decide what it answers. Every command is written to $T/calls.
stub "$T/bin/ssh" 'while [ $# -gt 0 ] && [ "$1" != testvm ]; do shift; done
shift; cmd="$*"                     # everything after the host name is the command for the VM
echo "ssh $cmd" >> $T/calls
case "$cmd" in
  *"sudo -n date -u > "*) [ ! -f $T/no-sudo ];;
  *pgrep*) [ -f $T/run-sh-runs ];;
  "df -BG"*) echo 64;;
  *"date -u -s @"*) touch $T/clock-set;;
  "date "*) if [ -f $T/clock-set ]; then date +%s; else echo $(($(date +%s) - 10800)); fi;;
  *"remote.sh ctr"*) [ -f $T/no-chain ] || echo pool1;;
  *"remote.sh tip"*) n=$(($(cat $T/block 2> /dev/null || echo 0) + 1)); echo $n > $T/block; echo "$n 1 100";;
  *"remote.sh list | grep"*) echo 0;;
  *"test -f ~/fresh-unfinished"*) if [ -f $T/unfinished ]; then echo yes; else echo no; fi;;
  *registry.ref*) echo yes;;
  *"query tip"*) echo "{\"era\": \"Conway\", \"block\": 5}";;
  *"cat /tmp/p0n/gwA.addr") echo addr_test1aaa;;
  *"cat /tmp/p0n/gwB.addr") echo addr_test1bbb;;
  *"cat /tmp/p0n/"*) echo "ab#0";;
  *"pool_container 1") echo pool1;;
esac'
stub "$T/bin/rsync" 'echo rsync >> $T/calls'
stub "$T/bin/curl" 'exit 0'
stub "$T/bin/open" 'exit 0'
stub "$T/bin/pmset" 'echo AC Power'
stub "$T/bin/git" 'echo experiments/demo/host.sh'
stub "$T/bin/vmrun" 'echo "vmrun $*" >> $T/calls'
stub "$T/bin/caffeinate" 'while :; do sleep 1; done'
# fresh.sh and sites.sh for the dashboard tests: they fail when the file $T/fail<their argument> exists
for name in fresh sites; do
  stub "$DEMO/$name.sh" "echo \"$name \$*\" >> \$T/calls; [ ! -f \"\$T/fail\$1\" ]"
done
PATH=$T/bin:$PATH

# run SCRIPT [ARG...]: a fresh call log; sets OUT (what it printed) and RC (its exit code)
run() {
  local script=$1; shift
  : > "$T/calls"
  OUT=$("$DEMO/$script" "$@" 2>&1); RC=$?
}
# reset FILE...: forget the switches of the last case, set the given ones
reset() {
  rm -f "$T"/fail* "$T/no-chain" "$T/unfinished" "$T/no-sudo" "$T/run-sh-runs" "$T/clock-set"
  echo no > "$T/answer"
  local f; for f in "$@"; do touch "$T/$f"; done
}
check() {                     # check "what must be true" command...
  local what=$1; shift
  if "$@"; then echo "  PASS  $what"; else echo "  FAIL  $what"; FAILS=$((FAILS + 1)); fi
}
said() { printf '%s\n' "$OUT" | grep -q -- "$1"; }
called() { grep -q -- "$1" "$T/calls"; }
not_called() { ! called "$1"; }
# in_order REGEX...: the calls appear, each one after the one before
in_order() {
  local at=0 next pattern
  for pattern in "$@"; do
    next=$(awk -v from="$at" -v re="$pattern" 'NR > from && $0 ~ re { print NR; exit }' "$T/calls")
    [ -n "$next" ] || { echo "        not found (in this order): $pattern"; return 1; }
    at=$next
  done
}
# anything that stops or erases something (copying the code and looking are not meant)
CHANGES='^sites (stop|setup|start|tunnel)|^fresh --(yes|from)|stop-all|stop\.sh|ssh (rm|touch) '
untouched() { ! grep -E -q "$CHANGES" "$T/calls"; }

echo "dashboard.sh"
for command in stop status; do
  reset; run dashboard.sh $command --new
  check "--new with $command: refused with one line, nothing called" \
    test "$RC/$(printf '%s\n' "$OUT" | wc -l | tr -d ' ')/$(wc -c < "$T/calls" | tr -d ' ')" = 1/1/0
done
reset; run dashboard.sh start --new
check "--new answered 'no': says what is erased and stops" test $RC = 1
check "  ... names the records, keys, registry and the clock" said "keys (administrator"
check "  ... and the clock" said "clock of testvm is set from the Mac"
check "  ... after the checks, nothing stopped or erased" called '^fresh --check'
check "  ... nothing stopped or erased" untouched
reset fail--check; run dashboard.sh --new --yes
check "a check fails: stop, nothing stopped or erased" untouched
check "  ... says how to go on" said "nothing was stopped or erased.*start --new again"
reset
python3 -c 'import socket, sys, time
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", int(sys.argv[1]))); s.listen(5); time.sleep(60)' $PORT & LISTENER=$!
sleep 1
run dashboard.sh --new --yes
check "page port used by another program: stop, nothing stopped or erased" untouched
check "  ... says so" said "another program uses port $PORT"
kill $LISTENER; wait $LISTENER 2> /dev/null; LISTENER=""

reset; run dashboard.sh --new --yes
check "--new --yes succeeds" test $RC = 0
check "  ... order: check, stop, new chain, Kupo, setup, start" in_order '^fresh --check' '^sites stop' 'stop-all' \
  '^fresh --yes' 'kupo.sh start' '^sites setup' '^sites start'
check "  ... the living chain is not looked at first" not_called 'remote.sh tip'
check "  ... the last line is the measured clock difference (3 h behind here)" \
  sh -c 'printf "%s\n" "$1" | tail -1 | grep -q "differs from the Mac by -108[0-9][0-9] s.*start --new"' - "$OUT"
reset; echo yes > "$T/answer"; run dashboard.sh start --new
check "'yes' typed: builds" in_order '^fresh --check' '^fresh --yes' '^sites start'
reset fail--yes; run dashboard.sh --new --yes
check "the build fails: stops there" not_called '^sites setup'
check "  ... says to run start --new again" said "sites are stopped.*start --new again"
reset failsetup; run dashboard.sh --new --yes
check "setup fails after the build: says to run again WITHOUT --new" said "setting up.*dashboard.sh again"

reset; run dashboard.sh
check "start, living chain: succeeds" test $RC = 0
check "  ... nothing built, no site stopped" not_called '^fresh\|^sites stop'
reset unfinished; run dashboard.sh
check "start, living but half-built chain: finished from step 8, no new chain" \
  in_order '^sites stop' '^fresh --from 8 --yes' '^sites setup' '^sites start'
check "  ... and nothing else of fresh.sh" not_called '^fresh --yes\|^fresh --check'
reset unfinished fail--from; run dashboard.sh
check "finishing fails: stops, says what to run" said "finishing the chain failed.*dashboard.sh again"
reset no-chain; run dashboard.sh
check "start, no chain, answered 'no': checks, asks" in_order '^fresh --check'
check "  ... says why, and that nothing was erased" said "no new chain was built; nothing was stopped or erased"
check "  ... nothing stopped or erased" untouched

echo "fresh.sh (the real one; demo.sh of step 10 is a stand-in)"
cp "$SRC/fresh.sh" "$DEMO/"
stub "$DEMO/demo.sh" 'echo "demo $*" >> $T/calls; [ ! -f $T/fail--step ]'
reset; run fresh.sh --check
check "--check passes and asks for sudo (clock, iptables)" test $RC = 0
check "  ... both sudo checks" in_order 'sudo -n date' 'sudo -n iptables'
check "  ... changes nothing" not_called "rsync\|stop.sh\|ssh touch\|ssh rm\|date -u -s\|run.sh >"
reset no-sudo; run fresh.sh --yes
check "no sudo for the clock: says so" said "STOP: sudo on testvm asks for a password"
check "  ... stops before the old chain" not_called 'stop.sh\|ssh touch\|ssh rm'
reset run-sh-runs; run fresh.sh --yes
check "run.sh still running: says so" said "STOP: run.sh is still running"
check "  ... stops before the old chain" not_called 'stop.sh\|ssh touch\|ssh rm'
reset; run fresh.sh --yes
check "a whole new chain succeeds" test $RC = 0
check "  ... order: note, stop, waiting readings, clock, run.sh, funding, preflight, note removed" in_order \
  'sudo -n date -u >' 'ssh touch ~/fresh-unfinished' 'stop.sh' 'rm -f /tmp/sites-logs/queue-' 'date -u -s @' \
  'PV=9 ./run.sh' 'p1-fund.sh' '^demo --step 0' 'rm -f ~/fresh-unfinished'
reset fail--step; run fresh.sh --yes
check "step 10 fails: says how to resume" said "resume with: .*fresh.sh --from 10"
check "  ... the note stays" not_called 'rm -f ~/fresh-unfinished'
check "the pattern for a running run.sh matches such a process, not fresh.sh" sh -c \
  'echo "/bin/bash ./run.sh" | grep -q "^[^ ]*bash [^ ]*/run[.]sh$" &&
   ! echo "/bin/bash /x/fresh.sh" | grep -q "^[^ ]*bash [^ ]*/run[.]sh$"'

echo
if [ $FAILS = 0 ]; then echo "all PASS"; else echo "$FAILS FAILED"; exit 1; fi
