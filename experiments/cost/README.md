# What would one year cost a customer? (public Cardano network, 27 November 2026)

```
python3 estimate.py                   all tables
python3 estimate.py --interval 15     one reading every 15 minutes
python3 estimate.py --usd 0.30        another ADA price (or --chf)
python3 -m unittest                   tests
```

Only network fees and tied-up ADA are counted. ADA price used: **0.1488 USD = 0.1244 CHF**.

## Short answer

* **How often a site writes decides the cost.** Every transaction has a large fixed part. With 6 readings in it, one
  transaction costs 0.229 ADA, and only about 3 % of that pays for the readings.
* Writing **once an hour instead of every 5 minutes saves about 90 %**, once a day about 98 % (the data then
  reaches the chain up to a day late).
* Written daily, a sensor with one reading every 5 minutes costs about **10 CHF a year**; written every 5 minutes,
  310 to 500 CHF.

## Main table: one reading per sensor every 5 minutes, today's transaction, all data on chain

Small = 1 site with 6 sensors. Medium = 4 sites, 26 sensors (the demo). Large = 20 sites, 200 sensors.
One gateway per site. "x0.5" and "x2" = the ADA price halves or doubles.

| customer | writes every | transactions a year | metadata MB | fee ADA | USD | **CHF** | CHF per sensor | CHF x0.5 | CHF x2 |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| small | 5 min | 105,120 | 16.6 | 24,068 | 3,581 | **2,993** | 499 | 1,496 | 5,986 |
| small | hour | 8,760 | 8.3 | 2,311 | 344 | **287** | 48 | 144 | 575 |
| small | day | 730 | 7.6 | 498 | 74 | **62** | 10 | 31 | 124 |
| medium | 5 min | 420,480 | 71.2 | 96,481 | 14,356 | **11,997** | 461 | 5,999 | 23,995 |
| medium | hour | 35,040 | 36.0 | 9,363 | 1,393 | **1,164** | 45 | 582 | 2,329 |
| medium | day | 2,920 | 33.1 | 2,104 | 313 | **262** | 10 | 131 | 523 |
| large | 5 min | 2,102,400 | 519.3 | 499,078 | 74,260 | **62,060** | 310 | 31,030 | 124,121 |
| large | hour | 175,200 | 274.5 | 51,765 | 7,702 | **6,437** | 32 | 3,219 | 12,874 |
| large | day | 21,900 | 255.5 | 16,202 | 2,411 | **2,015** | 10 | 1,007 | 4,030 |

Readings a year: small 630,720, medium 2,733,120, large 21,024,000. All fees grow and shrink in proportion to the
ADA price.

### Other reading intervals (CHF a year)

| customer | 1 min: writes 5 min / hour / day | 15 min: every reading / hour / day |
|---|---|---|
| small | 3,145 / 452 / 289 | 998 / 260 / 25 |
| medium | 12,655 / 1,878 / 1,245 | 3,999 / 1,045 / 103 |
| large | 67,122 / 11,930 / 9,419 | 20,687 / 5,517 / 690 |

With a reading every 15 minutes there is nothing to write every 5 minutes: one transaction per reading time.

### Option: only a fingerprint (hash) on chain. Today's code does not do this.

| customer | hourly: CHF a year (per sensor) | daily: CHF a year (per sensor) |
|---|---|---|
| small | 246 (41) | 10 (1.7) |
| medium | 985 (38) | 41 (1.6) |
| large | 5,022 (25) | 209 (1.0) |

The company stores the data itself. What is lost: the readings **cannot be read from the chain**; if the company's
copy is lost, the fingerprint proves nothing; the contract **cannot check the readings** (today's contract does not
read them either, it only checks who signed). Hourly, this saves only 14 to 22 %, because the fixed part stays.

## Tied-up ADA and one-time fees

| customer | tied up for good while it runs | can be got back | total in CHF | setup fees ADA (CHF) | one month of fees in ADA: 5-min / hourly writes |
|---|---:|---:|---:|---:|---|
| small | 2.3 ADA | 5 ADA | 0.90 | 0.53 (0.07) | 2,006 / 193 |
| medium | 5.8 ADA | 20 ADA | 3.21 | 1.06 (0.13) | 8,040 / 780 |
| large | 24.6 ADA | 100 ADA | 15.50 | 4.04 (0.50) | 41,590 / 4,314 |

* **Receipt tokens do not pile up as coins.** Each batch spends one coin and gets one coin back, whose receipt
  counter is 1 higher (10,138 of 10,138 real transactions: 1 input, 1 output). That coin must hold 1.03 to 1.05 ADA,
  whatever the count.
