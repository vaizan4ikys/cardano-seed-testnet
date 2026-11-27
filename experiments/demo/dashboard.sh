#!/bin/bash
# One command for the presentation dashboard. Run it on the MAC. bash 3.2 compatible.
#
#   ./experiments/demo/dashboard.sh            the same as: start
#   ./experiments/demo/dashboard.sh start      keep the Mac awake, start the VM if needed, copy the code to it, reuse the
#                                              running chain (or build a new one, after asking), start the four sites,
#                                              open the page in the browser. Running it twice is harmless.
#                                              A gateway wallet that runs low is topped up (also while the sites run).
#   ./experiments/demo/dashboard.sh stop       stop the sites, close the ssh tunnel, let the Mac sleep again.
#                                              The chain and the VM keep running.
#   ./experiments/demo/dashboard.sh status     the VM, the chain, the sites, the page and the keep-awake; changes nothing
#   ./experiments/demo/dashboard.sh start --new    (or only: --new)
#                                              build a new chain EVEN IF the running one is alive, then go on like start.
#                                              It asks first: the old test records (the chain, its keys and registry) are
#                                              erased, and the VM clock is set from the Mac. Only a new chain sets that
#                                              clock again (it falls behind while the Mac sleeps).
#                                              BEFORE THE PRESENTATION: run it at least 30 minutes ahead, and rehearse a
#                                              few days early.
#   --yes                                      start: build a new chain without asking (with --new, or when one is needed)
#
# Before a new chain stops or erases anything, it is checked that it can be built (fresh.sh --check, and the page port
# on the Mac). If a build stops half way, run start again: it asks to build another chain, or finishes the one that is
# there. The last line of start is the measured difference between the VM clock and the Mac clock.
#
# It only decides what is needed; the work is done by fresh.sh (new chain) and sites.sh (the four sites and the tunnel).
# Settings (environment): VMX and VMRUN (the virtual machine and VMware's tool), CHAIN_HOST (ssh name of the VM, default
# seedvm), PORT (page port, default 8088).
#
# TESTED on 26 November 2026 from the Mac against seedvm, on a chain that was already running: start (three times,
# also after a stop), status and stop worked; 4 sites and 26 live sensors on the page.
# NOT run on the real VM: starting the VM (it was already on), building a new chain through this command (with or
# without --new), finishing a half-built chain and the clock line. Those paths and the failure messages were only tried
# with stand-ins (for ssh, rsync, VMware, fresh.sh and sites.sh: test_dashboard.sh).
set -u
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
HERE=$ROOT/experiments/demo
. "$ROOT/scripts/config.sh"     # REPO, P0_DIR, PAGE_PORT (lab settings)

# ======================================================================================================
# Settings
# ======================================================================================================
VMX=${VMX:-$HOME/Virtual Machines.localized/fourth.vmwarevm/fourth.vmx}   # the virtual machine that holds the chain
VMRUN=${VMRUN:-/Applications/VMware Fusion.app/Contents/Public/vmrun}     # VMware's command line tool
PORT=${PORT:-$PAGE_PORT}
URL=http://127.0.0.1:$PORT
MAGIC=${MAGIC:-42}                  # network magic of the chain
VM_WAIT=180; VM_POLL=5              # after starting the VM: wait up to 180 s for ssh
DOCKER_WAIT=60; DOCKER_POLL=3       # a VM that just started needs a moment until docker answers
BLOCK_WAIT=60; BLOCK_POLL=3         # no new block for 60 s = the chain stands still (a block comes about every 5 s)
PAGE_WAIT=20                        # seconds to wait for the page after the ssh tunnel was opened
AWAKE_PID=/tmp/dashboard-caffeinate.pid
SITES_TUNNEL_PID=/tmp/sites-tunnel.pid # the ssh tunnel to the page (see sites.sh)
DEMO_TUNNEL_PID=/tmp/demo-tunnel.pid   # the ssh tunnel of the leader demo (demo.sh); it uses the same port
SITES_LOGDIR=/tmp/sites-logs        # on the VM: pid file and logs of the sites (see sites.sh)
DEMO_LOGDIR=/tmp/demo-logs          # on the VM: the same for the leader demo
SITE_PROCESSES=9                    # page server + 4 gateways + 4 groups of sensors
ALL_ENROLLED="SITES C=enrolled D=enrolled E=enrolled F=enrolled"     # last line of "p1-sites.sh <magic> list"
SSHO="-o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15"   # BatchMode: never ask for a password

