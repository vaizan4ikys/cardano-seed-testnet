#!/bin/bash
# Presentation dashboard: four named sites (gateways C to F) with 26 live sensors in all (the solar plant has 8, the
# others 6), and the page server in front.
# It keeps running until you stop it. The leader demo (demo.sh, gateways GW01 / GW02) is separate: the two never run at
# the same time (each one refuses to start while the other one runs).
#
#   ./sites.sh setup     ONCE per chain (safe to repeat): copies the in-container scripts into pool 1's container, makes and
#                        funds the wallets C, D, E, F (p1-sites.sh; a wallet that runs low is topped up), puts them on the
#                        registry list (p1-enroll.sh) and writes experiments/pipeline/sites.json (id, name, region, sector,
#                        wallet address of each site)
#   ./sites.sh topup     money for the gateway wallets (A to F), also while the sites run: a wallet with less than 3,500
#                        ADA is filled to 5,000 ADA, a missing collateral coin is made (p1-topup.sh). Nothing is stopped;
#                        batches that waited for money are sent by themselves. Safe to repeat.
#   ./sites.sh start     preflight, then the page server, 4 gateways and 4 groups of sensors (26); leaves everything
#                        running; prints the address of the page and the ssh tunnel command. While the last run still
#                        has batches that are not final (and the chain is still the same), its outboxes are used again:
#                        those batches are sent and followed until they are final
#   ./sites.sh stop      clears the page's buttons, then stops the sensors (waits for them), then the gateways, then
#                        the page server
#   ./sites.sh status    processes, chain tip, last batch of each site, state of the sites on the page
#   ./sites.sh tunnel        Mac mode: open the ssh tunnel to the page, if it is not open (start does this itself)
#   ./sites.sh tunnel-stop   Mac mode: close that tunnel
# On the Mac, ./dashboard.sh does all of it in one command (keep awake, VM, code, chain, sites, tunnel, browser).
#   --dry-run            (with any of them) print the commands that would run on the chain host and change nothing
#
# The four sites (the id goes on the chain; name, region and sector are only in sites.json):
#   C AGR-MEN-01 Vineyard    Mendrisio       Agriculture   VIN_001..006  soil_moisture, temperature, humidity
#   D AGR-MAG-01 Orchard     Magadino plain  Agriculture   ORC_001..006  soil_moisture, water_use
#   E ENE-LUG-01 Solar plant Lugano          Energy        SOL_001..008  power x3, voltage, then 2 batteries
#                                                                        (SOL_005 + 006 = battery 1, SOL_007 + 008 = battery 2;
#                                                                         each battery = battery_charge, battery_temp)
#   F ENE-BEL-01 Substation  Bellinzona      Energy        SUB_001..006  consumption, frequency
# Sensor i of a site takes the kind kinds[i % number of kinds]; the sensor count of each site is in SITE_TABLE below.
#
# Where it runs (setting CHAIN_HOST, see host.sh), the same as demo.sh:
#   local (default on Linux): you are INSIDE the Ubuntu VM; the repository is in ~/cardano-seed-testnet.
#   Mac -> VM (default on macOS): runs on the Mac and drives the VM "seedvm" over ssh; start opens the ssh tunnel to
#     the page (stop closes it). The files are copied to the VM first (rsync).
# Other settings (environment): PORT (page port, default 8088), MAGIC (default 42), P0_DIR (default /tmp/p0n).
#
# Logs and pid file: /tmp/sites-logs on the chain host (demo.sh uses /tmp/demo-logs). Outboxes: /tmp/sites-run-<time>/.
# Each sensor group also keeps its waiting readings in /tmp/sites-logs/queue-<letter>.jsonl. A new run (stop, start)
# uses the same files, so readings that waited while a gateway was away are delivered after the restart. The same for
# the batches that wait in the gateways: start uses the last run's folder again while it has batches that are not final
# and the chain lists a transaction of that run (so old batches are never sent to a new chain).
# The buttons of the page ("Stop sensors", "Disconnect", for each site in the Overview) write flag files into
# /tmp/sites-logs/control (pipeline/control.py): <site id>.sensors-stopped stops the sensors of a site,
# <site id>.offline keeps its gateway from sending. start and stop remove all of them.
# Needs: pipeline/sensor.py --prefix / --kinds, pipeline/server.py --only-listed / --refill (the page code of the same branch).
# The page's "Refill balances" button (Details view) does what topup does, started by the page server on the chain host
# with docker exec; it needs the scripts in the container, which setup and topup put there.
# Money: a site sends one batch per 10 s, about 0.0126 ADA each: 5,000 ADA last about 6 weeks. setup and topup (and
# dashboard.sh start) fill the wallets; start does not. The page warns when a wallet has less than about a day left.
#
# TESTED on 20 November 2026 on the VM, local mode, on a real chain: setup, start, status, stop, and the rehearsal of
# the leader demo (demo.sh) next to it, all steps PASS. Mac -> VM mode (seedvm), 26 November 2026, called by
# dashboard.sh: setup, start, stop and the tunnel worked ("status" of this script was not run from the Mac).
# 27 November 2026, from the Mac, while the sites were running: topup (filled A to F, and a second run did nothing).
# Not run on the real VM: setup with the new funding on a new chain (p1-sites.sh alone was run on funded wallets), and
# the page's buttons and the reuse of the last run's folder (27 November 2026: only on the Mac, local mode, with the
# real programs and a stand-in for docker and the chain).
set -u
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
HERE=$ROOT/experiments/demo
. "$ROOT/scripts/config.sh"     # REPO, P0_DIR, KUPO_PORT, PAGE_PORT (lab settings)

