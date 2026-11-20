#!/bin/bash
# Runs INSIDE pool 1's container (sites.sh copies it to /tmp/p0-scripts/). Makes and funds the wallets C, D, E and F of
# the four sites of the presentation dashboard, from the dedicated administrator (same amounts as p1-fund.sh):
# 20 ADA to pay with + 5 ADA only for collateral, each.
#   P0_DIR=/tmp/p0n ./p1-sites.sh <magic>       idempotent: does nothing if the work dir has the file "sites.funded"
#   P0_DIR=/tmp/p0n ./p1-sites.sh <magic> list  only shows who is on the registry list; last line (sites.sh greps it):
#                                               SITES C=enrolled|not-enrolled|no-wallet D=... E=... F=...
# - makes the keys of C to F in the work dir if they are missing, the same way p0-admin.sh makes gwA and gwB
#   (gw<L>.vkey, gw<L>.skey, gw<L>.pkh, gw<L>.addr; secret keys are mode 600 and never printed)
# - funds all four in ONE transaction and waits (wait_settled in p0-lib.sh) until it is in a block AND one more
#   block is on top; it sends the same signed transaction again if it gets lost
# - p1-batch.sh needs nothing else per wallet: it takes the biggest coin of the wallet to pay with and the smallest
#   coin that holds only lovelace (the 5 ADA coin) as collateral, so there is no file of collateral coins
# - safe to run again after a failure: if an earlier run sent the funding (sitesfund.signed) and that transaction is in
#   a block (or still in the mempool), it is taken over and the administrator does not fund a second time
# The funding of A and B is p1-fund.sh; the two scripts use different files and do not disturb each other.
# Last lines: "WALLET <letter> <address>" for the four wallets (sites.sh reads the addresses from the wallet files).
set -eu
MAGIC=${1:?usage: p1-sites.sh <magic>}
SITE_WALLETS="C D E F"                            # the wallets of the four sites (A and B are the leader demo)
PAY_LOVELACE=20000000; COLL_LOVELACE=5000000      # per wallet: 20 ADA to pay with + 5 ADA for collateral
FEE=1000000                                       # generous fixed fee, as in p1-fund.sh (the rest returns to the admin)
MIN_CHANGE=2000000                                # the administrator's change must stay above this
. /tmp/p0-scripts/p0-lib.sh                       # sets W (= $P0_DIR), cli, tx_visible, wait_settled ...; cd to W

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

# print_wallets: the four addresses (public)
print_wallets() { for g in $SITE_WALLETS; do echo "WALLET $g $(cat gw$g.addr)"; done; }

# ---- the funding ----
if [ -f sites.funded ]; then echo "wallets C, D, E and F already funded"; print_wallets; exit 0; fi
if [ -f sitesfund.signed ]; then                  # an earlier run sent the funding: is it in a block (or waiting) now?
  OLD_ID=$(cli transaction txid --tx-file sitesfund.signed | grep -o '[0-9a-f]\{64\}')
  if tx_visible "$OLD_ID" || in_mempool "$OLD_ID"; then
    wait_settled "$OLD_ID" sitesfund.signed || { echo "funding tx not seen"; exit 1; }
    touch sites.funded; echo "wallets C, D, E and F were funded by an earlier run (tx $OLD_ID)"
    print_wallets; exit 0
  fi
fi

ADMIN=$(cat admin.addr)
read -r IN VAL < <(biggest_pure_coin "$ADMIN")    # the biggest pure-lovelace coin of the administrator: IN = txid#index
[ -n "$IN" ] && [ "$IN" != null ] || { echo "the administrator has no coin that holds only lovelace"; exit 1; }
TOTAL=$(( $(echo $SITE_WALLETS | wc -w) * (PAY_LOVELACE + COLL_LOVELACE) ))
[ "$((VAL - TOTAL - FEE))" -ge "$MIN_CHANGE" ] \
  || { echo "the biggest coin of the administrator ($VAL lovelace) is too small for $TOTAL + fee"; exit 1; }

# one transaction: every wallet gets 20 ADA + 5 ADA, the rest (minus the fee) goes back to the administrator
OUTS=""
for g in $SITE_WALLETS; do
  OUTS="$OUTS --tx-out $(cat gw$g.addr)+$PAY_LOVELACE --tx-out $(cat gw$g.addr)+$COLL_LOVELACE"
done
# shellcheck disable=SC2086                       # OUTS is a list of arguments without spaces inside
cli transaction build-raw --fee $FEE --tx-in "$IN" $OUTS \
  --tx-out "$ADMIN+$((VAL - TOTAL - FEE))" --out-file sitesfund.raw > /dev/null
cli transaction sign --tx-body-file sitesfund.raw --signing-key-file admin.skey --out-file sitesfund.signed
FID=$(cli transaction txid --tx-file sitesfund.signed | grep -o '[0-9a-f]\{64\}')
cli transaction submit --tx-file sitesfund.signed --testnet-magic "$MAGIC" > /dev/null
wait_settled "$FID" sitesfund.signed || { echo "funding tx not seen"; exit 1; }
touch sites.funded; echo "funded wallets C, D, E and F (tx $FID)"
print_wallets