* **They cannot be burned.** The contract accepts only "mint exactly +1", so that ADA cannot be freed. The code has
  no burn step. (Read from the contract source; a burn was not tried.)
* **Top-ups leave coins behind.** Each top-up adds a coin (on 27 November, wallets C to F of the test chain held 4
  coins with receipts each). Each such coin needs its own 1.05 ADA, and one below 2 ADA no longer pays. Merging coins
  by hand gets back all but one minimum; the code does not do it.
* The registry coin (the list of gateways) is tied up too: at least 1.22 ADA for 1 gateway, 3.69 ADA for 20 (this
  minimum is in the table; today's code puts 5 ADA on that coin).
* Collateral: one coin of 5 ADA per gateway, only pledged (the network asks 150 % of the fee: 0.34 to 1.33 ADA).
* Optional reference script: 0.20 ADA fee once and 3.86 ADA tied up, recoverable.

## Which lever saves most (medium customer, reading every 5 minutes)

| change | CHF a year | saves | what it takes |
|---|---:|---:|---|
| today, write every 5 minutes | 11,997 | | |
| fingerprint only, once a day | 41 | 99.7 % | new code; data not on chain |
| write once a day | 262 | 98 % | settings (`--B`, `--T`); data a day late |
| write once an hour | 1,164 | 90 % | settings; data an hour late |
| one gateway for all 4 sites (every 5 minutes) | 3,251 | 73 % | one key for all sites |
| one reading every 15 instead of 5 minutes | 3,999 | 67 % | less data |
| no contract, plain metadata transaction | 9,077 | 24 % | no on-chain check of the gateway |
| reference script | 11,028 | 8 % | new gateway code |
| declare only the script units needed | 11,839 | 1 % | setting (`EXU`) |

The savings do not add up: after writing hourly, the others save much less in CHF.

## What one transaction is

Median real batch (31 readings, 1,669 bytes, measured): contract script 693, metadata 416, signature 106, change
coin with receipts 83, redeemer 51, mint 42, three input references (payment, collateral, registry) 41 each,
collateral return 38, required signer, script data hash and metadata hash 35 each, fee, total collateral and framing
12.

* The metadata is `[1, gateway id, batch number, start time, groups]`, one group per sensor with
  `[time offset, value, sequence number]` per reading (`../pipeline/layout.py`).
* The script (688 bytes) travels **inside every transaction**; no reference script is used. The only reference input
  is the registry coin. The redeemer is the 32-byte batch hash. One receipt token is minted into the change coin.
* The gateway always declares, and pays for, 130,000 memory and 45 M steps, more than the script needs with up to
  11 gateways on the list.

| readings (6 sensors) | metadata bytes | bytes per reading | transaction bytes | mainnet fee ADA | measured on the test chain |
|---:|---:|---:|---:|---:|---|
| 1 | 46 | 46 | 1,316 | 0.224 | 1,310 bytes |
| 6 | 158 | 26 | 1,428 | 0.229 | no such batch |
| 8 | 182 | 23 | 1,452 | 0.230 | 1,441 bytes |
| 30 | 446 | 15 | 1,716 | 0.242 | 1,626 to 1,663 bytes |
| 100 | 1,286 | 12.9 | 2,556 | 0.279 | 2,306 to 2,394 bytes |
| 1,231 | 14,864 | 12.1 | 16,134 | 0.876 | most the gateway code packs (it keeps 1,500 bytes free) |
| 1,251 | 15,104 | 12.1 | 16,374 | 0.887 | most the 16,384-byte limit allows |

The computed sizes are a little larger than the measured ones because the estimate uses long numbers (time offsets,
sequence numbers). Fixed part: 1,260 to 1,266 bytes measured on the test chain, 1,270 used for mainnet (computed:
larger fee numbers); about 614 with a reference script and 245 without the contract. A reading costs about 12 bytes
in a full transaction (12.8 on average in the real batches, which also carry the batch and sensor headers).

**Script execution units** grow with the registry list, not with the batch: about 5,458 memory and 1.57 M steps per
gateway on the list (92,718 / 29.0 M at 5 gateways; 174,588 / 52.6 M at 20). The mainnet limit per transaction
(16.5 M / 10,000 M) is far away, so **size alone limits the batch**.

**Check of the formula.** With the test chain's parameters (fee = 1 per byte + script units, no fixed fee) it gives
12,415 lovelace for the 31-reading batch; 12,416 was paid (all four checked sizes: 1 lovelace apart). The mean paid
over 10,138 batches is 0.0124 ADA (the code comments say 0.0126). The public network is about 19 times dearer: fixed
fee 155,381 lovelace and 44 per byte; the script prices are the same.

## Things the code would need before a public network (found on the way, none tried there)

* Above **11 gateways** the fixed `EXU` (130,000 / 45 M) is too small. The large customer must raise it.
* The registry coin gets **5 ADA** and pays each list change from it. With 20 gateways it needs 3.69 ADA as minimum
  plus about 3.4 ADA for 19 changes: 5 ADA is not enough.
* Top-up amounts are lab values (5,000 ADA per wallet).
* A gateway waits for a block before the next batch, and a public block comes about every 20 s (epoch 670:
  7,638 blocks in 155,563 s, api.adastat.net).
* Set `--B` no higher than what fits in one transaction (about 1,200 readings): a batch that is too large is cut in
  halves, which can make up to about twice as many transactions.

## Assumptions and weak points

* One registry per customer, one gateway per site, 365 days, no resends, no failed transactions.
* Metadata is built with the gateway's real layout, with 5-byte sequence numbers, 3-byte values, 7-character sensor
  ids, a 10-character gateway id and a temperature / humidity / soil moisture mix. Other sensors change it by a few
  bytes per reading.
* Daily and hourly rows assume the gateway is set to fill transactions; hours or days of readings then wait on the
  gateway's disk, which is their only gateway copy.
* **Script units were not measured on 27 November.** They are the node's measurements of 13 November (same script
  size, 3, 10 and 50 keys), interpolated. All 251 cost model values of today's test chain equal the first 251 of
  mainnet's 350. The test chain runs protocol version 9, mainnet version 11: not tested there.