# ======================================================================================================
# Settings
# ======================================================================================================
MAGIC=${MAGIC:-42}                   # network magic of net 1 (scripts/lib.sh would give 41 + NET)
PORT=${PORT:-$PAGE_PORT}             # port of the page on the chain host (and of the ssh tunnel on the Mac)
LOGDIR=/tmp/sites-logs               # logs and pid file of the sites (demo.sh uses /tmp/demo-logs)
RUNPREFIX=/tmp/sites-run             # outbox folders: /tmp/sites-run-<time>
QUEUE_PREFIX=$LOGDIR/queue           # the sensors keep waiting readings in <prefix>-<letter>.jsonl (same file after a restart)
DEMO_LOGDIR=/tmp/demo-logs           # the leader demo's pid folder (only looked at, to refuse to start next to it)
CONTROL_DIR=$LOGDIR/control          # flag files of the page's buttons (names as in pipeline/control.py)
B=100; T=10                          # gateway batch: 100 readings or 10 s (a site of 6 or 8 sensors sends 30 to 40 per batch)
RETRY=5                              # seconds between resends of a pending batch
FINAL_BLOCKS=60                      # a batch is final 60 blocks deep
SILENT=90                            # the page marks a sensor silent after this many seconds without a reading
INTERVAL=2                           # seconds between two readings of one sensor
SEQ_STEP=1000000                     # sequence numbers of site k start at <epoch> + k * SEQ_STEP (never reused after a restart)
FIRST_BATCH_WAIT=150                 # start: seconds to wait for the first batch of every site (only a warning)
FIRST_BATCH_POLL=3                   # start: seconds between two looks at the gateway logs
TIP_TRIES=10; TIP_TRY_WAIT=3         # preflight: up to 10 looks, 3 s apart (30 s), for a new block
KUPO_MAX_BEHIND=30                   # preflight: Kupo counts as caught up when it is at most 30 slots behind the node
PAGE_TRIES=20; PAGE_TRY_WAIT=2       # start: up to 20 looks, 2 s apart (40 s), for the page server to answer
# The sites, one per line:
#   wallet | id on the chain | name | region | sector | sensor prefix | kinds | number of sensors | sensor port
# Sensor i takes the kind kinds[i % number of kinds]. The solar plant lists its 8 kinds in full: three power sensors, one
# voltage sensor, then two batteries (charge, temperature) one after the other.
SITE_TABLE="C|AGR-MEN-01|Vineyard|Mendrisio|Agriculture|VIN|soil_moisture,temperature,humidity|6|9121
D|AGR-MAG-01|Orchard|Magadino plain|Agriculture|ORC|soil_moisture,water_use|6|9122
E|ENE-LUG-01|Solar plant|Lugano|Energy|SOL|power,power,power,voltage,battery_charge,battery_temp,battery_charge,battery_temp|8|9123
F|ENE-BEL-01|Substation|Bellinzona|Energy|SUB|consumption,frequency|6|9124"
SITE_LETTERS="C D E F"

VPIPE=$REPO/experiments/pipeline     # the pipeline folder on the chain host (relative to $HOME there)
SCRIPTS_IN_CTR=/tmp/p0-scripts       # where the contract scripts are copied inside the pool-1 container
SITES_JSON=experiments/pipeline/sites.json   # the site file (relative to the repository; not tracked by git)
TUNNEL_PID=/tmp/sites-tunnel.pid     # Mac mode: pid of the ssh tunnel to the page
TUNNEL_LOG=/tmp/sites-tunnel.log
URL=http://127.0.0.1:$PORT
SSHO="-o ConnectTimeout=10 -o ServerAliveInterval=15"
SSHO="$SSHO -o ControlMaster=auto -o ControlPath=/tmp/sites-cm-%C -o ControlPersist=120"

SUB=""; DRY=0
CTR=""; RUN=""; KUPO_URL=""          # filled in later: pool-1 container, run directory, Kupo address
STARTED=0                            # 1 while start has begun to start processes (Ctrl-C then stops them again)

usage() { sed -n '2,/^set -u$/p' "$0" | sed '$d'; }
for arg in "$@"; do
  case "$arg" in
    setup|start|stop|status|topup|tunnel|tunnel-stop) SUB=$arg;;
    --dry-run) DRY=1;;
    -h|--help) usage; exit 0;;
    *) echo "unknown argument $arg (try --help)"; exit 1;;
  esac
