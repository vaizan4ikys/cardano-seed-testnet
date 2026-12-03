# pipeline: sensors -> gateway -> chain -> Kupo -> web page

Simulated sensors (`sensor.py`) send readings to a gateway (`gateway.py`), which writes them in batches into Cardano transactions
through the gateway-registry contract (`submit_contract.sh`). `kupo.sh` runs the Kupo indexer, `reader.py` and `server.py` read the chain
back through Kupo, and `page.html` shows it. The whole thing is started and shown by [`../demo/`](../demo/README.md).

* [The layout of the data](#cardano-metadata-rules-that-shape-the-layout) a gateway writes into one transaction, and how big it is.
  Code: `layout.py` (layout, hash, size rules), `calc_size.py` (the size table below).
* [No reading is given up on the way](#no-reading-is-given-up-on-the-way): sensor -> gateway -> batch -> chain.
* [The gateway](#the-gateway-from-sent-to-final): how it keeps every batch until it is final; `check_batches.py` checks an
  outbox against the chain.
* [The web page](#the-web-page) and its server.
* [The failure buttons](#the-failure-buttons-controlpy): stop a site's sensors, or disconnect a site from the chain. Code: `control.py`.
* [The refill button](#the-refill-button-refillpy) (`refill.py`) and [the change-a-copy button of the Check panel](#change-one-value-in-the-copy-tamperpy) (`tamper.py`).

## Cardano metadata rules that shape the layout

* Values: integers, byte strings, text strings, lists, maps. No decimal numbers (a scaled integer is used:
  2450 with scale 100 = 24.50). No true/false/null.
* One text string: at most 64 bytes. One transaction: at most 16384 bytes (mainnet value; the spec of the private chain
  sets the same, see `../../spec/README.md`).
* `cardano-cli ... --metadata-json-file` with the default "no schema" conversion: JSON integers become
  integers, JSON strings become text, lists stay lists. (From memory: in that mode a string that starts with
  `0x` followed by hex turns into a byte string. No string of this layout looks like that.)

## Layout: lists only, grouped per sensor

```
{"1000": [1, "GW01", 17, 1760000000,
          [ ["AGRI_001", 1, 100, [[0, 2450, 5], [30, 2461, 6]]],
            ["AGRI_002", 2, 10,  [[12, 625, 3]]] ]]}
```

| level | fields |
|---|---|
| batch (value of label 1000) | `[version, gateway_id, batch_no, t0, groups]` |
| group = one sensor and one kind | `[sensor_id, kind_code, scale, readings]` |
| reading | `[dt, value, seq]` |

* `version` 1. `gateway_id` text, e.g. `GW01`. `batch_no` counts the batches of this gateway.
* `t0` = smallest unix timestamp (seconds) in the batch; the time of a reading is `t0 + dt` (integer seconds).
* `sensor_id`: the full id, e.g. `AGRI_001` (an earlier 4-character short code made `AGRI_001` and `ATMO_001`
  the same, so it was dropped).
* `kind_code`: one of the 10 kinds in the table below. The unit is implied by the kind, so it is not stored.
  Codes 1-8 never change, so old batches on the chain decode as before; new kinds only get new numbers.
* `value`: integer, may be negative. `scale`: the real value is `value / scale`.
* `seq`: sequence number of the sensor (lets the web page see gaps and duplicates).
* A sensor that reports two kinds gives two groups.
* Why lists and no maps: the node may store a map in its own key order, so the bytes of a rebuilt JSON file
  could differ from the original. With lists, order is kept and the file can be rebuilt byte for byte.

The file is written compact (`separators=(",",":")`), ASCII, no newline at the end.

### The measurement kinds

| kind | code | unit | scale | normal range (`sensor.py`) | out of range (page) |
|---|---|---|---|---|---|
| temperature | 1 | °C | 100 | 10 - 35 | below -40 or above 60 |
| humidity | 2 | % | 10 | 30 - 90 | below 0 or above 100 |
| soil_moisture | 3 | % | 10 | 10 - 60 | below 0 or above 100 |
| water_use | 4 | L/min | 10 | 5 - 25 | below 0 or above 100 |
| power | 5 | kW | 10 | 80 - 120 | below 0 or above 250 |
| voltage | 6 | V | 10 | 228 - 232 | below 207 or above 253 |
| consumption | 7 | kW | 10 | 800 - 1200 | below 0 or above 3000 |
| frequency | 8 | Hz | 100 | 49.95 - 50.05 | below 49.8 or above 50.2 |
| battery_charge | 9 | % | 10 | 20 - 95 | below 0 or above 100 |
| battery_temp | 10 | °C | 100 | 18 - 32 | below -20 or above 60 |

The codes are in `layout.KINDS`, the units and limits in `reader.UNITS` and `reader.DEFAULT_LIMITS`, the normal
ranges and scales in `sensor.RANGES`. The page limits can be changed with `server.py --limits`.

### Simulated sensors: `--prefix` and `--kinds`

```
python3 sensor.py --sensors 6 --prefix SOL --kinds power,power,voltage --port 9123
```

* `--prefix` (default `AGRI`) is the start of the sensor ids: `SOL` gives `SOL_001`, `SOL_002`, ...
  `--first-id` sets the number of the first one.
* `--kinds` (default `temperature,humidity,soil_moisture`) is a comma-separated list; sensor number i takes the kind
  `kinds[i % number of kinds]`. An unknown kind is an error that lists the known ones.
* Without both options the sensors are the same as before (same ids, same kinds, same values for the same `--seed`).

### What the gateway accepts (anything else is dropped, counted, and logged once per sensor)

* Sensor id and gateway id: `^[A-Za-z0-9_.-]{1,32}$`, and not starting with `0x`/`0X` (cardano-cli would turn
  such a string into a byte string).
* Integers only (JSON true/false and decimals are refused). Cardano allows -2^64 .. 2^64-1; the gateway is
  tighter: `seq` 0 .. 2^32-1, `ts` 0 .. 2^40-1, `value` -2^53 .. 2^53 (exact in JavaScript, for the web page),
  `scale` 1 .. 10^6; `dt` is `ts - t0`, so never negative. The kind must be one of the 10 names above.
* A rejected reading never gets into a batch; the batch is checked only through this gate.

## Batch hash rule

`batch_hash = sha256(exact bytes of the metadata JSON file of the batch)`, 32 bytes (64 hex characters in the
file name `batch-<counter>-<hash>.json`). A later smart contract takes these 32 bytes as its redeemer; the web
page reads the metadata from the chain, writes it out in the same compact form (`JSON.stringify` gives the same
bytes for lists of integers and short ASCII strings) and hashes it again. The rule needs the compact form above;
any other spacing gives another hash.

## Size (run `python3 calc_size.py`)

Test data: 10 sensors per batch (ids like `AGRI_001`), sequence numbers near 1000, 20 s of readings per batch.
"CBOR" is what goes into the transaction; the JSON file is larger (about 1.75 times) but is not what is sent.
Two transaction types: a plain payment (metadata + about 300 bytes) and a contract transaction (script witness,
redeemer, collateral, required signer, reference input: about 1230 bytes besides the metadata; measured 1323-1325
bytes in total with about 95 bytes of metadata).

```
     B |      CBOR      JSON B/reading | plain tx  contract |  old-style
     1 |        38        73      38.0 |      349      1279 |        119
    10 |       229       381      22.9 |      540      1470 |       1171
    50 |       546       937      10.9 |      857      1787 |       5853
   100 |       943      1632       9.4 |     1254      2184 |      11705
   200 |      1736      3022       8.7 |     2047      2977 |      23408
   500 |      4111      7192       8.2 |     4422      5352 |      58504
  1000 |      8067     14142       8.1 |     8378      9308 |     117010
  1500 |     12027     21092       8.0 |    12338     13268 |     175520
```

* Cost of one reading: about 8 to 9 bytes (list head 1, `dt` 1-2, `value` 3, `seq` 3), more for a long-running
  sensor (`seq` above 65535 costs 5) and for large `dt`. Per group: about 15 bytes with an 8-character id.
* Capacity under 16384 bytes (the gateway option `--tx-reserve` is the room kept for everything except the
  metadata; default 1500 = contract transaction with some room):

  | reserve | 10 sensors in the batch | 50 | 200 | old-style |
  |---|---|---|---|---|
  | 300 (plain payment) | 2011 | 1940 | 1693 | 137 |
  | 1500 (default, contract) | 1859 | 1788 | 1542 | 127 |

* More coins (inputs) in the gateway wallet cost about 40 bytes each; check the reserve if a transaction uses many.
* Old-style (the older project's sample, one map with names and unit per reading, kept as a comparison): 117 bytes
  per reading, so only about 130 readings per transaction. The earlier B=100 tests were close to that limit.
* 64-byte string limit: the longest string in this layout is the sensor id (at most 32 bytes), so it never binds.
  It would matter only if many readings were packed into one long text or byte string.
* The `maxTxSize` of the private chain is set to 16384 in `../../spec/shelley-spec.json`; the gateway splits a batch if the estimate goes above it.

## Recommended default B = 100 (and T = 30 s)

At B=100 the metadata is 943 bytes. A plain transaction is about 1.3 KB (8% of the limit), a contract transaction
about 2.2 KB (13%). Either way there is large headroom, so more sensors, a longer `seq` or more coins never break the
limit. The fixed part of a transaction (about 300 or 1230 bytes) is 3 to 12 bytes per reading at B=100 (against
9 for the reading itself), and bigger batches would save most of that: at B=500 about 0.6 to 2.5 bytes per
reading. The price of a bigger B is a longer batch-fill wait (B divided by the readings per second of the
site). B=100 is also the value of the earlier load tests, so the results stay comparable. The gateway splits a batch
automatically if the estimate ever exceeds the limit.

## No reading is given up on the way

Where a reading could get lost between the sensor and the chain, and what prevents it (since 20 November 2026):

| where | before | now |
|---|---|---|
| sensor -> gateway (gateway stopped, restarting, network cut) | `sensor.py` tried 5 times, then dropped the reading | the sensor keeps every reading until the gateway confirms it; while the gateway is away the readings wait (up to 100,000, `--queue-max`) and go out when it is back |
| in the gateway, waiting for its batch (up to T seconds) | lost on a crash or `kill -9` | written to `buffer.jsonl` in the outbox (on disk) before the gateway confirms it; the next start puts it back into the buffer |
| a batch whose submit fails (node down, network cut) | moved to `dead/` after 5 tries (`--max-tries 5`): lost | tried again every `--retry` seconds until it works (`--max-tries 0`, the new default; the log shows the first 5 tries, then every 12th) |
| a batch in a replaced block | kept until final, sent again ([below](#the-gateway-from-sent-to-final)) | the same |
| a batch the contract refuses (gateway not approved, or revoked) | `dead/` | `dead/`, on purpose: refusing it is the contract's job. The readings stay in the `dead/` files, not on the chain |

* **The confirmation.** The gateway answers every reading line with one line, in order, once the reading is on disk:
  `ok` (stored), `dup` (stored before) or `bad` (not a valid reading, never stored). A reading without an answer is sent again
  after a reconnect; the gateway knows it by sensor and sequence number, answers `dup`, and stores it once.
* **What is still not covered:** a sensor that dies while its gateway is away keeps its waiting readings when it runs
  with `--queue-file PATH` and sends them after its restart (without that option they are in memory only; at the end
  it prints `N not confirmed`); a destroyed sensor machine loses them. When the store is full (`--queue-max`, default
  100,000) the oldest normal readings go first and alarm readings are kept; the gap shows in the sequence numbers.
  Also not covered: the disk of the gateway machine (until a batch is on the chain, the outbox is its only copy).
* **The check.** `check_batches.py` also checks every sensor's sequence numbers: a number missing between two numbers
  of the same sensor run is a reading that never got into a batch (`MISSING: ...`, exit code 1).
* **Tested.** Unit tests: a crash and a `kill -9` of the gateway (every sequence number of every sensor ends up in a batch,
  exactly once), the chain down for 30 tries, a sensor started before its gateway, resends. On the VM (20 November 2026,
  real chain, GW01 with 10 sensors, T = 10 s): pool 1 (node and Kupo) paused for 3 minutes; the waiting batch failed at least
  12 times, then went through; nothing went to `dead/`. `check_batches.py`: 209 batches, 20,788 readings, 0 lost, 0 twice,
  no sequence number missing. Second run on a new chain (same day, 13 minutes of sensors): `kill -9` of the gateway with 5
  readings waiting in `buffer.jsonl`; the restart 30 s later logged `5 reading(s) from buffer.jsonl put back`; pool 1 paused
  for 3 minutes again (one batch failed 12 times, then went through). The sensors: 7,816 readings confirmed, 0 not
  confirmed; `check_batches.py`: 79 batches final, 7,816 readings, 0 lost, 0 twice, no sequence number missing.

## The failure buttons (`control.py`)

Two failures can be shown on purpose, per site, with buttons in the view Overview (what they look like: [demo README](../demo/README.md#show-a-failure-the-two-buttons)).
The server writes and removes flag files in a control folder; the programs of the site look for them. `../demo/sites.sh` sets all of this up.

| part | option | effect while the file exists |
|---|---|---|
| `sensor.py` | `--pause-file <control>/<site id>.sensors-stopped` | no readings are made and **no sequence number is used up**; readings made before still go to the gateway |
| `gateway.py` | `--offline-file <control>/<site id>.offline` | readings come in and become batch files as always; nothing is submitted, no try is counted (`--max-tries`), nothing goes to `dead/`, and Kupo is not asked about settling batches (their `--missing-grace` starts again afterwards). A submit that already runs is finished |
| `server.py` | `--control-dir <control>` and `--site-outbox <site id>=<outbox>` (once per site) | switches the buttons on. Without `--control-dir` there are none and `POST /api/control` answers 404 |

* **The request:** `POST /api/control` with the header `X-CyberTel-Control: 1` and the body `{"site": "AGR-MEN-01", "action": "disconnect"}`. Actions:
  `stop-sensors`, `resume-sensors`, `disconnect`, `reconnect`. 403 without the header, 400 for a site that is not in the gateway file or an unknown action,
  500 when the file cannot be written. The answer is `{"site", "control"}`. A page of another web site cannot send that header (the browser asks the server first,
  and it does not allow it). The server has no login: whoever reaches it can use the buttons.
* **`control` in `/api/state`** (on every gateway row, only with `--control-dir`): `sensors_stopped`, `offline`, `resuming` (resumed less than 60 s ago),
  `waiting` (while offline: readings in the gateway's `buffer.jsonl` and pending batch files; null when there is no `--site-outbox` for the site) and `backlog`
  (after the reconnect: `{"state", "total", "waiting", "missing", "refused"}`).
* **The check after a reconnect:** `total` = every reading that was seen waiting while disconnected. `state` is `sending` while some of them still wait at the
  gateway, then `checking`, and `arrived` only when the chain (as the page reads it) has every sequence number of every sensor from the last one before the
  disconnect to the last one that waited. `missing` = some were refused by the contract, or are still not on the chain 180 s after the gateway sent everything;
  the check goes on. `arrived` is shown for 120 s. It means "in a block", not yet final.
* **Quiet sites:** a site that is stopped, disconnected, just resumed or catching up gets no "sends no data" and "no new batch" issues (`issues` keeps every
  other problem).
* **Limits:** what the server knows about a disconnect is in its memory. A server restarted while a site is disconnected reads the files again; one restarted
  while the readings are on their way shows nothing about them (they are still sent). A site with sensors on another machine than the server would need another
  way to carry the flags: server, gateways and sensors here share one file system.

## The refill button (`refill.py`)

The view Details has a balance column for the gateway wallets (ADA left for paying, read from Kupo) and a button **Refill balances**. It does what
`../demo/sites.sh topup` does: wallets with less than 3,500 ADA are filled up to 5,000 ADA, a missing collateral coin is made.

* **How:** the server runs on the chain host, so it starts `p1-topup.sh` inside pool 1's container with `docker exec -e P0_DIR=... <container> bash /tmp/p0-scripts/p1-topup.sh <magic>`,
  the same call that `sites.sh` makes over ssh. The genesis key stays in the container; the server and the page never see it. The script is in the container
  after `sites.sh setup` or `sites.sh topup`; if it is not, the page says so.
* **Option:** `server.py --refill` (`sites.sh start` sets it). Without it there is no button, `refill` in `/api/state` is `null` and `POST /api/refill` answers 404.
* **The request:** `POST /api/refill` with the header `X-CyberTel-Control: 1` (403 without). It starts a refill and answers at once with the status; a second click while one runs starts nothing.
* **`refill` in `/api/state`:** `{"state": "idle" | "running" | "done" | "unneeded" | "failed", "message", "lines", "finished"}`. `idle` = nothing was started since the server began;
  `unneeded` = every wallet was full, nothing was done (the page shows no box for `idle` and `unneeded`). `lines` has one text per wallet ("Vineyard: filled up
  from 1,203 to 4,998 ADA"). The balances are read from Kupo before and after the script, and again for up to 30 s after it until the filled wallets show their new money.
  "Balance" is the money left for paying: the 5 ADA collateral coin and the 2 ADA that each coin keeps are not counted, so a wallet filled to 5,000 ADA shows about 4,998.
* **Tests:** `test_server.py` (`RefillTest`, `DockerRunnerTest`, `RefillEndpointTest`) with stand-ins for Kupo and the script. Not tested: a refill on a real chain.

## Change one value in the copy (`tamper.py`)

The Check panel of the view Trust compares the gateway's saved copy of a record with the record on the chain (`record_check.py`). The button **Change one value in the copy**
makes the comparison show something: it **really changes the gateway's batch file on its disk** (the file in its outbox that Check reads). The blockchain is never touched.

* **Option:** `server.py --tamper-dir FOLDER` (`sites.sh start` sets it to `/tmp/sites-logs/tamper`). It needs `--copy-dir` (the outbox folders), and FOLDER must not be inside a `--copy-dir` or
  `--site-outbox` folder (the server exits at start with a message): a saved original there would look like a second batch. Without the option `POST /api/tamper` answers 404, `tamper` in
  `/api/state` is `null`, and the Check panel shows the buttons disabled with the text "started without --tamper-dir".
* **The request:** `POST /api/tamper` with the header `X-CyberTel-Control: 1` (403 without) and a body `{"action": "change" | "restore", "txid": "<64 hex>"}` or `{"action": "restore-all"}`.
  The answer is `{"changed": [txids]}`. 409 `not allowed: ...` when the rules below refuse, 400 for a bad body or txid, 500 when a file cannot be written.
* **Change:** the server finds the batch file of the record (only inside the `--copy-dir` folders), and refuses unless (1) the record is on the chain, (2) the file is still the original (its sha256 is that of the
  data read from the chain), (3) the gateway has finished with the batch: status `settling`, `final` or `sent`, never `pending` (a pending batch is sent again from the same file, and the gateway would
  refuse a changed one because of its hash), and (4) the record is not changed already. Then it saves the original in FOLDER (`<txid>.orig` the bytes, `<txid>.json` where it belongs) and only then changes the file:
  the value of the middle reading becomes 5 units higher, written in the compact form of the gateway. Files are written through a temporary file, so a crash leaves the old or the new bytes.
* **Restore:** the saved bytes are written back, byte for byte, and the saved copy is removed; for a record that is not changed nothing happens. **Restore all** does it for every changed record.
  The saved originals are on disk, so a restore also works after a restart of the server.
* **When it is restored by itself:** when the server starts, and when it stops by SIGINT or SIGTERM (Ctrl-C, `sites.sh stop`). After `kill -9` or a power loss the file **stays changed** until the next start or a Restore.
* **`tamper` in `/api/state`:** `{"changed": [txids whose copy is changed now]}`, or `null` without `--tamper-dir`.
* **What it proves, and what it does not:** a normal copy can be edited and nobody sees it, and the check against the chain shows the difference. It does not prove that the sensor measured right.
* **Tests:** `test_server.py` (`TamperTest`, `TamperAndGatewayTest`, `TamperEndpointTest`). Not tested: on the real VM.

## The gateway: from "sent" to "final"

`gateway.py` writes the batch files and sends them (`--submit command`, normally `submit_contract.sh`). A batch is
critical sensor data, so the gateway does not stop at "the transaction was in a block once":

* **Why.** A block can be replaced by a competing block (two pools make a block for the same slot; on the lab chain about
  6 to 7 % of the forged blocks: 59 of 1,008 in 85 minutes, 124 of 1,692 in 127 minutes, seen in the node logs). Cardano does **not** put the transactions of a replaced block back into the mempool.
  The submit command returns 0 as soon as the transaction is in a block, so without more care the batch (about 100
  readings) would be lost and nobody would notice.
* **What the gateway does** (needs `--kupo URL`; `demo.sh` passes it). It keeps the transaction id of every submitted batch
  (the last 64-hex word of the last line the submit command prints on stdout; its notes on stderr are only logged, see below), writes it into `batch-....json.tx` and sets the
  status to **settling**. Every `--confirm-interval` seconds (15) it asks Kupo about each settling batch:
  in a block: how many blocks are on top; at `--final-blocks` (60 = k) the status becomes **final**.
  Not listed by Kupo for longer than `--missing-grace` seconds (60; Kupo is normally less than a second behind the node):
  the block was replaced. The gateway logs `batch X: its transaction is no longer in the chain (block replaced): sending it
  again` and sets the batch back to **pending** (its `.tx` file stays). The checking never submits anything, so it cannot
  hold up new batches (a resend takes 10 to 100 seconds). The sender thread submits the **same file** again (same hash)
  like any other pending batch, **oldest first** (each batch spends the coin of the one before); `p1-batch.sh` sees that
  the old transaction is neither in the chain nor in the mempool and builds a new one. The sender counts failed tries like
  for a first submit (`--max-tries`). A resend that the contract refuses for good (exit 2, for example the gateway was
  revoked meanwhile) goes to `dead/`. Before a batch that was in the chain once goes to `dead/` after too many failed tries,
  the gateway asks Kupo for its last transaction; if that is in the chain after all, the batch is followed again.
* **Final never too early.** The block of a transaction is the tip block when it was first seen. If the gateway sees it
  late (after a restart, or Kupo was behind), the gateway stores the tip block of that moment, which is never older than
  the real block: "final" can only come late, never early. If the tip is too old to trust, it waits for the next round.
* **Same method as the page.** Kupo gives the slot of the transaction (`/matches/*@<txid>`), the node gives the tip block
  (`reader.DockerTip`), and the block of a transaction is the tip block when it was first seen (`reader.first_seen_block`;
  when it was seen late, `confirm.py` takes the tip block, see below). Depth = tip block - block + 1, like "n / 60" in the view Details of the page.
* **Kupo must keep spent outputs.** The change output of a batch transaction is spent by the next batch, so a Kupo that
  pruned spent outputs would make old batches look missing. `kupo.sh` starts Kupo with `--match '*'` and without
  `--prune-utxo`, so they stay (the page and `p1-batch.sh` rely on the same). As a safety net the gateway asks for the
  metadata of the slot where it saw the transaction before (Kupo keeps it) and logs a warning if that works while the outputs are missing.
* **No false alarm when Kupo or the node is the problem.** If Kupo does not answer, is not connected to the node, is more than
  30 slots behind, or the tip cannot be read, the round is skipped and logged once; nothing is concluded from it.
* **Status files** (next to `batch-NNNNNN-<hash>.json`):

  | `.status` | meaning |
  |---|---|
  | `pending` / `pending <n>` | not sent yet / failed n times (tried again until it works; only with `--max-tries N` it goes to `dead/` after N) |
  | `settling` | submitted; the transaction is in the `.tx` file; followed until final |
  | `final` | final, nothing more to do |
  | `sent` | submitted but not followed: dry mode, no `--kupo`, no transaction id in the output, or an outbox of the old gateway |

  The `.tx` file is JSON: `txid`, `slot`, `header` (block header hash), `block` (tip block when first seen) and `resends`
  (how often the batch was sent again). A restart keeps all of this: the settling batches are followed on.
* **Stopping** (Ctrl-C or SIGTERM): the readings that wait in memory (and in `buffer.jsonl`) are written as a last batch, and pending batches
  are still submitted for 20 s (`STOP_SEND`); the submit that runs then is finished. What is left stays pending
  (`N batch(es) stay pending ...: sent at the next start`). Every batch waits for a block (it spends the change of the
  one before), so a gateway that is behind (GW02 in the demo writes a batch every 5 s, about one per block) would
  otherwise need one block per waiting batch to stop; in a `--show` on the VM it once took more than 45 s.
* **Log lines:** `sent: FILE (transaction ...)`, `final: FILE (transaction ..., 60 blocks deep)`, `batch X: its transaction is no
  longer in the chain (block replaced): sending it again`, `sent again: FILE (new transaction ..., resend 1)` (only `sent: ` lines are new batches).
  `note from the submit command for FILE: ...` shows what `p1-batch.sh` said on stderr while it succeeded (the last 5
  lines), for example `the transaction was lost (not in a block, not in the mempool): sent the same transaction again`.
* **Tested on the VM** (20 November 2026, local mode). In a 2-hour run (760 batches) no batch was lost and none had to
  be sent again, although 7.3 % of the blocks were replaced ([FAQ 11](../../docs/FAQ.md)). So the resend was forced: the
  `txid` in the `.tx` file of a settling batch was replaced by a fake one while the gateway ran. 68 s later the gateway
  logged `no longer in the chain` and sent the file again; `p1-batch.sh` found the real transaction in the chain
  (`already sent`, nothing new built), the gateway logged `sent again: ... (new transaction 732d7a79ba66..., resend 1)`
  with the real id, and the batch became final. `check_batches.py`: 101 of 101 batches final, 0 lost, 0 twice.
  Two runs of `p1-batch.sh` for the same batch at once (as after a killed gateway whose first run still works in the
  container; the second started 0.2, 0.5 or 1.0 s after the first): the batch is on the chain once, the second run
  answers `already sent`. (Before `p1-batch.sh` checked this again after waiting for a block, the 0.2 s case put the
  batch on the chain twice.)
* **Options:** `--kupo URL` (default `$KUPO_URL`; without it nothing is followed and a warning is logged), `--final-blocks 60`,
  `--confirm-interval 15`, `--missing-grace 60`, `--container` and `--magic` (for the node tip, as in `server.py`).

### Did every batch reach the chain? `check_batches.py`

```
python3 check_batches.py --outbox /tmp/demo-run-XXXX/outboxA --kupo http://10.150.0.71:1442 [--gateway-id GW01] [--list]
```

Counts the batch files of an outbox: **final**, **settling** (in the chain, fewer than 60 blocks on top), **pending**
(never sent), **dead** and **LOST** (the gateway says sent, but the batch is not in the chain), with the number of readings
of each group. Exit code 1 if something is LOST. It also works on an outbox of the **old** gateway, which stored no transaction
id: a batch is found on the chain by its transaction id (new gateway), else by its hash (it is in the file name), else by
content: every reading (gateway id, sensor id, sequence number) of the file is in some batch on the chain. The depth is
the gateway's own record when there is one, else the page's estimate from the node tip and the slots (the node tip comes from `docker exec`;
without docker, from Kupo's slot, then settling/final is only approximate).

Tests: `python3 -m unittest -v` in this folder (`test_confirm.py` covers the following of batches and the checker with a fake Kupo, tip and submit step).

## The web page

`server.py` serves `page.html`, the company logo on it (`logo.png`, at `GET /logo.png`) and the data as JSON.
It keeps everything in memory and rebuilds it from Kupo at start (no database of its own).
A reader thread asks Kupo for new batches about every 2 s; a second thread asks the node for its tip every 2 s; a third reads the registry every 3 s;
a fourth reads the coins of the listed gateway wallets every 15 s.

```
python3 server.py --port 8088 --kupo http://<pool-1 container ip>:1442     # page on 127.0.0.1:8088; all options: --help
```

The server listens on `127.0.0.1` only (no login, no TLS): reach it from another machine through an ssh tunnel
(`ssh -L 8088:127.0.0.1:8088 <user>@<vm>`), then open <http://127.0.0.1:8088>. `GET /api/state` gives the data, `GET /health` a short status.
In normal use `../demo/demo.sh` (the leader demo) or `../demo/sites.sh` (the dashboard, with all the buttons) starts it with the right options.

The page has four big view buttons on the left, **Overview**, **Sensors**, **Trust** and **Details**, with the connection to the chain (state, tip block, time of the data) under them. On the right a box
"Live demo - step N of 4" appears while `demo.sh` posts a step. A button switches the view; the leader demo switches it by itself.

* **Overview (button, shown first):** a status line (one "OK. Everything works" line, or one line per site with a problem), four tiles (Sites active, Sensors live, Readings on the blockchain, Stored permanently
  = readings in final batches), a panel for Agriculture and one for Energy, the table **Sites** (sensors live, last data, readings stored, status, and with `--control-dir` the column **Test a failure** with the buttons
  Stop sensors and Disconnect), and the 5 latest records.
* **Sensors (button):** a switch on top chooses between two views.
  * **All sensors** (shown first): one card per sensor and kind, grouped by gateway, with the latest value and a small curve. A card has a badge only when the sensor
    is **Silent** or **Out of range**. **Click a card:** that one sensor's graph and numbers open above the cards, on the same page (**Close** hides it; **Compare with other sensors** opens it in Compare).
  * **Compare:** on the left every sensor with its latest value, grouped by site; click up to 6 of them. On the right one graph for each unit
    (never two scales in one graph) on a shared time axis, with the normal range of the simulator (`sensor.RANGES`) and the values under the mouse; ranges 5 min,
    30 min and all; a table with average, minimum, maximum, change, time outside the normal range, time with data, missing readings, soil time below 20 % and energy
    in kWh.
  * The view and the selection are kept in the address (`#m=all`, `#m=compare&s=VIN_001|soil_moisture,...&r=300`); older addresses (`#s=...&r=...`,
    `#VIN_001|soil_moisture`) open Compare.
  * The switch (in Compare and for one sensor with the time range buttons next to it) stays at the top while the view or the graphs scroll.
* **Trust (button):** *Who may send data?* is a table of the gateways with Approved / Not approved ("gets no receipt"), batches and readings stored, time of the last data. The page marks a gateway by comparing its
  wallet address with the registry list; it does not refuse a batch (see [KNOWN-ISSUES.md](../../KNOWN-ISSUES.md), item 1).
  *Is the stored data safe?* says how many records are final and how many are waiting (in a block, fewer than `--final-depth` blocks on top; with the time that takes,
  measured from the node tip), and rolled back ones when there are any. Below it the 8 latest records and the Check panel: **Check** next to a record compares the copy the gateway kept with the record on the chain,
  and with `--tamper-dir` the copy can be really changed and restored (see below).
* **Details (button):** cards with the chain tip, Kupo status, server time, counts and the size of the registry list; the table of the gateways (wallet address, balance with a level sign, batches, readings, receipts) with
  the button **Refill balances** (with `--refill`); the table of the 8 latest batches (a depth bar and the transaction id for each batch, **Rolled back** and warnings such as "identity mismatch" on a single batch, the
  totals final / waiting above the list).
  The level sign of a wallet is a coloured shape: green circle = enough, yellow triangle = less than 500 ADA left, red square = money for less than one day or no coin to pay with.

**A wallet that runs out of money is shown.** Every batch costs its gateway a small fee. The server reads the coins of each listed wallet through Kupo
(`/matches/<address>?unspent`, `reader.Wallets`) and uses the rules of `gw_utxos` (`../contract/in-container/p0-lib.sh`): the collateral coin (exactly 5 ADA, only lovelace)
never pays; every other coin with only lovelace and receipts does. **Low** = the money lasts less than about one day (one batch per 10 s, 0.013 ADA each, about 112 ADA);
**empty** = no coin of at least 2 ADA to pay with, or no collateral coin. Then the Overview's status line and the Sites table say so and name the command
(`./experiments/demo/sites.sh topup`). While all is well nothing is shown.

**Approved or not is read from the chain.** The registry (the list of approved gateway keys) is one coin at the administrator address that holds the registry token, with the list as its inline datum.
The server finds that coin through Kupo (`/matches/<admin address>?unspent`, then `/datums/<hash>`), turns the list into key hashes and compares them with the key hash of each
gateway's wallet address (`reader.Registry`). So the page shows a revoke or an enrol a few seconds after the transaction is in a block. If the list cannot be read, the badge says
"list unknown" and the Trust view shows the error.

The server option `--registry-dir DIR` (default `/tmp/p0n`) is the directory **inside pool 1's container** with `admin.addr`, `policy.id` and `token.hex`
(they are written by `../contract/in-container/p0-admin.sh` and `p0-registry.sh`; the server reads them with `docker exec`). `--registry-dir none` switches the registry reading off:
all badges then say "list unknown". Other options that matter: `--final-depth` (blocks until final, default 60), `--silent-after` (seconds until a sensor is silent, default 90; `sites.sh` uses 90, the leader demo 30),
`--limits` (out-of-range limits), `--gateways-file` (see below, default `gateways.json`), `--only-listed`, `--container`, `--magic`, `--receipt-policy`.

### Check a record (`/api/check`) and the history (`/api/history`)

`GET /api/check?txid=<64 hex>` gives one record twice, each read at that moment: `copy` = the batch file the gateway wrote (found through the `.tx` file next to it, or
through the batch hash in its name while there is no `.tx` file yet) and `chain` = the metadata of the transaction read from Kupo. Each side is `{"ok": true, "gateway",
"batch_no", "readings", "sha256"}` or `{"ok": false, "error"}`. The page compares them. ("Change one value in the copy" changes the file on the gateway's disk through `POST /api/tamper`, see [below](#change-one-value-in-the-copy-tamperpy); `/api/check` itself only reads.)
The server looks for copies only in the folders of `--copy-dir FOLDER` (wildcards allowed, may be repeated); `../demo/sites.sh` sets it to the outboxes of the sites
(`/tmp/sites-run-*/outbox*`). Without it (for example the leader demo, `../demo/demo.sh`) the page says that the copy is not available. A copy is also not available
after `/tmp` was emptied (a restart of the machine).
The check compares the copy with the chain. It says nothing about whether the sensor measured correctly.

`GET /api/history?range=300|1800|all&sensor=<id>|<kind>` (`sensor` 1 to 6 times) gives the graph points and statistics (`sensor_stats.py`). The range ends at the newest
reading on the chain. Statistics use every reading; a series longer than 600 points is thinned for the graph (lows and highs kept). A pause longer than 60 s counts
neither as time nor as energy. Missing readings are holes in the sequence numbers; a jump that is far larger than the elapsed time allows (or backwards) counts as a
sensor restart. Limit: with one reading per second and numbers started from the clock (`demo.sh`), a restart looks like lost readings and is counted.

### Gateway file, sites and `--only-listed`

`--gateways-file` tells the server which wallet address belongs to which gateway id. Two formats work:

```
{"GW01": "addr_test1..."}                                   old: only id -> address

{"AGR-MEN-01": {"address": "addr_test1...", "name": "Vineyard",
                "region": "Mendrisio", "sector": "Agriculture"}}   site format (sites.json)
```

In the site format `name`, `region` and `sector` are optional. They are only known to the server (the chain has only the
id). In the old format they are `null`. The id has to be the one the gateway writes into its batches.

`--only-listed`: only the gateways of the file appear in `/api/state`. Batches of other wallets, and their sensors, are left
out of the counts, the lists, the sensors and the history. Without the option everything on the chain is shown, as before.

### New fields of `/api/state`

All older fields are unchanged. New:

* `only_listed`: true or false (the option above).
* Every row of `gateways` also has `site` (display name or null), `region`, `sector`, `sensors` (sensors whose newest
  batch was signed by this gateway), `sensors_live` (of them, those that are not silent), `issues` (list of short
  texts) and `status`.
* With `--control-dir`, the rows of the listed gateways also have `control` ([the failure buttons](#the-failure-buttons-controlpy)).
* `refill`: the status of the refill button (`null` without `--refill`, see [the refill button](#the-refill-button-refillpy)). `tamper`: `{"changed": [...]}` or `null` without `--tamper-dir`.
* Every row of `gateways` also has `wallet`: null (not read yet, or not a listed gateway) or `{"state": "ok"|"low"|"empty",
  "ada": money left for paying, "seconds_left", "text", "command"}` (`text` and `command` are null when all is well).
* `status` is `issue` when `issues` is not empty, else `waiting` when the gateway has sent no batch yet, else `active`.
  A problem is one of these (in this order): an empty wallet (the text of `wallet`; a low wallet is only a warning and is not in
  `issues`); `not on the approved list` (the registry says no; not shown while the list is
  unknown); `no new batch for N s` (more than 2 x `--silent-after`); `VIN_003 (humidity) sends no data for N s`
  (a silent sensor, one text each); `SOL_002 (power) out of range: 260.0 kW` (the newest value of a sensor).
* `history`: `{"minutes": 30, "rows": [{"t": ..., "readings": n, "by_sector": {...}}, ...]}`. One row for each of the last
  30 whole minutes before the current one, oldest first; `t` is the unix time at the start of the minute; a minute
  without readings is a row with 0. It counts the readings of batches that are on the chain (not rolled back) by the
  time stamp of the reading, so a restart of the server gives the same picture. The sector is the sector of the
  batch's signer in the gateway file; a gateway without a sector counts as `Other`. All rows have the same sector keys
  (file order, `Other` last and only when it is needed).

### The `overview` block of `/api/state`

The Overview page reads its numbers from `overview`, so the page does not have to add anything up. It is made from the
newest value of each sensor (with `--only-listed` only from the listed gateways). The sensors are grouped by **kind**, not
by sector name, so it also works for the leader demo (gateways `GW01`, `GW02`, no site names): then `agriculture.sites`
lists `GW01` and `GW02`, and `energy` has `"sites": []`, `"batteries": []` and `null` values.

* `agriculture`: kinds soil_moisture, temperature, humidity, water_use.
  * `sites`: one row per gateway with such a sensor: `gateway`, `label` ("Vineyard, Mendrisio"; the gateway id when the
    file has no name), `sector`, and the averages `soil_moisture_pct`, `temperature_c`, `humidity_pct`, `water_use_lpm`
    (`null` when the site has no live sensor of that kind).
  * `soil`: one entry per soil sensor: `sensor`, `gateway`, `label`, `value`, `dry`, `silent`.
  * `dry_below_pct`: 20.0. A sensor is `dry` when its newest value is below this and it is not silent.
  * `advice`: one text per dry sensor, for example `Orchard, Magadino plain: the soil at ORC_003 is dry (14.2 %), the
    trees need water` ("the vines" for a site named Vineyard, "the trees" for Orchard, else "the plants"). It is advice,
    not an issue: it does not change the `status` of a gateway.
* `energy`: kinds power, voltage, consumption, frequency, battery_charge, battery_temp.
  * `sites`: gateways with such a sensor (`gateway`, `label`, `sector`).
  * `generation_kw` = sum of the live power sensors, `capacity_kw` = 150 kW for each power sensor (3 sensors = 450 kW).
  * `load_kw` = sum of the live consumption sensors, `load_scale_kw` = 1500 kW for each consumption sensor.
  * `voltage_v`, `frequency_hz` = averages of the live sensors; `voltage_normal` and `frequency_normal` = the normal
    range of the simulator, as `[low, high]`.
  * `batteries`: on each gateway the battery_charge sensors (by id) are paired with the battery_temp sensors (by id),
    first with first. They are named "Battery 1", "Battery 2", ... over all gateways in file order. Fields: `name`,
    `gateway`, `label`, `charge_pct`, `temperature_c`, `charge_sensor`, `temp_sensor`, `silent`. A sensor without a
    partner gives a battery where the value and the sensor id of the other one are `null`. `silent` is true when one of
    the two sensors is silent (the last values are still given).
* Averages and sums count only sensors that are not silent; a silent sensor stays in `soil` and `batteries`.
  The constants (20 %, 150 kW, 1500 kW, the normal ranges) are at the top of `reader.py`.
