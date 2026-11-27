#!/bin/bash
# Runs INSIDE pool 1's container (fresh.sh copies it to /tmp/p0-scripts/). Funds the two demo gateways A and B:
# 5,000 ADA to pay with + a 5 ADA coin only for collateral, each (p1-topup.sh does it, from the genesis wallet).
#   P0_DIR=/tmp/p0n ./p1-fund.sh <magic>        idempotent: a wallet that has enough gets nothing
# Safe to run again at any time, also after a failure and on a chain that is in use: run later, it tops up a wallet
# that runs low. The keys of A and B are made by p0-admin.sh. It writes the file "funded" in the work dir (the
# experiment script p0-write.sh funds the wallets itself when that file is missing).
set -eu
MAGIC=${1:?usage: p1-fund.sh <magic>}
bash "${P0_SCRIPTS:-/tmp/p0-scripts}/p1-topup.sh" "$MAGIC" A B
touch "${P0_DIR:-/tmp/p0}/funded"
echo "gateways A and B are funded"