done
[ -n "$SUB" ] || { usage; exit 1; }

. "$HERE/host.sh"       # CHAIN_HOST, LOCAL, vm(), push(), local_repo_ok()
export CHAIN_HOST
if [ $LOCAL = 1 ]; then HLBL="this machine"; else HLBL=$CHAIN_HOST; fi   # how messages call the chain host

# ======================================================================================================
# Helpers
# ======================================================================================================
say() { printf '%s\n' "$*"; }
hr() { printf '\n==================== %s\n' "$*"; }
ok() { say "  PASS  $*"; }
# stop_here TEXT [HINT]: print what failed and end (start also stops what it already started)
stop_here() {
  say "  FAIL  $1"
  [ -n "${2:-}" ] && say "        hint: $2"
  [ $STARTED = 1 ] && stop_all
  exit 1
}

# vmd COMMAND...: run a shell command on the chain host (in $HOME). A dry run prints it instead and returns 0 with no output.
vmd() {
  if [ $DRY = 1 ]; then say "  WOULD [$HLBL] $*"; return 0; fi
  vm "$@"
}
# remote ARG...: remote.sh (the process helper) with the folders of the sites
remote() {
  vmd "REMOTE_LOGDIR=$LOGDIR REMOTE_RUNPREFIX=$RUNPREFIX bash $REPO/experiments/demo/remote.sh $(printf '%q ' "$@")"
}
# ctr COMMAND...: run a command inside the pool-1 container (in a dry run the container name is a placeholder)
ctr() { vmd "docker exec -e P0_DIR=$P0_DIR $CTR $*"; }

# sites: print the site table, one site per line (the fields are split by the caller with IFS='|')
sites() { printf '%s\n' "$SITE_TABLE"; }

# total_sensors: the number of sensors of all sites together (the sum of the sensor column of the table)
total_sensors() { sites | awk -F'|' '{ n += $8 } END { print n }'; }

# sync_files: Mac mode: copy the pipeline, demo and contract script folders to the chain host. Local mode: nothing.
# sites.json is never overwritten by this copy (setup writes it and copies it on its own), and gateways.json belongs to
# the running chain (fresh.sh writes it and copies it).
sync_files() {
  [ $LOCAL = 1 ] && return 0
  if [ $DRY = 1 ]; then
    say "  WOULD rsync experiments/pipeline/ (without sites.json, gateways.json), experiments/demo/ and" \
        "experiments/contract/in-container/ to $CHAIN_HOST:$REPO/experiments/"
    return 0
  fi
  push "$ROOT/experiments/pipeline/" "$VPIPE/" --exclude __pycache__ --exclude 'outbox*' --exclude sites.json \
    --exclude gateways.json
  push "$ROOT/experiments/demo/" $REPO/experiments/demo/
  push "$ROOT/experiments/contract/in-container/" $REPO/experiments/contract/in-container/
}

# find_ctr: the name of pool 1's container (sets CTR); stops when it is not running
find_ctr() {
  if [ $DRY = 1 ]; then remote ctr; CTR="<pool-1 container>"; return 0; fi
  CTR=$(remote ctr | tail -1)
  [ -n "$CTR" ] || stop_here "pool 1 container not running" "start the chain: fresh.sh, or on $HLBL: ./run.sh"
}

# find_kupo_url: Kupo listens inside the pool-1 container (sets KUPO_URL)
find_kupo_url() {
  local ip
  if [ $DRY = 1 ]; then
    vmd "docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' $CTR"
    KUPO_URL=http://\<kupo-address\>:$KUPO_PORT; return 0
  fi
  ip=$(vm "docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' $CTR" | awk '{print $1}')
  KUPO_URL=http://$ip:$KUPO_PORT
}

# copy_scripts_into_container: the in-container scripts (contract + demo folders) into /tmp/p0-scripts of the container.
# Safe while the gateways send: the files go into a second folder first and are then moved over one by one (a move
# replaces a file in one step). A gateway must never run a half-copied script: bash would end with code 2, which
# means "refused for good", and the batch would be given up.
copy_scripts_into_container() {
  local new=$SCRIPTS_IN_CTR.new
  vmd "cd $REPO/experiments && docker exec $CTR mkdir -p $SCRIPTS_IN_CTR $new &&" \
      "docker cp contract/in-container/. $CTR:$new/ && docker cp demo/in-container/. $CTR:$new/ &&" \
      "docker exec $CTR sh -c 'mv -f $new/* $SCRIPTS_IN_CTR/'" \
    || stop_here "could not copy the scripts into the container"
}