COMMAND=start; YES=0; NEW=0
for arg in "$@"; do
  case "$arg" in
    start|stop|status) COMMAND=$arg;;
    --new) NEW=1;;
    --yes) YES=1;;
    -h|--help) sed -n '2,/^set -u$/p' "$0" | sed '$d'; exit 0;;
    *) echo "unknown argument $arg (try --help)"; exit 1;;
  esac
done

. "$HERE/host.sh"       # CHAIN_HOST, LOCAL, UNFINISHED_MARK, vm()
export CHAIN_HOST

say() { printf '%s\n' "$*"; }
step() { printf '\n######## %s\n' "$*"; }
# die TEXT: one plain line that says what is wrong and what to do
die() { say "STOP: $*"; exit 1; }
AGAIN="then run ./experiments/demo/dashboard.sh again"
AGAIN_START=$AGAIN        # AGAIN goes back to this once the new chain is there
[ $NEW = 0 ] || [ $COMMAND = start ] || die "--new works only with start (it builds a new chain); nothing was done."
[ $NEW = 0 ] || AGAIN="then run ./experiments/demo/dashboard.sh start --new again"

# ======================================================================================================
# The Mac: keep it awake (a sleeping Mac stops the VM, and a chain that stood still too long is dead)
# ======================================================================================================
# awake_pid: the pid of our caffeinate; fails when it does not run (also when the pid now belongs to another program)
awake_pid() {
  local pid
  pid=$(cat "$AWAKE_PID" 2> /dev/null) || return 1
  ps -p "$pid" -o command= 2> /dev/null | grep -q 'caffeinate -ims' && echo "$pid"
}

keep_awake() {
  if ! awake_pid > /dev/null; then
    nohup caffeinate -ims > /dev/null 2>&1 < /dev/null &
    echo $! > "$AWAKE_PID"
    sleep 1
    awake_pid > /dev/null || die "the Mac cannot be kept awake (caffeinate did not start); try 'caffeinate -ims' by hand."
  fi
  say "  the Mac stays awake until: ./experiments/demo/dashboard.sh stop"
  if pmset -g batt | grep -q "Battery Power"; then
    say "  WARNING: the Mac runs on battery. Plug in the charger and keep the lid open."
  fi
}

let_sleep() {
  local pid
  pid=$(awake_pid) && kill "$pid"
  rm -f "$AWAKE_PID"
}

# ======================================================================================================
# The VM and the code on it
# ======================================================================================================
vm_answers() { vm true > /dev/null 2>&1; }

ensure_vm() {
  local end
  if vm_answers; then say "  $CHAIN_HOST answers"; return 0; fi
  [ -x "$VMRUN" ] && [ -f "$VMX" ] \
    || die "$CHAIN_HOST does not answer, and vmrun or the VM file was not found; start the VM in VMware Fusion, $AGAIN."
  say "  $CHAIN_HOST does not answer: starting the VM without a window (up to $VM_WAIT s) ..."
  "$VMRUN" start "$VMX" nogui > /dev/null 2>&1 \
    || die "VMware could not start the VM; start it by hand in VMware Fusion, $AGAIN."
  end=$((SECONDS + VM_WAIT))
  while [ $SECONDS -lt $end ]; do
    sleep $VM_POLL
    vm_answers && { say "  $CHAIN_HOST answers"; return 0; }
  done
  die "$CHAIN_HOST did not answer over ssh within $VM_WAIT s; look at the VM in VMware Fusion, $AGAIN."
}

# The files to copy: everything git tracks, except
#   - results folders (measurements; the copies on the VM stay as they are)
#   - gateways.json (wallet addresses of the running chain; fresh.sh writes it)
code_files() {
  local file
  git -C "$ROOT" ls-files \
    | grep -v -E '(^|/)results[^/]*/|^experiments/pipeline/gateways\.json$' \
    | while IFS= read -r file; do
        if [ -f "$ROOT/$file" ]; then printf '%s\n' "$file"; fi     # a file deleted on the Mac is left out
      done
}

# Copy the code to the VM. There is no --delete: nothing on the VM is removed.
copy_code() {
  local files output
  files=$(code_files)
  [ -n "$files" ] || die "git lists no files in $ROOT; run this from a git clone of the repository."
  output=$(printf '%s\n' "$files" | rsync -a --files-from=- -e "ssh $SSHO" "$ROOT/" "$CHAIN_HOST:$REPO/" 2>&1) \
    || die "copying the code to $CHAIN_HOST failed ($(printf '%s' "$output" | tail -1)); check its disk space, $AGAIN."
  say "  the code on $CHAIN_HOST is up to date"
}