* That the units do not depend on the batch size follows from the contract (a script does not see metadata); it was
  not measured per size. All real batches, 1 to 100 readings, pass with the same declared units.
* An evaluation of new transactions with mainnet parameters on the test machine was planned and **not run** (a
  permission check refused it). No mainnet transaction was built or sent.
* The reference script variant was never run by the gateway; its units are from the 13 November measurement.
* The ADA price moves a lot and fee parameters can change by vote.
* The script was not tried on a public network (neither mainnet nor a public test network).
* `estimate.py` is written for Python 3.8; its syntax was checked for 3.8, the tests ran on 3.9 and 3.14.
* Minimum ADA values are from `cardano-cli` (same 4,310 per byte as mainnet). The registry formula matches it at 1
  and 5 keys; other list sizes are computed.

## Not included

Sensor and gateway hardware, servers and storage, a Cardano node or a paid API service, internet, development,
operation and support, buying ADA, taxes, margin. A private chain run by the company instead has no fee in real
money, but the company has to run and secure the servers itself.

## Measured and computed

| number | kind | from |
|---|---|---|
| sizes, parts and fees of real batches, 1 input and 1 output | measured | 10,138 transactions of the running test chain, 27 Nov |
| registry mint (833 bytes, its script units) and list change (402 bytes) | measured | same chain, 27 Nov |
| minimum ADA of change coin, reference script output, registry coin (1 and 5 keys) | measured | `cardano-cli`, 27 Nov |
| script units; sizes with script inside / reference script / no contract (2,289 / 1,633 / 1,264) | measured, earlier | `../contract/phase3/results/costs.csv`, 13 Nov |
| script size 688 bytes | measured | `gateway_write.plutus`, 27 Nov |
| all mainnet fees, yearly totals, locked totals, setup fees, largest batch | computed | `estimate.py` |

## Sources (read 27 November 2026)

* Mainnet parameters: `api.koios.rest/api/v1/cli_protocol_params` and `/epoch_params?_epoch_no=670` (epoch 670,
  protocol version 11). Second source for fee per byte, fixed fee, collateral and reference script price:
  <https://developers.cardano.org/docs/developers/curriculum/fundamentals/core-concepts/fees/> (updated 29 July
  2026); for script prices, cost per UTxO byte and transaction size:
  <https://cardano-course.gitbook.io/cardano-course/handbook/protocol-parameters-and-configuration-files/protocol-parameters>
  (undated); for the memory limit:
  <https://intersectmbo.org/news/lowering-minpoolcost-and-completing-smart-contract-capacity-increases> (3 August
  2026; it proposes 17.5 M, which Koios did not show yet); the step limit: the handbook above. Only the developer
  page was read for the higher reference script price above 25,600 bytes, which does not apply here (688 bytes).
* ADA price about 16:58 UTC: CoinGecko 0.148963 USD / 0.124454 CHF; Coinbase 0.148695 / 0.124225; Kraken 0.148794 USD
  (0.124350 CHF with the ECB rate 0.83572 from `api.frankfurter.app`). Used: the middle value.