# local_checks: local mode: the repository must be in ~/<REPO>. Mac mode: ssh must work.
local_checks() {
  if [ $DRY = 1 ]; then say "  (dry run: not checking the repository folder / ssh)"; return 0; fi
  if [ $LOCAL = 1 ]; then
    local_repo_ok "$ROOT" || stop_here "the repository is in $ROOT, not in ~/$REPO" \
      "git clone https://github.com/vaizan4ikys/cardano-seed-testnet ~/$REPO   or   ln -s $ROOT ~/$REPO"
    ok "repository is in ~/$REPO"
  else
    vm "true" || stop_here "cannot ssh to $CHAIN_HOST" "is the VM running? try: ssh $CHAIN_HOST"
    ok "ssh to $CHAIN_HOST works"
  fi
}

# Mac mode: the page is on the chain host, so the Mac opens an ssh tunnel to it. Local mode needs none.
# tunnel_running: is the process of the pid file still our tunnel? (after a restart the number may belong to another one)
tunnel_running() {
  [ -f $TUNNEL_PID ] && ps -p "$(cat $TUNNEL_PID)" -o command= 2>/dev/null | grep -q -- "-L $PORT:127.0.0.1:$PORT"
}
start_tunnel() {
  [ $LOCAL = 1 ] && return 0
  if [ $DRY = 1 ]; then
    say "  WOULD (on the Mac): ssh -N -L $PORT:127.0.0.1:$PORT $CHAIN_HOST   (in the background, pid in $TUNNEL_PID)"
    return 0
  fi
  tunnel_running && return 0
  # nohup: the tunnel stays when the terminal window is closed
  nohup ssh -o BatchMode=yes -o ControlPath=none -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 \
      -N -L $PORT:127.0.0.1:$PORT $CHAIN_HOST < /dev/null > $TUNNEL_LOG 2>&1 &
  echo $! > $TUNNEL_PID
}
stop_tunnel() {
  [ $LOCAL = 1 ] && return 0
  if [ $DRY = 1 ]; then say "  WOULD (on the Mac): kill the ssh tunnel of $TUNNEL_PID"; return 0; fi
  tunnel_running && kill "$(cat $TUNNEL_PID)" 2>/dev/null
  rm -f $TUNNEL_PID
  return 0
}
close_master() { [ $LOCAL = 1 ] || [ $DRY = 1 ] || ssh $SSHO -O exit $CHAIN_HOST > /dev/null 2>&1; return 0; }
trap close_master EXIT

# ======================================================================================================
# setup
# ======================================================================================================

# run_funding HINT SCRIPT [ARG...]: run a funding script of the container and print its output; stops when it fails
run_funding() {
  local hint=$1 script=$2 out rc; shift 2
  [ $DRY = 1 ] && { ctr bash $SCRIPTS_IN_CTR/$script $MAGIC "$@"; return 0; }
  out=$(ctr bash $SCRIPTS_IN_CTR/$script $MAGIC "$@"); rc=$?
  [ -n "$out" ] && printf '%s\n' "$out" | sed 's/^/  /'
  [ $rc = 0 ] || stop_here "$script failed" "$hint"
}

# fund_wallets: make the wallets C..F and give them money (p1-sites.sh)
fund_wallets() { run_funding "run ./sites.sh setup again: it takes over what an earlier run did" p1-sites.sh; }

# enrol_wallets: put C..F on the registry list (p1-enroll.sh; one registry change at a time, 10 to 30 s each)
enrol_wallets() {
  local g out rc
  for g in $SITE_LETTERS; do
    [ $DRY = 1 ] && { ctr bash $SCRIPTS_IN_CTR/p1-enroll.sh $MAGIC $g; continue; }
    out=$(ctr bash $SCRIPTS_IN_CTR/p1-enroll.sh $MAGIC $g); rc=$?
    [ $rc = 0 ] || stop_here "enrolling gateway $g failed: $(printf '%s\n' "$out" | tail -1)" \
                             "run ./sites.sh setup again"
    say "  $(printf '%s\n' "$out" | tail -1)"
  done
}

# read_addresses: the wallet addresses from the files in the container; sets ADDRS (lines "<letter> <address>")
read_addresses() {
  local g a
  ADDRS=""
  for g in $SITE_LETTERS; do
    if [ $DRY = 1 ]; then ctr cat $P0_DIR/gw$g.addr; a="<address of wallet $g>"
    else
      a=$(ctr cat $P0_DIR/gw$g.addr | tail -1)
      case "$a" in addr_test1*) ;; *) stop_here "could not read the address of wallet $g: '$a'";; esac
    fi
    ADDRS="$ADDRS$g $a
"
  done
}