# ======================================================================================================
# The chain
# ======================================================================================================
# remote LOGDIR ARG...: remote.sh, the process helper on the VM
remote() {
  local logdir=$1; shift
  vm "REMOTE_LOGDIR=$logdir MAGIC=$MAGIC bash $REPO/experiments/demo/remote.sh $*"
}

# find_container: sets CTR to the name of pool 1's container (empty when there is none); fails when ssh fails
find_container() {
  local output
  output=$(remote $SITES_LOGDIR ctr) || return 1
  CTR=$(printf '%s\n' "$output" | tail -1)
}

# tip_block: the newest block number (nothing when the node does not answer)
tip_block() {
  local block
  block=$(remote $SITES_LOGDIR tip | tail -1 | awk '{print $1}')
  case "$block" in ''|*[!0-9]*) ;; *) echo "$block";; esac
}

# new_block_arrives: wait up to BLOCK_WAIT s for the block number to grow. Sets BLOCK to the last number seen.
new_block_arrives() {
  local first="" now end=$((SECONDS + BLOCK_WAIT))
  BLOCK=""
  while [ $SECONDS -lt $end ]; do
    now=$(tip_block)
    if [ -n "$now" ]; then
      BLOCK=$now
      [ -n "$first" ] || first=$now
      [ "$now" -gt "$first" ] && return 0
    fi
    sleep $BLOCK_POLL
  done
  return 1
}

wait_for_docker() {
  local end=$((SECONDS + DOCKER_WAIT))
  while ! vm "docker info > /dev/null 2>&1"; do
    [ $SECONDS -lt $end ] \
      || die "docker does not answer on $CHAIN_HOST; on the VM run 'sudo systemctl start docker', $AGAIN."
    sleep $DOCKER_POLL
  done
}

# chain_usable: true = blocks arrive and the registry exists, so sites.sh can use this chain. False = PROBLEM says why.
# When it cannot look (ssh or docker fails) it stops the script: an error must never lead to erasing a chain.
chain_usable() {
  local registry
  find_container || die "lost the connection to $CHAIN_HOST (nothing was erased); check the VM, $AGAIN."
  if [ -z "$CTR" ]; then PROBLEM="No chain is running on $CHAIN_HOST"; return 1; fi
  say "  looking for a new block ..."
  if ! new_block_arrives; then
    vm_answers || die "lost the connection to $CHAIN_HOST (nothing was erased); check the VM, $AGAIN."
    PROBLEM="The chain on $CHAIN_HOST made no new block for $BLOCK_WAIT s"; return 1
  fi
  registry=$(vm "docker exec $CTR sh -c 'test -f $P0_DIR/registry.ref && echo yes || echo no'" | tail -1)
  case "$registry" in
    yes) return 0;;
    no) PROBLEM="The chain on $CHAIN_HOST runs, but it has no registry (the list of approved gateways)"; return 1;;
    *) die "could not look for the registry on $CHAIN_HOST (nothing was erased); $AGAIN.";;
  esac
}

# own_tunnel PIDFILE: true when the process of PIDFILE runs and is an ssh tunnel on the page port
own_tunnel() {
  local pid
  pid=$(cat "$1" 2> /dev/null) || return 1
  ps -p "$pid" -o command= 2> /dev/null | grep -q -- "-L $PORT:"
}

# check_new_chain: what can be checked before the old chain and its sites are touched; stops the script when it fails
check_new_chain() {
  say "  checking that a new chain can be built (nothing is stopped or erased yet) ..."
  "$HERE/fresh.sh" --check \
    || die "a new chain cannot be built now; nothing was stopped or erased. Read the STOP line above, fix it, $AGAIN."
  # another program on the page port would keep the new sites from starting
  if ! own_tunnel $SITES_TUNNEL_PID && ! own_tunnel $DEMO_TUNNEL_PID \
     && (exec 3<> /dev/tcp/127.0.0.1/$PORT) 2> /dev/null; then
    die "another program uses port $PORT on the Mac (lsof -i :$PORT); nothing was stopped or erased. Close it, $AGAIN."
  fi
}

