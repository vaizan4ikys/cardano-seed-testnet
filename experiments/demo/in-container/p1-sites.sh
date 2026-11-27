#!/bin/bash
# Runs INSIDE pool 1's container (sites.sh copies it to /tmp/p0-scripts/). Makes and funds the wallets C, D, E and F of
# the four sites of the presentation dashboard (same amounts as p1-fund.sh: 5,000 ADA to pay with + a 5 ADA coin only
# for collateral, each; p1-topup.sh does it, from the genesis wallet).
#   P0_DIR=/tmp/p0n ./p1-sites.sh <magic>       idempotent: a wallet that has enough gets nothing
#   P0_DIR=/tmp/p0n ./p1-sites.sh <magic> list  only shows who is on the registry list; last line (sites.sh greps it):
#                                               SITES C=enrolled|not-enrolled|no-wallet D=... E=... F=...
# - makes the keys of C to F in the work dir if they are missing, the same way p0-admin.sh makes gwA and gwB
#   (gw<L>.vkey, gw<L>.skey, gw<L>.pkh, gw<L>.addr; secret keys are mode 600 and never printed)
# - tops up the wallets that have too little (the first time: all four, in one transaction) and waits until that is
#   settled
# - p1-batch.sh needs nothing else per wallet: gw_utxos (p0-lib.sh) finds the coin to pay with and the collateral coin
#   in the wallet itself, so there is no file of collateral coins
# The funding of A and B is p1-fund.sh.
# Last lines: "WALLET <letter> <address>" for the four wallets (sites.sh reads the addresses from the wallet files).
set -eu
MAGIC=${1:?usage: p1-sites.sh <magic>}
SITE_WALLETS="C D E F"                            # the wallets of the four sites (A and B are the leader demo)
. "${P0_SCRIPTS:-/tmp/p0-scripts}/p0-lib.sh"      # sets W (= $P0_DIR), cli, tx_visible, wait_settled ...; cd to W

# ---- "list": which of the wallets are on the registry list (changes nothing) ----
if [ "${2:-}" = list ]; then
  REG=$(registry_coin) || exit 1
  LIST=$(cli query utxo --tx-in "$REG" --output-json --testnet-magic "$MAGIC" | jq -c '[.[].inlineDatum.list[].bytes]')
  STATES=""
  for g in $SITE_WALLETS; do
    if [ ! -f gw$g.pkh ]; then state=no-wallet
    elif [ "$(echo "$LIST" | jq -r --arg k "$(cat gw$g.pkh)" 'index($k) != null')" = true ]; then state=enrolled
    else state=not-enrolled; fi
    STATES="$STATES $g=$state"
  done
  echo "registry list size $(echo "$LIST" | jq length)"
  echo "SITES$STATES"; exit 0
fi

# ---- the keys: a missing one is made; the key hash and the address are written again every time ----
umask 077
[ -f admin.addr ] || { echo "no admin.addr in $W: run p0-admin.sh first (fresh.sh does)"; exit 1; }
for g in $SITE_WALLETS; do
  [ -f gw$g.skey ] || cli address key-gen --verification-key-file gw$g.vkey --signing-key-file gw$g.skey
  cli address key-hash --payment-verification-key-file gw$g.vkey > gw$g.pkh
  cli address build --payment-verification-key-file gw$g.vkey --testnet-magic "$MAGIC" > gw$g.addr
done
chmod 600 ./*.skey

# ---- the money ----
bash "${P0_SCRIPTS:-/tmp/p0-scripts}/p1-topup.sh" "$MAGIC" $SITE_WALLETS
for g in $SITE_WALLETS; do echo "WALLET $g $(cat gw$g.addr)"; done       # the four addresses (public)