# write_sites_json: the site file from the table and the addresses; written here and, in Mac mode, copied to the
# chain host (like fresh.sh does with gateways.json). A dry run prints the file instead of writing it.
write_sites_json() {
  local target=$ROOT/$SITES_JSON
  [ $DRY = 1 ] && target=-
  python3 - "$target" "$SITE_TABLE" "$ADDRS" <<'EOP'
import json, sys
target, table, addrs = sys.argv[1:4]
address = dict(line.split(" ", 1) for line in addrs.splitlines() if line)
sites = {}
for row in table.splitlines():
    wallet, site_id, name, region, sector = row.split("|")[:5]
    sites[site_id] = {"address": address[wallet], "name": name, "region": region, "sector": sector}
text = json.dumps(sites, indent=2) + "\n"
if target == "-":
    sys.stdout.write(text)
else:
    open(target, "w").write(text)
EOP
  [ $DRY = 1 ] && { say "  WOULD write $ROOT/$SITES_JSON (as printed above)"; }
  if [ $LOCAL = 0 ]; then
    if [ $DRY = 1 ]; then say "  WOULD rsync $SITES_JSON to $CHAIN_HOST:$REPO/$SITES_JSON"
    else push "$ROOT/$SITES_JSON" $REPO/$SITES_JSON; fi
  fi
}

# check_registry_exists: the contract must be on the chain already (fresh.sh puts it there), else nobody can be enrolled
check_registry_exists() {
  local has_registry
  if [ $DRY = 1 ]; then ctr "test -f $P0_DIR/registry.ref && echo yes"; return 0; fi
  has_registry=$(ctr "test -f $P0_DIR/registry.ref && echo yes" | tail -1)
  [ "$has_registry" = yes ] || stop_here "no registry in the container ($P0_DIR/registry.ref)" \
    "the chain has no contract yet: run fresh.sh first"
}

cmd_setup() {
  hr "setup: wallets C, D, E, F and the site file"
  local_checks
  sync_files
  find_ctr
  check_registry_exists
  copy_scripts_into_container
  fund_wallets
  enrol_wallets
  read_addresses
  write_sites_json
  say
  say "setup done. Site file: $SITES_JSON on $HLBL. Next: ./sites.sh start"
}

# ======================================================================================================
# topup
# ======================================================================================================
cmd_topup() {
  hr "topup: money for the gateway wallets"
  local_checks
  sync_files
  find_ctr
  copy_scripts_into_container
  run_funding "run ./sites.sh topup again" p1-topup.sh        # every wallet A to F that exists
}

# ======================================================================================================
# start
# ======================================================================================================

# running_cmd LOGDIR: the command that prints how many processes of the pid file in LOGDIR run (nothing when there is no file)
running_cmd() { echo "[ -f $1/pids ] && REMOTE_LOGDIR=$1 bash $REPO/experiments/demo/remote.sh list | grep -c ' running'"; }
# running_count LOGDIR: that number (0 when there is none)
running_count() { vm "$(running_cmd "$1")" | tail -1; }

# preflight_processes: nothing of the sites runs yet, no leader demo and no other pipeline process, the ports are free
preflight_processes() {
  local n leftovers p busy="" ports="$PORT"
  for p in $(sites | cut -d'|' -f9); do ports="$ports $p"; done
  if [ $DRY = 1 ]; then
    vmd "$(running_cmd $LOGDIR)"; vmd "$(running_cmd $DEMO_LOGDIR)"; remote leftovers
    for p in $ports; do remote portfree $p; done
    return 0
  fi
  n=$(running_count $LOGDIR)
  [ "${n:-0}" = 0 ] || stop_here "the sites already run on $HLBL ($n processes)" "./sites.sh stop first"
  ok "the sites are not running yet"
  n=$(running_count $DEMO_LOGDIR)
  [ "${n:-0}" = 0 ] || stop_here "the leader demo (demo.sh) runs on $HLBL ($n processes)" \
    "./demo.sh --step 6 (clean stop) first"
  ok "the leader demo (demo.sh) is not running"
  leftovers=$(remote leftovers)
  [ -z "$leftovers" ] || stop_here "other pipeline processes run on $HLBL: $(echo "$leftovers" | head -3 | tr '\n' ';' | cut -c1-200)" \
    "stop them (a gateway, sensor or page server from an earlier run), then start again"
  ok "no other pipeline processes on $HLBL"
  for p in $ports; do
    [ "$(remote portfree $p | tail -1)" = free ] || busy="$busy $p"
  done
  [ -z "$busy" ] || stop_here "port(s)$busy busy on $HLBL" \
    "find the owner: ss -ltnp | grep -E '$(echo $ports | tr ' ' '|')'; another page port: PORT=8089 ./sites.sh start"
  ok "ports $ports are free on $HLBL"
  if [ $LOCAL = 0 ] && (exec 3<>/dev/tcp/127.0.0.1/$PORT) 2>/dev/null && [ ! -f $TUNNEL_PID ]; then
    stop_here "port $PORT is busy on the Mac (an old tunnel?)" "lsof -i :$PORT ; kill the old ssh -L"
  fi
}

# tip_advanced BEFORE AFTER: true when the block number of AFTER is higher. A tip line is "<block> <slot> <progress>";
# a broken AFTER line counts as "not advanced" (an empty BEFORE line is checked by the caller).
tip_advanced() { [ "${2%% *}" -gt "${1%% *}" ] 2>/dev/null; }