confirm_new_chain() {
  local answer=""
  say "  $PROBLEM."
  say "  A new chain ERASES the old test records: the old chain with everything stored on it, its keys (administrator"
  say "  and gateway wallets) and its registry (the list of approved gateways). The sites are stopped first, and the"
  say "  clock of $CHAIN_HOST is set from the Mac clock. Building takes several minutes."
  [ $YES = 1 ] && return 0
  printf '  Type yes to build a new chain: '
  { read -r answer < /dev/tty; } 2> /dev/null || say            # no terminal: end the line, the answer stays empty
  [ "$answer" = yes ] \
    || die "no new chain was built; nothing was stopped or erased. To build one, $AGAIN and type yes (or add --yes)."
}

build_new_chain() {
  check_new_chain
  confirm_new_chain
  # processes of the old chain would make the checks of fresh.sh and sites.sh fail
  "$HERE/sites.sh" stop || die "the old sites could not be stopped; read the lines above, $AGAIN."
  remote $DEMO_LOGDIR stop-all || die "the old leader demo could not be stopped; check the VM, $AGAIN."
  "$HERE/fresh.sh" --yes \
    || die "building the new chain failed and the sites are stopped; read the STOP line above, fix it, $AGAIN."
  AGAIN=$AGAIN_START      # the new chain is there: a later failure must not lead to building yet another one
  find_container || die "lost the connection to $CHAIN_HOST; check the VM, $AGAIN."
}

# finish_build: a build that stopped in step 8, 9 or 10 of fresh.sh leaves a chain that looks usable (blocks and a
# registry) but is not complete. fresh.sh keeps a note on the VM until its last step has passed: while it is there,
# the last steps are run here. Nothing is erased.
finish_build() {
  local note
  note=$(vm "test -f $UNFINISHED_MARK && echo yes || echo no" | tail -1)
  case "$note" in
    no) return 0;;
    yes) ;;
    *) die "could not look at $CHAIN_HOST (nothing was erased); check the VM, $AGAIN.";;
  esac
  say "  the last build of this chain did not finish: finishing it (nothing is erased)"
  "$HERE/sites.sh" stop || die "the sites could not be stopped; read the lines above, $AGAIN."
  "$HERE/fresh.sh" --from 8 --yes \
    || die "finishing the chain failed; read the STOP line above, fix it, $AGAIN (--new builds another chain instead)."
}

ensure_chain() {
  wait_for_docker
  if [ $NEW = 1 ]; then
    PROBLEM="You asked for a new chain (--new)"
    build_new_chain
  elif chain_usable; then
    say "  the chain is alive (block $BLOCK): using it, no new chain is built"
    finish_build
  else
    build_new_chain
  fi
  # Kupo (the program that reads the chain for the page) is not restarted with the VM; "start" is safe to repeat
  vm "cd $REPO/experiments/pipeline && ./kupo.sh start" > /dev/null \
    || die "Kupo did not start; run 'cd $REPO/experiments/pipeline && ./kupo.sh start' on the VM to see why, $AGAIN."
}

# ======================================================================================================
# The sites and the page
# ======================================================================================================
# running_processes LOGDIR: how many processes of that pid file run on the VM
running_processes() {
  vm "REMOTE_LOGDIR=$1 bash $REPO/experiments/demo/remote.sh list | grep -c ' running'" | tail -1
}

# sites_healthy: all processes run, the page server answers, and the four wallets are on this chain's registry
sites_healthy() {
  local list
  [ "$(running_processes $SITES_LOGDIR)" = $SITE_PROCESSES ] || return 1
  vm "curl -sf -m 5 $URL/health > /dev/null" || return 1
  list=$(vm "docker exec -e P0_DIR=$P0_DIR $CTR bash /tmp/p0-scripts/p1-sites.sh $MAGIC list" | tail -1)
  [ "$list" = "$ALL_ENROLLED" ]
}

# close the leader demo's tunnel if it was left open (only called when the demo itself does not run)
close_old_demo_tunnel() {
  own_tunnel "$DEMO_TUNNEL_PID" && kill "$(cat "$DEMO_TUNNEL_PID")"
  rm -f "$DEMO_TUNNEL_PID"
}

