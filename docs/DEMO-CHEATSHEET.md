# Demo cheat sheet (print it: the leader demo first, the dashboard talk at the end)

Sensors -> gateway -> smart contract (only approved gateways get a receipt) -> chain -> Kupo -> web page.
Two ways to show it: the **leader demo** (`demo.sh`, 2 gateways, 4 live steps, the first half of this page) and the **dashboard** (`dashboard.sh`, 4 sites with 26 sensors, buttons; the presenter's guide at the end of this page).
Full guide: [`experiments/demo/README.md`](../experiments/demo/README.md). Install: [`INSTALL.md`](INSTALL.md). Questions: [`FAQ.md`](FAQ.md).

## The commands (in the VM, folder `~/cardano-seed-testnet`)

| # | When | Command |
|---|---|---|
| 1 | once, after install | `./install.sh --check` (every line PASS) |
| 2 | no chain yet, or chain dead | `./experiments/demo/fresh.sh --yes` (new chain + contract + registry, several minutes) |
| 3 | the day before | `./experiments/demo/demo.sh` (rehearsal: the whole demo, steps 0 to 6, all PASS) |
| 4 | **5+ minutes BEFORE the talk** | `./experiments/demo/demo.sh --prepare` (preflight, page, GW01 with 10 sensors; ends with "READY"). Open the page |
| 5 | **IN the talk** | `./experiments/demo/demo.sh --show` (the 4 live steps, about 1.5 to 2 min; nobody presses a key) |
| 6 | **AFTER the talk** | `./experiments/demo/demo.sh --step 6` (clean stop; registry back to GW01 approved, GW02 not) |
| 7 | the end of the day | `./stop.sh` (removes the chain containers) |

Keep a second terminal open with the tunnel, then open <http://127.0.0.1:8088>:
Windows (PowerShell) `ssh -p 2222 -L 8088:127.0.0.1:8088 <user>@127.0.0.1`; Mac (Terminal) `ssh -L 8088:127.0.0.1:8088 <user>@<vm-address>`.
Quick health check any time: `./experiments/demo/demo.sh --step 0` (all PASS = ready). If `--prepare` complains about leftover processes: `--step 6` first.
Do not suspend the VM or let the computer sleep (Mac: `caffeinate -d` in a Terminal window).

## The live part (`--show`), step by step

The talk is 5 minutes, the live part 1.5 to 2 minutes: about 25 s per step, one or two sentences. On the left the page has four big buttons (Overview, Sensors, Trust, Details)
and on the right a box **"Live demo - step N of 4"** with 4 progress bars and one line of what is happening. **The page switches between Trust and Sensors by itself**:
you do not click and you do not need the terminal. (Before: no box; after: "Live demo finished" for 2 minutes.)

Before the talk (`--prepare`): the Overview shows "Sensors live 10 of 10", and the view Trust shows GW01 "Approved". Say a short intro: "Sensors send readings to a gateway, the gateway writes them to a blockchain, a smart contract decides who may write."

| Step | What appears on the page (by itself) | Say |
|---|---|---|
| 2 GW02 is refused (~10 s) | **Trust**: GW02 "Not approved - gets no receipt", 0 batches | "A second gateway sends, but it is not on the list. The contract refuses its batches, so they do not get onto the chain." |
| 3 Administrator approves GW02 (~25 s) | **Trust**: GW02 turns Approved. **Sensors**: a GW02 group with 5 cards (AGRI_011 ... AGRI_015) next to GW01's AGRI_001 ... AGRI_010 | "One transaction puts GW02 on the list. From now on both gateways write." |
| 4 Administrator revokes GW01 (~40 s) | **Trust**: GW01 Not approved. **Sensors**: after 30 s GW01's 10 sensors turn Silent, GW02's stay live | "GW01's batches are refused now, so its sensors go silent: that is the alarm. GW02 keeps writing." |
| 5 GW01 approved again (~20 s) | GW01 Approved; next batches go through, its sensors wake up | "One transaction and GW01 is back. The administrator controls who may write, while the system runs." |

At the end the terminal prints "the live part took N s" and everything keeps running for questions (click a sensor card for its graph; the leader demo has no Check, that is in the dashboard).
"Readings stored permanently" grows only when batches turn Final (about 5 minutes after the first batch). That is why `--prepare` runs 5+ minutes early.

## Numbers worth quoting (test chain, not mainnet)

| Number | Where it comes from |
|---|---|
| A reading is in a block after about 6 s (6.1 s average). It is final (60 blocks deep) after about 310 s (295 to 332 s, 12 transactions). | [`measurement-report.html`](measurement-report.html), section 8 |
| A batch of 100 readings with the contract is a 2,289-byte transaction with a fee of 10,536 lovelace (3 keys on the list). Without contract: 1,264 bytes, 2,263 lovelace. The test chain charges 1 lovelace per byte; mainnet is different. | [`PHASE3-RESULTS.md`](../experiments/contract/PHASE3-RESULTS.md), Part A |
| One block (65,536 bytes) holds 28 such batches. At 6.7 batches per second offered, the chain delivered 489 readings per second (median) with the median wait 11.8 s. | [`PHASE3-RESULTS.md`](../experiments/contract/PHASE3-RESULTS.md), Part B |
| A revoke is in a block after 1 to 11 s (5.5 s in the demo rehearsal). A transaction prepared before is refused. | [`PHASE0-NOTES.md`](../experiments/contract/PHASE0-NOTES.md), task 3; [`demo/README.md`](../experiments/demo/README.md), Timings |

## If something goes wrong

1. Page says "The server does not answer": wait 10 s, check that the tunnel window is open, then `curl -s http://127.0.0.1:8088/health` in the VM.
2. "Indexer unreachable" (yellow): `cd ~/cardano-seed-testnet/experiments/pipeline && ./kupo.sh start`. The page recovers by itself.
3. Block number does not move (red): run `./experiments/demo/demo.sh --step 0`. If the VM was paused more than about 15 minutes the chain is dead: `--step 6`, then `fresh.sh --yes`. Show the **Details** view or talk about the architecture while it runs.
4. "Readings stored permanently" is 0: normal in the first 5 minutes (that is why `--prepare` runs early). Show Trust: "Final: 0. Waiting: M records".
5. A step shows FAIL: read the `hint:` line below it, repeat only that step with `./experiments/demo/demo.sh --step N`. To stop at once press Ctrl-C (it also puts the registry back).

## Presenter's guide: the dashboard talk (`dashboard.sh`, 4 sites, 26 sensors)

Open <http://127.0.0.1:8088>. Click in this order; the page does not switch by itself here. Do not hurry the first step: the status line is the proof that all is well.

| # | Click | The audience sees | Say |
|---|---|---|---|
| 1 | **Overview** (first view) | status line "OK. Everything works: 4 of 4 sites, 26 of 26 sensors live, every reading reaches the blockchain"; four tiles; green Agriculture and yellow Energy panels | "Four sites, 26 sensors, every reading goes to a blockchain. Everything works." |
| 2 | Table **Sites**, column **Test a failure**: **Stop sensors** on one site, wait a moment, **Resume sensors**. Then **Disconnect** on a site, wait 20 to 30 s, **Reconnect** | at once a warning on top: "Sensors stopped by you: the site sends no data". After **Disconnect**: "Disconnected: N readings waiting at the gateway", N grows. After **Reconnect**: N counts down, then "All M readings that waited arrived on the blockchain (checked: no sequence number is missing)" | "The site loses its network. Nothing is lost: the readings wait at the gateway and arrive later." (Try a short disconnect, 1 to 2 minutes, before the talk: a long one takes long to catch up, and this is not measured on the real chain yet.) |
| 3 | **Sensors**: click one card, then the switch **Compare**, pick two or three sensors | a graph and numbers for the one sensor, then several sensors in one graph | "Every value here was read back from the blockchain, not from the sensor." |
| 4 | **Trust**: look at **Who may send data?**; then **Check** next to a record about a minute old | gateways "Approved"; "Final: N. Waiting: M records" (a record is final at 60 blocks, about 5 minutes); Check: "30 of 30 readings match the blockchain" | "Only gateways on the list get a receipt from the contract. A record is final after 60 blocks, about 5 minutes." |
| | in the Check panel: **Change one value in the copy**, then **Restore** | a red cross, the sensor, the time, "copy says X, blockchain says Y"; after **Restore** the match again | "I changed the gateway's saved file on its disk. The blockchain still has the original, so the difference shows. This shows the file was changed; it does not show that the sensor measured right." |
| 5 | **Details** | "Latest batches": every batch is a real transaction (transaction id, block, depth n / 60). "Gateways": each wallet has a green circle (enough), yellow triangle (low, below 500 ADA) or red square (almost empty, less than one day); **Refill balances** | "Every batch is a real transaction and its gateway pays a small fee. When a wallet runs low, one button fills it up." |

If a Check says "Not done: the gateway has not finished with this batch", take an older record. If Refill finds nothing to do, the page shows no note: say "all wallets are full".

**What NOT to say** (the true limits; details in [`KNOWN-ISSUES.md`](../KNOWN-ISSUES.md))
* Not "only approved gateways can write to the chain" and not "a refused gateway's data cannot reach the chain". The contract only decides who gets a receipt. Say: "the contract refuses a gateway that is not on the list". Anyone can still send a plain transaction with metadata; **the page does not yet verify who sent a batch** (item 1).
* Not "Check proves the data is true". It compares the gateway's copy with the chain. The sensors are simulated and not authenticated.
* Not "the blockchain was changed". Only the gateway's saved file is changed, and Restore puts it back.
* Not "final means safe for ever". Final = 60 blocks on this private test chain with 3 pools; it is not mainnet.
* The page has no login (it is reachable only through your tunnel). Refill on a real chain, a long disconnect and `start --new` on a real new chain are not measured or tried yet.

**Before the talk**
1. A few days early: rehearse all of it, including `./experiments/demo/dashboard.sh start --new` (it has only been tried with stand-ins, never on a real new chain).
2. **At least 30 minutes ahead,** on the Mac in the repository folder: `./experiments/demo/dashboard.sh start --new` (it asks you to type `yes`; it erases the old records). Records become final only about 5 minutes after they were written.
3. Mac on the charger, lid open, awake: `dashboard.sh start` runs `caffeinate` itself (check with `./experiments/demo/dashboard.sh status`; for anything else on the VM start `caffeinate -dims` yourself). A sleep of more than about 15 minutes kills the chain.
4. The tunnel is open and the page loads. Check: Overview says "OK. Everything works", "Sensors live 26 of 26", "Stored permanently" is above 0; Details shows green wallets (or press **Refill balances**).
5. Reset what you changed: if the Check panel shows **Restore all (N)**, press it (open a Check first; the button is in that panel). A server that stops normally restores by itself; after a hard kill a changed file stays changed until the next start or a Restore.
6. Nothing pressed in **Test a failure** (the status line has no "stopped by you" or "Disconnected"). After the talk: `./experiments/demo/dashboard.sh stop`.