# preflight_chain: the chain makes blocks (waits up to TIP_TRIES x TIP_TRY_WAIT s for a new one) and Kupo is caught up
preflight_chain() {
  local tip_before tip_after _try status behind
  if [ $DRY = 1 ]; then
    remote tip; remote tip; vmd "cd $VPIPE && ./kupo.sh status"; return 0
  fi
  tip_before=$(remote tip | tail -1); tip_after=$tip_before
  for _try in $(seq 1 $TIP_TRIES); do
    sleep $TIP_TRY_WAIT
    tip_after=$(remote tip | tail -1)
    tip_advanced "$tip_before" "$tip_after" && break
  done
  if [ -n "$tip_before" ] && tip_advanced "$tip_before" "$tip_after"; then
    ok "chain tip advancing: block ${tip_before%% *} -> ${tip_after%% *}"
  else
    stop_here "chain tip not advancing for $((TIP_TRIES * TIP_TRY_WAIT)) s (${tip_before:-none} -> ${tip_after:-none})" \
      "the chain is stalled: see the README; a fresh chain: fresh.sh"
  fi
  status=$(vm "cd $VPIPE && ./kupo.sh status")
  behind=$(printf '%s\n' "$status" | sed -n 's/.*behind: *\(-\{0,1\}[0-9]*\) slots.*/\1/p' | tail -1)
  if [ -n "$behind" ] && [ "$behind" -le $KUPO_MAX_BEHIND ]; then
    ok "Kupo running and caught up (behind $behind slots) at $KUPO_URL"
  else
    stop_here "Kupo not ok: $(printf '%s\n' "$status" | tr '\n' ' ' | cut -c1-160)" \
      "on $HLBL: cd $VPIPE && ./kupo.sh start   (after a fresh chain: ./kupo.sh wipe first)"
  fi
}

# preflight_sites: the site file exists and the four wallets are on the registry list
preflight_sites() {
  local out last
  if [ $DRY = 1 ]; then
    vmd "test -f $REPO/$SITES_JSON"; ctr bash $SCRIPTS_IN_CTR/p1-sites.sh $MAGIC list; return 0
  fi
  vm "test -f $REPO/$SITES_JSON" || stop_here "no site file $SITES_JSON on $HLBL" "./sites.sh setup"
  ok "site file $SITES_JSON exists"
  out=$(ctr bash $SCRIPTS_IN_CTR/p1-sites.sh $MAGIC list); last=$(printf '%s\n' "$out" | tail -1)
  case "$last" in
    "SITES C=enrolled D=enrolled E=enrolled F=enrolled") ok "wallets C, D, E, F are on the registry list";;
    *) stop_here "the wallets are not all on the registry list: $last" "./sites.sh setup";;
  esac
}

# clear_flags: every button of the page back to normal (no site stopped or disconnected)
clear_flags() { vmd "mkdir -p $CONTROL_DIR && rm -f $CONTROL_DIR/*"; }

# choose_run: sets RUN, the folder of the gateways' outboxes. The last run's folder is used again when it still has
# batches that are not final (for example a site was disconnected when the sites were stopped) and the chain lists a
# transaction of that run: its gateways then send and follow them. Else a new folder.
choose_run() {
  local last
  if [ $DRY = 1 ]; then
    say "  (the last run's folder is used again when it has batches that are not final; else a new one)"
    remote newrun; RUN="$RUNPREFIX-<time>"; return 0
  fi
  last=$(remote rundir | tail -1)
  set -- 0 no
  [ -n "$last" ] && set -- $(remote unfinished "$last" "$KUPO_URL" | tail -1)
  case "${1:-}" in
    ''|*[!0-9]*) stop_here "could not look at the batches of the last run ($last)" "./sites.sh start again";;
  esac
  if [ "$1" -gt 0 ] && [ "${2:-no}" = yes ]; then
    RUN=$last
    ok "the last run's folder is used again: $1 batch(es) in it are not final yet"
    return 0
  fi
  [ "${1:-0}" -gt 0 ] && say "  note  $last has $1 batch(es) that are not final, but this chain has no transaction of" \
    "that run (another chain): they are left there"
  RUN=$(remote newrun | tail -1)
}

# start_server: the page server with the site file; only the sites of the file are shown. --copy-dir = the outboxes of
# the gateways (every run): "Check" on the page compares their batch files with the chain. The single quotes keep the
# wildcards for the server, which looks for the folders at every check. --control-dir switches the page's buttons on;
# --site-outbox tells the server where to count the readings that wait at a disconnected gateway; --refill gives the
# page its "Refill balances" button (the server runs p1-topup.sh in the container, the same script as "topup").
# --tamper-dir gives the Check panel its real "Change one value in the copy" / "Restore" (the original is kept in
# $LOGDIR/tamper, outside the outboxes; the server restores every changed copy when it starts and when it stops).
start_server() {
  local cmd letter id _rest
  cmd="python3 -u server.py --port $PORT --gateways-file sites.json --only-listed --silent-after $SILENT"
  cmd="$cmd --kupo $KUPO_URL --copy-dir '$RUNPREFIX-*/outbox*' --control-dir $CONTROL_DIR --refill"
  cmd="$cmd --tamper-dir $LOGDIR/tamper"
  while IFS="|" read -r letter id _rest; do
    cmd="$cmd --site-outbox $id=$RUN/outbox$letter"
  done <<EOF
$(sites)
EOF
  remote start server $VPIPE "$cmd" | tail -1
}