ensure_sites() {
  if sites_healthy; then
    say "  the sites already run and are healthy: nothing to start"
    # running sites go on while their wallets are filled; a failure here must not keep the page closed
    "$HERE/sites.sh" topup \
      || say "  WARNING: the wallets were not checked; run './experiments/demo/sites.sh topup' (the page warns when one is low)."
    return 0
  fi
  [ "$(running_processes $DEMO_LOGDIR)" = 0 ] \
    || die "the leader demo is running; stop it with './experiments/demo/demo.sh --step 6', $AGAIN."
  close_old_demo_tunnel
  if [ "$(running_processes $SITES_LOGDIR)" != 0 ]; then
    say "  the sites run only partly: stopping them first"
    "$HERE/sites.sh" stop || die "the sites could not be stopped; read the lines above, $AGAIN."
  fi
  "$HERE/sites.sh" setup || die "setting up the four sites failed; read the FAIL line above, $AGAIN."
  "$HERE/sites.sh" start || die "the four sites did not start; read the FAIL line above, $AGAIN."
}

# page_answers: asked from the Mac, so it goes through the ssh tunnel
page_answers() { curl -sf -m 5 "$URL/health" > /dev/null 2>&1; }

ensure_tunnel() {
  local end=$((SECONDS + PAGE_WAIT))
  page_answers && return 0
  "$HERE/sites.sh" tunnel-stop          # a tunnel that no longer works is replaced
  "$HERE/sites.sh" tunnel
  while [ $SECONDS -lt $end ]; do
    sleep 1
    page_answers && return 0
  done
  die "the page does not answer at $URL (see /tmp/sites-tunnel.log); run './experiments/demo/dashboard.sh stop', $AGAIN."
}

# say_clock: one line with the difference between the VM clock and the Mac clock, measured now (to about 1 s)
say_clock() {
  local before vm_time after difference hint=""
  before=$(date +%s); vm_time=$(vm "date +%s" | tail -1); after=$(date +%s)
  case "$vm_time" in
    ''|*[!0-9]*) say "Clocks: the difference between the VM and the Mac could not be measured."; return 0;;
  esac
  difference=$((vm_time - (before + after) / 2))
  [ ${difference#-} -le 60 ] || hint=" Only a new chain sets the VM clock again (start --new)."
  say "Clocks: the VM differs from the Mac by $difference s (VM minus Mac, measured now).$hint"
}

# ======================================================================================================
# The three commands
# ======================================================================================================
cmd_start() {
  step "1. keep the Mac awake";            keep_awake
  step "2. the virtual machine";           ensure_vm
  step "3. the code on the VM";            copy_code
  step "4. the chain";                     ensure_chain
  step "5. the four sites and the page";   ensure_sites; ensure_tunnel
  open "$URL" || say "  could not open the browser: type the address yourself"
  say
  say "READY. The dashboard is at $URL"
  say "To stop it: ./experiments/demo/dashboard.sh stop"
  say_clock
}

cmd_stop() {
  local sites_stopped=0
  if vm_answers && "$HERE/sites.sh" stop; then sites_stopped=1; fi
  "$HERE/sites.sh" tunnel-stop
  let_sleep
  say
  say "The ssh tunnel is closed and the Mac may sleep again."
  [ $sites_stopped = 1 ] \
    || die "the sites were not stopped ($CHAIN_HOST did not answer or the stop failed); check the VM and run stop again."
  say "The sites are stopped. The chain and the VM keep running."
  say "Careful: the chain dies if the Mac sleeps for more than about 15 minutes."
}

status_chain() {
  if ! find_container || [ -z "$CTR" ]; then say "Chain:      not running"; return 0; fi
  if new_block_arrives; then
    say "Chain:      alive, block $BLOCK"
  else
    say "Chain:      STANDS STILL (block ${BLOCK:-unknown}, nothing new for $BLOCK_WAIT s)"
  fi
}

cmd_status() {
  local pid
  if pid=$(awake_pid); then say "Mac awake:  yes (caffeinate, pid $pid)"
  else say "Mac awake:  no (the Mac may sleep)"; fi
  if vm_answers; then
    say "VM:         $CHAIN_HOST answers"
    status_chain
    say "Sites:      $(running_processes $SITES_LOGDIR) of $SITE_PROCESSES processes run"
  else
    say "VM:         $CHAIN_HOST does not answer (so the chain and the sites are unknown)"
  fi
  if page_answers; then say "Page:       $URL answers"
  else say "Page:       $URL does not answer"; fi
}

[ $LOCAL = 0 ] || die "dashboard.sh is for the Mac; inside the VM use ./experiments/demo/sites.sh start."
case $COMMAND in
  start) cmd_start;;
  stop) cmd_stop;;
  status) cmd_status;;
esac
