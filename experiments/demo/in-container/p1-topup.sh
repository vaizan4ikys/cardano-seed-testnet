#!/bin/bash
# Runs INSIDE pool 1's container. Gives gateway wallets enough test ADA, from the genesis wallet utxo1 (the same
# source as experiments/multisite). It is the one place where gateway wallets get money: the first funding
# (p1-fund.sh for A and B, p1-sites.sh for C to F) and every later top-up ("sites.sh topup" on a running system).
#   P0_DIR=/tmp/p0n ./p1-topup.sh <magic> [WALLET...]     default: every wallet A to F that has keys in the work dir
# For each wallet:
#   - less than TOPUP_BELOW left for paying: a new coin brings it to about TOPUP_TO
#   - no collateral coin (exactly 5 ADA, p0-lib.sh): a new one
# Idempotent: a wallet that has enough gets nothing, so it is safe to run at any time, also while the gateways send.
# Amounts: one batch costs about 0.0126 ADA, and a site writes one batch per 10 s: 8,640 a day, 242,000 in 4 weeks,
# about 3,050 ADA. TOPUP_BELOW (3,500 ADA) is more than 4 weeks, TOPUP_TO (5,000 ADA) is about 6 weeks.
# All wallets are paid in ONE transaction. The change of the genesis wallet is its output #0: wait_settled watches
# output #0, and a coin of a gateway can be spent by its next batch before we look (then it would seem to be lost).
# It waits until the transaction is in a block AND one more block is on top, and sends it again if it gets lost.
# Environment: TOPUP_BELOW, TOPUP_TO (lovelace). The genesis key is read by cardano-cli only and never printed.
# Last line: "TOPUP not needed ..." or "TOPUP done: ... (transaction ...)".
set -eu
MAGIC=${1:?usage: p1-topup.sh <magic> [WALLET...]}; shift
. "${P0_SCRIPTS:-/tmp/p0-scripts}/p0-lib.sh"      # sets W (= $P0_DIR), cli, wallet_money, wait_settled ...; cd to W
TOPUP_BELOW=${TOPUP_BELOW:-3500000000}            # lovelace: top up a wallet that has less than this for paying
TOPUP_TO=${TOPUP_TO:-5000000000}                  # lovelace: ... to about this
MIN_CHANGE=2000000                                # the change of the genesis wallet must stay above this

WALLETS="$*"
if [ -z "$WALLETS" ]; then
  for g in A B C D E F; do
    if [ -f gw$g.addr ]; then WALLETS="$WALLETS $g"; fi
  done
fi
[ -n "$WALLETS" ] || { echo "no gateway wallet in $W: run fresh.sh and sites.sh setup first"; exit 1; }

# one top-up at a time (two would spend the same genesis coin)
exec 9> topup.lock
flock -w 120 9 || { echo "another top-up is running (lock topup.lock)"; exit 1; }

# an earlier run may have stopped while its transaction still waits for a block: finish that one first
if [ -f topup.signed ]; then
  OLD_ID=$(cli transaction txid --tx-file topup.signed | grep -o '[0-9a-f]\{64\}')
  if in_mempool "$OLD_ID"; then
    echo "waiting for the transaction of an earlier top-up ($OLD_ID)"
    wait_settled "$OLD_ID" topup.signed || { echo "the earlier top-up was not seen: run it again"; exit 1; }
  fi
fi

# ---- who needs money? ----
OUTS=""; TOTAL=0; GIVEN=""
for g in $WALLETS; do
  [ -f gw$g.addr ] || { echo "no wallet $g in $W (gw$g.addr is missing)"; exit 1; }
  addr=$(cat gw$g.addr)
  cli query utxo --address "$addr" --output-json --testnet-magic "$MAGIC" > topup.utxo.json \
    || { echo "cannot read wallet $g"; exit 1; }
  read -r MONEY HAS_COLL < <(wallet_money topup.utxo.json) || true
  [ -n "${MONEY:-}" ] || { echo "cannot read wallet $g"; exit 1; }
  note=""
  if [ "$MONEY" -lt "$TOPUP_BELOW" ]; then
    add=$(( (TOPUP_TO - MONEY + 999999) / 1000000 * 1000000 ))      # whole ADA, rounded up
    OUTS="$OUTS --tx-out $addr+$add"; TOTAL=$((TOTAL + add))
    note="gets $((add / 1000000)) ADA"
  fi
  if [ "$HAS_COLL" = no ]; then
    OUTS="$OUTS --tx-out $addr+$COLL_LOVELACE"; TOTAL=$((TOTAL + COLL_LOVELACE))
    note="${note:+$note and }gets a collateral coin of $((COLL_LOVELACE / 1000000)) ADA"
  fi
  echo "wallet $g: $(ada "$MONEY") ADA left for paying: ${note:-enough, nothing to do}"
  if [ -n "$note" ]; then GIVEN="$GIVEN $g"; fi
done
if [ -z "$GIVEN" ]; then echo "TOPUP not needed: every wallet has enough"; exit 0; fi

# ---- one transaction from the genesis wallet ----
UKEY=/cardano/utxo-keys/utxo1/utxo                # the key itself is read by cardano-cli only
UADDR=$(cli address build --payment-verification-key-file $UKEY.vkey --testnet-magic "$MAGIC")
read -r IN VAL < <(biggest_pure_coin "$UADDR") || true     # IN = txid#index, VAL = its lovelace
[ -n "${IN:-}" ] && [ "$IN" != null ] || { echo "the genesis wallet utxo1 has no coin that holds only lovelace"; exit 1; }
[ "$VAL" -ge "$((TOTAL + MIN_CHANGE + 1000000))" ] \
  || { echo "the genesis wallet utxo1 is too small: $(ada "$VAL") ADA, needed $(ada $TOTAL) ADA"; exit 1; }
# body FEE: output #0 is the change of the genesis wallet (see the top), then the new coins of the gateways
body() {
  # shellcheck disable=SC2086                     # OUTS is a list of arguments without spaces inside
  cli transaction build-raw --fee "$1" --tx-in "$IN" --tx-out "$UADDR+$((VAL - TOTAL - $1))" $OUTS \
    --out-file topup.raw > /dev/null
}
body 300000                                       # draft with a rough fee, only to measure
FEE=$(min_fee topup.raw)
body "$FEE"
cli transaction sign --tx-body-file topup.raw --signing-key-file $UKEY.skey --out-file topup.signed
ID=$(cli transaction txid --tx-file topup.signed | grep -o '[0-9a-f]\{64\}')
OUT=$(submit_tx topup) \
  || { echo "the top-up was refused (run it again; the genesis coin may be in use): $(echo "$OUT" | short_err | head -c 200)"
       exit 1; }
wait_settled "$ID" topup.signed || { echo "the top-up was not seen in a block: run it again"; exit 1; }
echo "TOPUP done: wallet(s)$GIVEN, $(ada $TOTAL) ADA in all, fee $(ada "$FEE") ADA (transaction $ID)"