# start_gateway LETTER ID PORT: the gateway of one site (signs with wallet LETTER, follows each batch until final)
start_gateway() {
  local letter=$1 id=$2 port=$3 cmd
  cmd="env GATEWAY=$letter python3 -u gateway.py --B $B --T $T --listen-port $port"
  cmd="$cmd --outbox $RUN/outbox$letter --gateway-id $id"
  cmd="$cmd --submit command --submit-command './submit_contract.sh {file} {hash}' --retry $RETRY"
  cmd="$cmd --kupo $KUPO_URL --final-blocks $FINAL_BLOCKS --offline-file $CONTROL_DIR/$id.offline"
  remote start gw$letter $VPIPE "$cmd" | tail -1
}

# start_sensors LETTER PORT PREFIX KINDS COUNT SITE_NO ID: the COUNT sensors of one site. SITE_NO = number of the site (1..4):
# the sequence numbers start at <epoch> + SITE_NO * SEQ_STEP, so a restarted sensor never reuses a number (the step is
# far larger than any run, and it does not depend on how many sensors a site has). The waiting readings are kept in a
# queue file with a fixed name per site, so they survive a restart.
start_sensors() {
  local letter=$1 port=$2 prefix=$3 kinds=$4 count=$5 site_no=$6 id=$7 cmd seq
  seq=$(( $(date +%s) + SEQ_STEP * site_no ))
  cmd="python3 -u sensor.py --sensors $count --interval $INTERVAL --port $port --prefix $prefix --kinds $kinds"
  cmd="$cmd --outlier-pct 0 --seq-start $seq --queue-file $QUEUE_PREFIX-$letter.jsonl"
  cmd="$cmd --pause-file $CONTROL_DIR/$id.sensors-stopped"
  remote start sensors$letter $VPIPE "$cmd" | tail -1
}

# page_ok: does the page answer? (asked on the chain host, so no tunnel is needed)
page_ok() { vm "curl -sf -m 5 $URL/health > /dev/null"; }

# wait_page: wait up to PAGE_TRIES x PAGE_TRY_WAIT s (40 s) for the page server; fails when it does not answer
wait_page() {
  local _try
  if [ $DRY = 1 ]; then
    vmd "curl -sf -m 5 $URL/health   (until it answers, at most $((PAGE_TRIES * PAGE_TRY_WAIT)) s)"; return 0
  fi
  for _try in $(seq 1 $PAGE_TRIES); do
    page_ok && return 0
    sleep $PAGE_TRY_WAIT
  done
  return 1
}

# sent_count LETTER: batches the gateway of this site has sent (from its log)
sent_count() { remote count gw$1 '^[0-9:]* sent: ' | tail -1; }

# wait_first_batches: wait until every site has sent a batch (at most FIRST_BATCH_WAIT s); only a warning when not
wait_first_batches() {
  local g n waited=0 missing
  if [ $DRY = 1 ]; then
    for g in $SITE_LETTERS; do sent_count $g; done
    say "  (until every site has sent a batch, at most $FIRST_BATCH_WAIT s)"; return 0
  fi
  say "  waiting for the first batch of every site (about 20 s) ..."
  while [ $waited -lt $FIRST_BATCH_WAIT ]; do
    missing=""
    for g in $SITE_LETTERS; do
      n=$(sent_count $g)
      case "$n" in ''|*[!0-9]*) n=0;; esac
      [ "$n" -ge 1 ] || missing="$missing $g"
    done
    [ -z "$missing" ] && { ok "every site has sent a batch"; return 0; }
    sleep $FIRST_BATCH_POLL; waited=$((waited + FIRST_BATCH_POLL))
  done
  say "  WARN  no batch yet from the site(s)$missing after $FIRST_BATCH_WAIT s: see $LOGDIR/gw<letter>.log on $HLBL"
}

on_int() { say; say "interrupted: stopping what was started"; stop_all; exit 130; }

# start_processes: the page server, then the gateway and the sensor group of every site (sets RUN, the run directory)
start_processes() {
  local letter id port prefix kinds count site_no=0
  clear_flags
  choose_run
  say "  $(start_server)"
  if [ $DRY = 0 ]; then
    wait_page || stop_here "the page did not answer at $URL within $((PAGE_TRIES * PAGE_TRY_WAIT)) s" \
      "see $LOGDIR/server.log on $HLBL"
    ok "the page answers"
  else
    wait_page
  fi
  start_tunnel
  while IFS="|" read -r letter id _name _region _sector prefix kinds count port; do
    site_no=$((site_no + 1))
    say "  $(start_gateway $letter $id $port)"
    say "  $(start_sensors $letter $port $prefix $kinds $count $site_no $id)"
  done <<EOF
$(sites)
EOF
}

