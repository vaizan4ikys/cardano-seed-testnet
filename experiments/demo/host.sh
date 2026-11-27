# Shared by demo.sh and fresh.sh (sourced, not run). Decides WHERE the chain runs and gives both scripts the same helpers.
# bash 3.2 compatible (macOS). Before sourcing, the caller sets SSHO (the ssh options) and sources scripts/config.sh
# (POOL_HOST, REPO); without config.sh the defaults seedvm and cardano-seed-testnet are used.
#
#   CHAIN_HOST=local      everything runs on this machine (you are inside the Ubuntu VM). Default on Linux.
#   CHAIN_HOST=seedvm     drive the VM with the ssh alias seedvm (POOL_HOST) from the Mac. Default on macOS.
#   CHAIN_HOST=<name>     any other ssh host name or alias: same as seedvm mode.
#
# In local mode the repository must be in $HOME/cardano-seed-testnet (the commands on the chain host use paths
# relative to $HOME, for example cardano-seed-testnet/experiments/...).
#
# What it provides: CHAIN_HOST, LOCAL (1 or 0), SEEDPATH, SEEDPY, UNFINISHED_MARK, and the functions vm, push,
# local_repo_ok.

case "$(uname -s)" in
  Linux) CHAIN_HOST=${CHAIN_HOST:-local} ;;
  *) CHAIN_HOST=${CHAIN_HOST:-${POOL_HOST:-seedvm}} ;;
esac
if [ "$CHAIN_HOST" = local ]; then LOCAL=1; else LOCAL=0; fi

# The folder of seed-emulator, written so that the CHAIN HOST evaluates it (single quotes: nothing is expanded here).
# Use it inside a double-quoted vm "..." command:   vm "PYTHONPATH=$SEEDPATH python3 -c 'import seedemu'"
SEEDPATH='${SEED_EMULATOR:-$HOME/seed-emulator}'
# The Python that runs seed-emulator on the chain host (SEED_PYTHON, else ~/seed-venv/bin/python3, else python3;
# see scripts/tools.sh). Also evaluated by the chain host; if tools.sh is missing or old there it falls back to python3.
# Same use:
#   vm "PYTHONPATH=$SEEDPATH $SEEDPY -c 'import seedemu'"
SEEDPY='$(. "$HOME/'${REPO:-cardano-seed-testnet}'/scripts/tools.sh" > /dev/null 2>&1; seed_python 2> /dev/null || echo python3)'

# A file on the chain host that says "a new chain is being built": fresh.sh makes it before it stops the old chain and
# removes it after its last step. While it is there, dashboard.sh finishes the build before it uses the chain.
# (The CHAIN HOST expands the "~".)
UNFINISHED_MARK='~/fresh-unfinished'

# Lines that the ssh client prints about its key exchange; they are noise.
SSH_NOISE="post-quantum|vulnerable|upgraded"

# vm COMMAND...: run a shell command on the chain host, in $HOME.
# Prints its output (without ssh noise) and returns its exit code.
# Remote mode: ssh. Local mode: bash -c in $HOME with no stdin, the same way ssh -n runs it.
vm() {
  local o rc=0
  if [ $LOCAL = 1 ]; then
    o=$(cd "$HOME" && bash -c "$*" 2>&1 < /dev/null) || rc=$?
  else
    o=$(ssh -n $SSHO "$CHAIN_HOST" "$@" 2>&1) || rc=$?
  fi
  [ -n "$o" ] && { printf '%s\n' "$o" | grep -v -E "$SSH_NOISE" || true; }
  return $rc
}

# push SRC DEST [rsync options]: copy a file or folder from this machine to $CHAIN_HOST:DEST
# (DEST is relative to $HOME there).
# Local mode: nothing to copy, the files are already in place.
push() {
  [ $LOCAL = 1 ] && return 0
  local src=$1 dst=$2; shift 2
  # "|| true": grep finds nothing to print when rsync is quiet; under set -e -o pipefail (multisite.sh) that must not abort
  rsync -a -e "ssh $SSHO" "$@" "$src" "$CHAIN_HOST:$dst" 2>&1 | grep -v -E "$SSH_NOISE" || true
  return 0
}

# Local mode: is the repository in $HOME/cardano-seed-testnet? Returns 1 when it is not (the caller prints the message).
# $1 = the repository this script belongs to.
local_repo_ok() {
  local want have
  want=$(cd -P "$HOME/${REPO:-cardano-seed-testnet}" 2>/dev/null && pwd -P) || return 1
  have=$(cd -P "$1" && pwd -P)
  [ "$want" = "$have" ]
}