# check_processes_alive: every process that was started is still running (a crash right at the start shows here)
check_processes_alive() {
  local letter proc
  for proc in server $(for letter in $SITE_LETTERS; do echo gw$letter sensors$letter; done); do
    remote alive $proc > /dev/null 2>&1 || stop_here "process $proc is not running" "see $LOGDIR/$proc.log on $HLBL"
  done
  ok "9 processes run (server, 4 gateways, 4 sensor groups)"
}

# say_ready: the last lines of start: where the page is and how to reach it
say_ready() {
  say
  say "READY. Everything keeps running until: ./sites.sh stop"
  say "  run directory (outboxes) on $HLBL: $RUN     logs: $LOGDIR"
  say "  >>> open $URL in the browser <<<"
  if [ $LOCAL = 1 ]; then
    say "  (from another computer, in a second terminal window:"
    say "     ssh -L $PORT:127.0.0.1:$PORT <user>@<vm-address>"
    say "   VirtualBox NAT with port forwarding: ssh -p 2222 -L $PORT:127.0.0.1:$PORT <user>@127.0.0.1)"
  else
    say "  (the ssh tunnel was opened by this script: ssh -N -L $PORT:127.0.0.1:$PORT $CHAIN_HOST; log $TUNNEL_LOG)"
  fi
}

cmd_start() {
  hr "start: preflight"
  local_checks
  sync_files
  find_ctr
  find_kupo_url
  copy_scripts_into_container
  preflight_processes
  preflight_chain
  preflight_sites

  hr "start: page server, 4 gateways, 4 groups of sensors ($(total_sensors) sensors)"
  trap on_int INT TERM        # Ctrl-C from here on stops what was already started
  STARTED=1
  start_processes
  [ $DRY = 0 ] && check_processes_alive
  wait_first_batches
  trap - INT TERM
  STARTED=0
  say_ready
}

# ======================================================================================================
# stop and status
# ======================================================================================================

# stop_all: the buttons back to normal first (so a disconnected gateway can send while it stops); then the sensors
# first (remote.sh waits for them), then the gateways, then the server; then the tunnel
stop_all() {
  clear_flags
  remote stop-all 2>/dev/null | sed 's/^/  /'
  stop_tunnel
}

cmd_stop() {
  hr "stop"
  local_checks
  say "  stopping the sites on $HLBL (sensors first, then gateways, then the page server) ..."
  stop_all
  if [ $DRY = 1 ]; then remote list; say "  (after the stop the pid file is empty)"; return 0; fi
  if [ -z "$(remote list)" ]; then ok "all processes of the sites are stopped"; else say "  WARN  still listed: $(remote list)"; fi
}

# page_table: one line per site of the page (status, sensors live, issues), from /api/state; fields that the page
# does not have are left out
page_table() {
  local json
  if [ $DRY = 1 ]; then vmd "curl -s -m 5 $URL/api/state    (printed as one line per site)"; return 0; fi
  json=$(vm "curl -s -m 5 $URL/api/state") || true
  printf '%s' "$json" | python3 -c '
import json, sys
try:
    state = json.load(sys.stdin)
except ValueError:
    print("  the page does not answer"); sys.exit(0)
for g in state.get("gateways", []):
    live = "%s of %s sensors live" % (g.get("sensors_live", "?"), g.get("sensors", "?"))
    issues = "; ".join(g.get("issues") or [])
    print("  %-11s %-12s %-8s %s  batches %s%s" % (g.get("name"), g.get("site") or "", g.get("status", "?"), live,
                                                  g.get("batches", "?"), ("  issues: " + issues) if issues else ""))
    buttons = g.get("control") or {}
    if buttons.get("sensors_stopped"):
        print("              sensors stopped by you (button of the page)")
    if buttons.get("offline"):
        print("              disconnected by you (button of the page), readings waiting: %s" % buttons.get("waiting"))
'
}

cmd_status() {
  local g
  hr "status"
  local_checks
  say "processes (pid file $LOGDIR/pids):"
  remote list | sed 's/^/  /'
  say "chain tip (block slot syncProgress):"
  remote tip | sed 's/^/  /'
  say "last batch sent by each site (from the gateway logs):"
  for g in $SITE_LETTERS; do
    if [ $DRY = 1 ]; then vmd "grep -E '^[0-9:]* sent: ' $LOGDIR/gw$g.log | tail -1"
    else say "  $g: $(vm "grep -E '^[0-9:]* sent: ' $LOGDIR/gw$g.log | tail -1" | cut -c1-150)"; fi
  done
  say "the sites on the page ($URL):"
  page_table
}

case $SUB in
  setup) cmd_setup;;
  start) cmd_start;;
  stop) cmd_stop;;
  status) cmd_status;;
  topup) cmd_topup;;
  tunnel) start_tunnel;;
  tunnel-stop) stop_tunnel;;
esac
