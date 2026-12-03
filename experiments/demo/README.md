# The demo: sensor data on a private Cardano chain (presenter's guide)

This is the guide for the person who runs and presents the demo. To install everything first, see
[`docs/INSTALL.md`](../../docs/INSTALL.md) (Ubuntu VM on a Windows PC or a Mac, from nothing to a running demo).

## What the demo shows

Simulated sensors send readings to a gateway. The gateway packs them into a batch and writes the batch as metadata of
one Cardano transaction, signed with the gateway's own key. A **smart contract** (a small program on the chain, written in Aiken)
lets that transaction mint its **receipt** token only if the gateway's key is on a list, the **registry**, kept on the chain by an
administrator. A gateway that is not on the list gets no receipt, and its transaction is refused when it is submitted.
A web page reads the chain back (through Kupo, an indexer) and shows the sensors, who may send data, and how safe the stored data is.

**What the contract does not do:** it decides only who gets a receipt. It cannot read the readings and it does not stop a plain
transaction with metadata from anybody. The page stores every well-formed batch it finds under label 1000 and marks a gateway "Not approved"
by comparing its wallet address with the registry; it does not check that the batch was signed by that wallet (the address it uses is the one
the batch is paid to). See [Limits](#limits-to-say-honestly) and [`KNOWN-ISSUES.md`](../../KNOWN-ISSUES.md), item 1.

The demo proves four things:

1. **An approved gateway's data arrives** on the chain and on the page.
2. **A gateway that is not approved is refused** by the contract: the gateway program cannot get its batches onto the chain
   (the transaction is refused at submit). This is not a guarantee that no other data can be on the chain: see Limits.
3. **The administrator can revoke and enrol a gateway while the system runs**, and the page shows the change.
4. **The page notices when a sensor goes silent.**

## Files

| file | what |
|---|---|
| `demo.sh` | the demo: `--prepare` before the talk, `--show` in the talk (4 live steps), `--step 6` after; without option the whole rehearsal (steps 0 to 6) |
| `fresh.sh` | from nothing to a ready demo: new chain, contract, registry, gateway wallets. Tested end to end on 13 November 2026 |
| `remote.sh` | helper that starts/stops the demo processes, keeps a pid file, counts log lines |
| `dashboard.sh` | one command on the Mac for the presentation dashboard: `start`, `start --new`, `stop`, `status` (see [Presentation dashboard](#presentation-dashboard)) |
| `test_dashboard.sh` | test of `dashboard.sh start --new` and of the new checks of `fresh.sh`, with stand-ins instead of the VM (runs on the Mac, changes nothing real) |
| `sites.sh` | the presentation dashboard: `setup`, `start`, `stop`, `status`, `topup` for 4 named sites with 26 live sensors in all (see [Presentation dashboard](#presentation-dashboard)) |
| `in-container/p1-list.sh` | shows who is on the registry list (runs inside the pool-1 container) |
| `in-container/p1-fund.sh` | funds the wallets of gateway A and B (used by `fresh.sh`) |
| `in-container/p1-sites.sh` | makes and funds the wallets C, D, E, F of the four sites (used by `sites.sh setup`) |
| `in-container/p1-topup.sh` | gives every wallet that runs low new money, and a missing collateral coin (see [Money of the gateways](#money-of-the-gateways)) |
| `../contract/in-container/p1-enroll.sh`, `p1-revoke.sh` | administrator: add / remove a gateway on the list |
| `../pipeline/` | sensors, gateway, Kupo script, page server and the page ([README](../pipeline/README.md)) |

## How to run

### Main case: on the Ubuntu VM (local mode)

On Linux the scripts run in **local mode**: the chain, Kupo, the gateways, the sensors and the page server are all on the machine you type on.
All commands are typed in the VM terminal (or over ssh from your PC or Mac), in `~/cardano-seed-testnet`:

```
./experiments/demo/fresh.sh --yes      # only when there is no chain yet, or the chain is dead: new chain + contract + registry
./experiments/demo/demo.sh --prepare   # BEFORE the talk, 5+ minutes early: preflight + page + gateway GW01 with 10 sensors; ends with "READY"
./experiments/demo/demo.sh --show      # IN the talk: the 4 live steps one after the other (about 1.5 to 2 minutes), nobody presses a key
./experiments/demo/demo.sh --step 6    # AFTER the talk: clean stop (also after an interrupted run)
./experiments/demo/demo.sh             # rehearsal: the whole demo, steps 0 to 6, PASS/FAIL for every check
./experiments/demo/demo.sh --step 3    # only one step (starts what it needs, stops it at the end; add --keep to leave it running)
./stop.sh                              # stop the chain (removes the containers)
```

There are no pauses: `demo.sh` never waits for a key. (`--yes` is still accepted and means the same as no option.)
`--prepare` refuses to start while an earlier run is still running (the preflight reports leftover processes): run `--step 6` first.
`--show` first puts the start state back (gateway GW02 stopped and not on the list, GW01 on the list and sending); this is not counted in the live time.
At the end it prints `the live part took N s` and leaves everything running for questions.

The page is at <http://127.0.0.1:8088> **inside the VM**. Open an ssh tunnel in a second terminal window and keep it open
(`<user>` is your VM user name):

```
ssh -p 2222 -L 8088:127.0.0.1:8088 <user>@127.0.0.1      # Windows, VirtualBox (2222 = its port forwarding to the VM's ssh)
ssh -L 8088:127.0.0.1:8088 <user>@<vm-address>           # Mac, VMware Fusion (<vm-address>: hostname -I in the VM)
```

Then open <http://127.0.0.1:8088> in the browser of your PC or Mac.
In local mode `demo.sh` opens no tunnel; step 1 prints `>>> open http://127.0.0.1:8088 in the browser <<<` and the ssh command of the tunnel.
`--open` does nothing in local mode on Linux (it only works on macOS; the script says so). The page was checked through a tunnel (`http://127.0.0.1:8089` -> VM port 8088): it answered 200 and `/api/state` showed the registry as known.

Step 0 refuses to go on when a check fails and prints a hint. The rehearsal (no option) stops everything it started when it ends, also on Ctrl-C;
`--prepare` and `--show` leave everything running (stop it with `--step 6`). If the demo is interrupted between the revoke and the new approval of GW01 (steps 4 and 5), the cleanup approves GW01 again.

**Before a presentation:** make sure the chain is alive (`./experiments/demo/demo.sh --step 0`, all `PASS`). A chain that stood still for more than
about 15 minutes (VM suspended, PC asleep) is dead: run `fresh.sh --yes` (see [`docs/INSTALL.md`](../../docs/INSTALL.md)).
Run `--prepare` at least 5 minutes before the talk (earlier is fine): batches become "final" only about 5 minutes after they were written
(60 blocks of about 5 s), so the page already shows numbers under "Readings stored permanently" when the audience looks.
The day before, run the rehearsal (`./experiments/demo/demo.sh`, no option) once and check that every step says `PASS`.

### Second case: from the Mac to `seedvm` (our own setup)

On the Mac the default is `CHAIN_HOST=seedvm`: the scripts run on the Mac and drive the VM `seedvm` over ssh; the page is reached through an ssh tunnel that `demo.sh` opens.
`CHAIN_HOST=local` forces local mode, `CHAIN_HOST=seedvm` (or another ssh alias) forces ssh mode (defaults: `local` on Linux, `seedvm` on the Mac, see `experiments/demo/host.sh`). `./experiments/demo/demo.sh --open` also opens the page in the Mac browser.
Everything in the guide below is the same in both modes; only where the logs and the work folders are is different (next section).

## Presentation dashboard

### From the Mac: one command

In the repository folder on the Mac:

```
./experiments/demo/dashboard.sh              # start (the same as: dashboard.sh start)
./experiments/demo/dashboard.sh start --new  # the same, but build a NEW chain first (erases the old one; asks)
./experiments/demo/dashboard.sh stop         # stop the sites, close the tunnel, let the Mac sleep again
./experiments/demo/dashboard.sh status       # is the Mac kept awake, does the VM answer, chain, sites, page
```

`start` does this, in this order (running it a second time is harmless):

1. Keeps the Mac awake (`caffeinate`) until `stop`. It warns when the Mac runs on battery: plug in the charger and keep the lid open.
2. Starts the VM `seedvm` (no window) when it does not answer.
3. Copies the code (the files git tracks) to the VM. Nothing is deleted there; results folders and `gateways.json` are left alone.
4. Uses the running chain. A new one is built only when there is no chain, it stands still or it has no registry, or when you ask for it
   with `--new` (see [A new chain](#a-new-chain-start---new)). Before that it says why and asks you to type `yes`.
5. Sets up and starts the four sites (`sites.sh`; skipped when they already run and are healthy), opens the ssh tunnel and the page in the browser.
   A gateway wallet that runs low is topped up, also when the sites already run (`sites.sh topup`; nothing is stopped).

The last line says how far the VM clock is from the Mac clock (measured, to about 1 s).

#### A new chain: `start --new`

`./experiments/demo/dashboard.sh start --new` (or only `--new`) builds a new chain **even if the running one is alive**, and then goes on like `start`.
Use it when the VM clock is behind: the clock falls behind while the Mac sleeps, and only a new chain sets it again.

**Before the presentation: run it at least 30 minutes ahead, and rehearse it a few days early.** Records become "final" only about 5 minutes
after they were written, and the rehearsal leaves time to fix a problem. After it, do not let the Mac sleep (`start` keeps it awake until `stop`).

* **What is erased:** the old test records (the whole old chain), its keys (administrator and gateway wallets) and its registry. Readings
  that still wait to be sent are deleted too. The VM clock is set from the Mac clock.
* **First it checks, then it asks.** Checked: the VM answers; free disk on the Mac and on the VM (6 GB each); `python3` on the Mac; on the VM
  docker, `docker compose`, seed-emulator, Aiken, Kupo, `sudo` without a password (clock, firewall rule) and that no earlier build still
  runs; the page port on the Mac is free or held by our own tunnel (`fresh.sh --check` does all but the last one). Then you type `yes`
  (`--yes` skips the question). If a check fails, or you do not type `yes`, no site is stopped and nothing is erased (the code on the VM
  has been updated by then, as in every `start`).
* **If it stops half way,** the `STOP:` line says what to run. Both `start --new` and `start` recover: `start` asks to build a new chain
  when the half-built one cannot be used, and finishes it (`fresh.sh --from 8`, nothing erased) when it runs and has its registry but the
  last steps did not pass. `fresh.sh` keeps the note `~/fresh-unfinished` on the VM until its last step has passed.

**New code while the sites run:** `start` copies it but leaves running, healthy sites alone, so the old programs go on (only the page file is new).
Run `./experiments/demo/dashboard.sh stop` and then `start` (or `sites.sh stop` and `sites.sh start`). No batch is left behind: see step 2 below.

When something goes wrong, the line that starts with `STOP:` says what to do.
After `stop` the chain and the VM keep running, but **the chain dies if the Mac sleeps for more than about 15 minutes** (the next `start` then asks to build a new one).
The VM file is expected at `~/Virtual Machines.localized/fourth.vmwarevm/fourth.vmx` (another one: `VMX=/path/to/file.vmx ./experiments/demo/dashboard.sh`).

Tested on 26 November 2026 against `seedvm` on a chain that was already running: `start` (also a second time, and again after
`stop`), `status` and `stop` worked, and the page showed 4 sites and 26 live sensors. **Not tested on the real VM:** starting a
switched-off VM, building a new chain through this command (with or without `--new`), finishing a half-built chain and the
clock line (only tried with stand-ins; `./experiments/demo/test_dashboard.sh` repeats that for the new chain).

### What it shows

This is a second way to show the system: a dashboard with four named sites (two in Agriculture, two in Energy), 26 live sensors (the solar plant has 8, with two batteries),
all running until somebody stops them. It uses the same chain, contract and Kupo as the leader demo, but its own wallets (C, D, E, F)
and its own folder for logs (`/tmp/sites-logs`). **It does not run at the same time as `demo.sh`**: each of them refuses to start while the other one runs.

| wallet | site | region | sector | sensors |
|---|---|---|---|---|
| C | `AGR-MEN-01` Vineyard | Mendrisio | Agriculture | `VIN_001` to `VIN_006` |
| D | `AGR-MAG-01` Orchard | Magadino plain | Agriculture | `ORC_001` to `ORC_006` |
| E | `ENE-LUG-01` Solar plant | Lugano | Energy | `SOL_001` to `SOL_008` (3 power, 1 voltage, battery 1 = `SOL_005` charge + `SOL_006` temperature, battery 2 = `SOL_007` + `SOL_008`) |
| F | `ENE-BEL-01` Substation | Bellinzona | Energy | `SUB_001` to `SUB_006` |

The id is what goes on the chain. The name, region and sector are only in the site file `experiments/pipeline/sites.json` (the page reads it; git does not track it).

The steps below are what `dashboard.sh` does, one by one. All commands are typed in `~/cardano-seed-testnet` on the VM (local mode). From the Mac, `./experiments/demo/sites.sh` drives `seedvm` over ssh like `demo.sh` does.
`--dry-run` after any command prints the commands that would run and changes nothing.
Tested on 20 November 2026 on the VM in local mode (setup, start, status, stop, and the leader demo next to it), and on 26 November 2026 from the Mac (setup, start, stop, tunnel, through `dashboard.sh`).

1. **Set up, once per chain** (safe to repeat): `./experiments/demo/sites.sh setup`.
   It makes and funds the wallets C to F (one transaction: 5,000 ADA to pay with and 5 ADA of collateral each, see [Money of the gateways](#money-of-the-gateways); collateral is a deposit that the chain
   asks for in transactions that run a contract), puts them on the registry list (the list of approved gateways, kept on the chain) and writes `sites.json`.
   It waits for blocks (one funding and four registry changes): expect a few minutes. Not measured yet.
   After `fresh.sh` (a new chain) run it again: the old wallets and `sites.json` belong to the old chain.
2. **Start**: `./experiments/demo/sites.sh start`.
   It checks the chain, Kupo, the registry list, the ports and that no leader demo runs; then it starts the page server, 4 gateways and 4 groups of sensors (6, 6, 8 and 6 = 26 sensors). The number of sensors of each site is in `SITE_TABLE` at the top of `sites.sh`.
   It ends with `READY` and the address of the page. Everything keeps running. Start it 5+ minutes before the talk: batches become "final" about 5 minutes after they were written.
   While the last run still has batches that are not final (waiting ones, or ones in a block with fewer than 60 blocks on top), its folder of outboxes is used
   again, so those batches are sent and followed (`the last run's folder is used again: N batch(es) ...`). This happens only when the chain lists a transaction
   of that run; after a new chain a new folder is made and the old batches stay where they are.
3. **Open the page**: <http://127.0.0.1:8088> inside the VM. From your PC or Mac open an ssh tunnel in a second terminal window (the same as for the leader demo):
   `ssh -L 8088:127.0.0.1:8088 <user>@<vm-address>` (VirtualBox: `ssh -p 2222 -L 8088:127.0.0.1:8088 <user>@127.0.0.1`).
   In Mac mode `sites.sh start` opens the tunnel itself (`sites.sh tunnel` opens it again, `sites.sh tunnel-stop` closes it).
4. **Look**: `./experiments/demo/sites.sh status` shows the processes, the chain tip, the last batch of each site and the state of each site on the page.
5. **Stop**: `./experiments/demo/sites.sh stop`. It first releases the page's buttons (so a disconnected gateway may send again). Then the sensors stop, then the
   gateways (they send for about 20 s more), then the page server. This takes up to a minute. Batches that are still waiting stay on disk and are sent at the next `start`.

Logs are in `/tmp/sites-logs/<server|gwC..gwF|sensorsC..sensorsF>.log`, the outboxes in `/tmp/sites-run-<time>/` (on the chain host).
Each sensor group also keeps its waiting readings in `/tmp/sites-logs/queue-<C..F>.jsonl`. The file has the same name in every run, so readings that waited while a gateway was away are delivered after a restart.
`fresh.sh` (a new chain) deletes these files, so that no old readings are sent to the new chain. After a new chain made by hand (`run.sh`) delete them yourself (`rm -f /tmp/sites-logs/queue-*`).
Everything in `/tmp` is lost when the VM restarts, waiting batches included.
If a site does not show up: `tail -20 /tmp/sites-logs/gwC.log` (and the same for D, E, F). A leader demo that is still running blocks `start` (`./experiments/demo/demo.sh --step 6` stops it).

### Show a failure: the two buttons

In the view **Overview**, table **Sites**, column **Test a failure**, every site has two buttons. They work only with the sites of `sites.sh` (the leader demo has none).

| button | what happens | what the page says | undo |
|---|---|---|---|
| **Stop sensors** | the sensors of the site fail: they make no readings. The gateway runs on | at once: "Sensors stopped by you: the site sends no data". After about 90 s its sensors are silent and show "no data" | **Resume sensors**: new readings in about 20 s. Nothing is counted as lost (no sequence number is used up while stopped) |
| **Disconnect** | the site loses its network: sensors and gateway go on, the gateway keeps the batches and sends nothing to the chain | at once: "Disconnected: N readings waiting at the gateway"; N grows | **Reconnect**: "Reconnected: N readings waiting at the gateway, of M" counts down, then "All M readings that waited arrived on the blockchain (checked: no sequence number is missing)" for 2 minutes |

* N is counted from the gateway's own files (its buffer and its unsent batch files). It is never estimated.
* A batch that was being sent at the moment of the click still arrives: N can go down once right after **Disconnect**.
* "All arrived" is said only after the check: none of the waiting readings is at the gateway any more, and the chain has every sequence number of every sensor from the
  disconnect to the last waiting reading. If readings were refused by the contract, or are not on the chain after 3 minutes, the page says that instead.
* After the reconnect the gateway sends one batch per block, oldest first, while new batches keep coming (one every 10 s). So a long disconnect takes a long time to catch
  up. On the real chain this is not measured yet: try a short one (1 to 2 minutes) before the talk. While it catches up, the newest values on the page are old ones.
* How it works: the server writes a file into `/tmp/sites-logs/control` (`<site id>.sensors-stopped`, `<site id>.offline`); `sensor.py --pause-file` and
  `gateway.py --offline-file` look for it. Removing the file by hand has the same effect as the second button. `sites.sh status` names the buttons that are on.
* The server changes something only for a `POST /api/control` with the header `X-CyberTel-Control: 1`, for a site of `sites.json`. Like the page itself it listens on
  `127.0.0.1` only and has no login: whoever can open the page (through the ssh tunnel) can press the buttons.
* Tested on the Mac with the real programs and a stand-in for the chain, not yet on the VM.

### Money of the gateways

Every batch is a transaction, and its gateway pays the fee: about **0.0126 ADA** (test ADA of the private chain, no real value).
A site writes one batch every 10 s, so about 8,640 a day and **about 3,050 ADA in 4 weeks**.

* Each wallet (A to F) gets **5,000 ADA** (about 6 weeks of continuous running) and one **collateral coin of exactly 5 ADA**, which is
  never used to pay. The money comes from the genesis wallet `utxo1` of the chain.
* **Top up:** `./experiments/demo/sites.sh topup`, also while the sites run. A wallet with less than 3,500 ADA (more than 4 weeks) is
  filled to 5,000 ADA, a missing collateral coin is made, a wallet that has enough gets nothing. `sites.sh setup`, `fresh.sh`
  and `dashboard.sh start` do the same by themselves. `sites.sh start` does not, and **nothing tops up while the sites just run**.
* **Refill balances (button on the page, view Details):** the same as `sites.sh topup`. The page server runs `p1-topup.sh` inside the pool-1 container with `docker exec`, so the genesis key stays in the container.
  It needs `--refill` (`sites.sh start` sets it) and the script in the container (`sites.sh setup` or `sites.sh topup` copies it; the page says so when it is missing). It reads the balances before and after and shows
  what was filled up; it takes about a minute. Tested with stand-ins for Kupo and the script, **not on a real chain**.
* **Warning on the page:** when a wallet has less than about one day left, or is empty, the status line and the Sites table say so
  and name the command. In the view Details every wallet has a level sign (green circle, yellow triangle below 500 ADA, red square when it is almost empty or empty).
* **Empty wallet:** the gateway log says `NO MONEY: wallet C ... Run: ./experiments/demo/sites.sh topup`. The gateway keeps its
  batches and tries again, so after the top-up they are all sent (oldest first; a long queue needs a while to empty, and until
  then the newest values on the page are old).

## Settings (environment variables)

| variable | default | meaning |
|---|---|---|
| `DEMO_T` | 5 | gateway batch time in seconds |
| `DEMO_B` | 100 | readings per batch (a batch goes out when it has B readings or after T seconds) |
| `DEMO_HOLD` | 3 | `--show`: seconds between two live steps, to look at the result |
| `DEMO_SILENT` | 30 | the page marks a sensor silent after this many seconds without a new reading from the chain (the server's own default is 90) |
| `PORT` | 8088 | page port (use another one if 8088 is busy, for example `PORT=8089 ./experiments/demo/demo.sh`) |
| `DEMO_CLOCK_STRICT` | 0 | `1` turns a clock difference between your machine and the chain machine into a FAIL (only for the Mac mode) |
| `SEED_EMULATOR` | `~/seed-emulator` | where the SEED Emulator clone is |
| `SEED_PYTHON` | `~/seed-venv/bin/python3` if it exists, else `python3` | the Python that runs seed-emulator (`run.sh`, preflight) |
| `AIKEN`, `KUPO_BIN` | in `~/tools` | paths of the Aiken and Kupo programs |
| `CHAIN_HOST` | `local` on Linux, `seedvm` on the Mac | where the chain runs |

## Where the logs and files are

On the machine that runs the chain (the VM in local mode, `seedvm` in Mac mode):

* Logs: `/tmp/demo-logs/<server|gwA|gwB|sensorsA|sensorsB>.log`
* Outboxes (batch files, and `dead/` for refused batches): `/tmp/demo-run-<time>/outboxA`, `outboxB` (not in the repo)
* The page server asks the registry coin through Kupo; it needs the files of the administrator in the container (`/tmp/p0n`)

## The page

Open it in the browser. It keeps no data of its own: everything is read from the chain through Kupo about every 2 seconds.

**Layout:** on the left four big buttons, **Overview**, **Sensors**, **Trust** and **Details**, and under them the chain status (connected, block number, time of the data).
On the right the box **"Live demo - step N of 4"** (only while a demo runs) with 4 progress bars, the title of the step and one line of what is happening right now. `demo.sh` posts this text to the page.
During the live steps the page **switches to the matching view (Trust or Sensors) by itself**, so the presenter does not need to click or to look at the terminal.
When no demo runs the box is hidden; after `--show` it says "Live demo finished" for 2 minutes. You can still click the buttons at any time.

**View Overview** (the first view, fills the whole screen without scrolling)

| part | meaning |
|---|---|
| Status line | one line "OK. Everything works: ..." when all sites are fine; otherwise one line for each site with a problem (for example "SUB_004 sends no data for 95 s") |
| Four tiles | Sites active, Sensors live (a new reading in the last `DEMO_SILENT` seconds, for example "10 of 10"), Readings on the blockchain, Stored permanently (readings in batches that are **final**: 60 blocks deep, so nobody can change them any more; it starts to grow about 5 minutes after the first batch) |
| Agriculture (green) | for each site: soil moisture, temperature, humidity, water use (only what the site has); a bar for each soil sensor with a dashed line at 20 %; a blue line "... needs water" for each dry sensor |
| Energy (yellow) | solar generation and substation load as filling bars, the two batteries (charge and temperature), grid voltage and frequency with their normal band. In the leader demo (gateways GW01 and GW02, no site names) there are no energy sensors: the panel is hidden |
| Sites | one row for each gateway: sensors live, last data, readings stored, status OK / Issue / Starting. With `sites.sh` also the buttons **Stop sensors** and **Disconnect** (see [Show a failure](#show-a-failure-the-two-buttons)); narrow windows leave out "readings stored" |
| Latest records | the 5 newest batches on the chain: time, site, readings. Click it to open Details |

In the leader demo the sites are called GW01 and GW02. The gateways on the registry list ("Approved") are shown in the view Trust.

**View Sensors** (for everyone)

A switch on top chooses between two views. It stays in sight while the view scrolls; in Compare the time range buttons are next to it and stay too.

* **All sensors** (shown first): cards grouped by gateway, with "N of M sensors live". Each card is one sensor: the latest value and a small curve. A card has a
  badge only when something is wrong: **Silent** (no new reading for more than the silent limit: `DEMO_SILENT` in the leader demo, 90 s in the dashboard) or **Out of range**.
  **Click a card:** that one sensor's graph and numbers open at the top of the same page (time range buttons next to the switch, **Close** to hide it). **Compare with other sensors** in that box
  opens it in Compare. Approved / Not approved is shown in the view Trust.
* **Compare**: several sensors in one graph. Pick up to 6 sensors in the list on the left. One graph for each unit (never two scales in one graph) with the normal range, the values under the mouse, ranges **5 min**, **30 min**,
  **All**; below the graphs a table: average, minimum, maximum, change, time outside the normal range, missing readings, soil time below 20 %, energy in kWh.
* The view and the selection stay after a reload (they are in the address).
* Every value in this view was read back from the blockchain, not from the sensor.

**View Trust** (for the questions "can I believe this?")

* **Who may send data?** A table of gateways: **Approved** or **Not approved** (with "gets no receipt"), batches stored, readings stored, time of the last data. The approved list is stored on the chain, read through Kupo every 3 seconds.
  The page marks a gateway by comparing its wallet address with that list. A gateway that is not approved gets no receipt from the contract, so the gateway program cannot get its batches onto the chain.
  The page itself does not refuse anything: it stores every well-formed batch it finds (see [Limits](#limits-to-say-honestly)).
* **Is the stored data safe?** "Final: N. Waiting: M records". A record is **final** when 60 blocks are on it (about 5 minutes). 60 counts blocks, M counts records, so M can be far above 60. "Rolled back" appears only when it happened.
  Under it the **latest records** (the 8 newest; the list holds still while the mouse is on it) and the Check panel.
* **Check a record** (needs the copy folders of `sites.sh`, see [Server options](#server-options-for-the-page)): press **Check** next to a record. The server reads the batch file the gateway saved on its disk and the same record from the chain (read again at that moment):
  "30 of 30 readings match the blockchain", and the fingerprints (sha256) of both.
  * **Change one value in the copy** really changes the gateway's saved file on its disk: the middle reading becomes 5 units higher. The original is saved first in the tamper folder (`/tmp/sites-logs/tamper`, outside the gateway's folders).
    The blockchain is not touched. **Check again** (it runs by itself after the change) shows a cross, the sensor, the time, "copy says X, blockchain says Y".
  * **Restore** puts the saved original back, byte for byte. **Restore all (N)** appears while any copy is changed.
  * **Rules** (the server refuses otherwise, and the page says why): the record is on the chain; the file is still the original (its bytes are what the chain has); the gateway has finished with the batch (status settling, final or sent, never pending,
    because a pending batch is sent again from that file); a record that is changed already must be restored first.
  * **When a changed file is put back by itself:** when the server starts and when it stops normally (Ctrl-C, SIGTERM, `sites.sh stop`). After a hard kill (`kill -9`, power loss) the file **stays changed** until the next server start or a Restore.
    The saved originals are on disk, so Restore also works after a restart. Without `--tamper-dir` the two buttons are shown but disabled.
  * **What it shows:** a normal copy of the data can be edited and nobody sees it, and the blockchain exposes it at once. **What it does not show:** it does not prove that the sensor measured right, and it does not change the blockchain.

**View Details** (technical, "every record on the chain")

* **System:** cards with the chain tip, Kupo status, server time, batches and readings, number of keys in the registry.
* **Gateways (technical):** name, wallet address, balance in ADA with a level sign, batches, readings, last batch seen, receipts (a receipt is a token that only an approved gateway can mint, one per batch).
  The level sign is a coloured shape: green circle = enough, yellow triangle = low (less than 500 ADA, a few days), red square = almost empty (money for less than one day, about 110 ADA) or empty (no coin to pay with, or no collateral coin). The word is in the tooltip.
  With the refill button, a line of text appears below the table for each yellow or red wallet.
* **Refill balances** (only when the server runs with `--refill`): see [Money of the gateways](#money-of-the-gateways). The button is disabled while a refill runs; the note under it says what was filled up ("Vineyard: filled up from 1,203 to 4,998 ADA"). When all wallets are full the page shows no note.
* **Latest batches (technical):** one row per batch, the 8 newest: gateway (signer), batch number, readings, seen, block, depth bar (n / 60), transaction id (first 10 characters, the whole id in the tooltip), warnings
  (for example a batch that says it is from another gateway than the address it is paid to). Every batch is a real transaction on the chain.

### Server options for the page

`sites.sh start` starts the page server (`experiments/pipeline/server.py`) with all of these options. `demo.sh` (the leader demo) uses none of them, so there is no Check, no failure buttons, no refill and no change of a copy:

| option | what it switches on | without it |
|---|---|---|
| `--copy-dir '/tmp/sites-run-*/outbox*'` | **Check**: the folders with the gateways' batch files | the check says the copy is not available |
| `--control-dir`, `--site-outbox ID=FOLDER` | the **Stop sensors** and **Disconnect** buttons (flag files) | no failure buttons |
| `--refill` | the **Refill balances** button and `POST /api/refill` | no button (hidden), the endpoint answers 404 |
| `--tamper-dir /tmp/sites-logs/tamper` | the real **Change one value in the copy**, **Restore**, **Restore all** and `POST /api/tamper` | the Check panel shows the buttons disabled; the endpoint answers 404 |

`--tamper-dir` needs `--copy-dir` and must not be inside a `--copy-dir` or `--site-outbox` folder (the server exits with a message otherwise).
The three POST endpoints (`/api/control`, `/api/refill`, `/api/tamper`) change something only with the header `X-CyberTel-Control: 1` (403 without it). Like the page, the server listens on `127.0.0.1` only and has no login.
Details: [`../pipeline/README.md`](../pipeline/README.md).

## What to say, step by step

The whole presentation is 5 minutes; the live part is about 1.5 to 2 minutes. That leaves about 25 seconds for each of the 4 live steps: say one or two sentences, then let the page speak.

### Before the talk (5+ minutes early)

`./experiments/demo/demo.sh --prepare` runs step 0 (preflight: the chain makes blocks, the indexer is caught up, the clock is right, the registry has GW01 on it and GW02 not)
and step 1 (the page server, in Mac mode the ssh tunnel, gateway GW01 approved, 10 sensors). It ends with `READY ...`.
Open the page. *You should see:* "Connected" in the left column, the Overview with "Sensors live 10 of 10", GW01 "Approved" in the view Trust, no box "Live demo".
Leave it alone: after about 5 minutes the first batches are "Final" and "Readings stored permanently" shows a number.
(A fresh chain has no old sensors; sensors from earlier runs turn Silent after 30 s.)

### In the talk: `./experiments/demo/demo.sh --show`

Start it in the terminal, then look at the page: it moves by itself and the box "Live demo - step N of 4" tells what happens. Nobody presses a key.
A short intro before you start (the first seconds are the start state being put back, not counted): "Sensors send readings to a gateway; the gateway writes them to a blockchain; a smart contract decides who may write. The page reads everything back from the chain."

| Step | What the page shows by itself | What to say (short) |
|---|---|---|
| 2 GW02 is refused (~10 s) | switches to **Trust**: GW02 "Not approved - gets no receipt", 0 batches; GW01 sends | "A second gateway starts sending, but it is not on the list. The contract refuses its batches, so they do not get onto the chain." |
| 3 The administrator approves GW02 (~25 s) | **Trust**: GW02 turns **Approved**. Then **Sensors**: a second group with 5 sensors (AGRI_011 ... AGRI_015) next to GW01's AGRI_001 ... AGRI_010 | "One transaction puts GW02 on the list, stored on the chain. From now on both gateways write." |
| 4 The administrator revokes GW01 (~40 s) | **Trust**: GW01 turns **Not approved**. **Sensors**: after 30 s GW01's 10 sensors turn **Silent**; GW02's stay live | "The administrator removes GW01. Its batches are refused now, so the page stops hearing from its sensors: the silent alarm. GW02 is not affected." |
| 5 GW01 is approved again (~20 s) | GW01 **Approved**; its next batches go through and its sensors wake up (**Live**) | "One transaction and GW01 is back; its sensors are live again. The administrator controls who may write, while the system runs." |

Between the steps there is a 3 s hold (`DEMO_HOLD`). At the end the terminal prints `the live part took N s`; the page shows "Live demo finished" and everything keeps running.
Use the time for questions: click a sensor card in the view Sensors (its graph and average open at the top), show the view Trust, or look at Details.
(**Check** in Trust compares the gateway's copy with the chain; it needs the copy folders that only `sites.sh` gives the server, so it does not work in the leader demo.)
Do not say that nobody else can write to the chain: see [Limits](#limits-to-say-honestly).
"Readings stored permanently" grows only when batches turn final (60 blocks, about 5 minutes) - that is why `--prepare` runs early.

### After the talk

`./experiments/demo/demo.sh --step 6`: "Everything the demo started is stopped; the registry is back to GW01 approved, GW02 not."

## Timings

The table below was measured with the **old 6-step flow** (batch every 10 s, silent after 40 s, one pause per step, with the old step "one sensor goes silent").
The new live part (`--show`, batch every 5 s, silent after 30 s) is designed for 1.5 to 2 minutes; measured on 19 November 2026 on an Ubuntu 20.04 arm64 VM (2 CPUs, 4 GB RAM), local mode: 1 min 48 s, 1 min 29 s and 1 min 6 s in three runs, all steps PASS (the time depends on when the next blocks come). Per step: 2 refused 7-8 s, 3 approve GW02 9-25 s, 4 revoke GW01 32-49 s (the 30 s silent limit), 5 approve again 4-28 s; `--prepare` 25-60 s; `--step 6` 14-44 s.
With the resending and the wait for one more block on each registry change (20 November 2026, same VM, local mode, 10 `--show` runs one after the other, all steps PASS): 80 to 96 s, 89 s on average; per step: 2 refused 7-8 s, 3 approve GW02 10-25 s, 4 revoke GW01 33-40 s, 5 approve again 15-23 s. No transaction had to be sent again in these runs. A `--show` that follows an earlier one first revokes the earlier GW02 (12 to 50 s more, not counted in the live time); after `--prepare` this is not needed.

Rehearsal on the live chain, 12 November 2026, Mac mode, 10 sensors, B=100, T=10 s:

| step | seconds | what takes the time |
|---|---|---|
| 0 preflight | 4-7 | waits for one new block (about every 5 s on average) |
| 1 page | 3-4 | |
| 2 gateway A | 39-45 | 3 batches, one per 10 s, each a few seconds from submit to block |
| 3 gateway B | 30-31 | 2 refused batches (the old flow; the new flow is timed above) |
| 4 revoke / enrol | 57-72 | revoke in a block 5.5 s, silent after about 15 s more, enrol 0.8-1.9 s (1.4-6 s measured by hand), new batches after about 18 s |
| 5 silent sensor | 63-79 | 20 s until the sensor stops + batch time + 40 s silent limit |
| 6 stop | 3-22 | gateways write out their last batch |

Whole old demo without pauses: about 4-5 minutes.

The same rehearsal in local mode on an Ubuntu 20.04 arm64 VM with 2 CPUs and 4 GB RAM (19 November 2026, old flow, `demo.sh --yes`, all steps PASS, 5 min 15 s in total):
step 0 4 s, step 1 1 s, step 2 102 s, step 3 29 s, step 4 78 s, step 5 71 s, step 6 30 s. Steps 2 and 4 to 6 are slower than in the table above (Mac mode).

## If something goes wrong during the presentation

Stay calm: nothing here can damage the chain. The quick answers:

| What you see | What to do |
|---|---|
| The page shows a banner "The server does not answer" | Wait 10 s. If it stays: is the tunnel window still open? Reopen it. Check in the VM: `curl -s http://127.0.0.1:8088/health` |
| Page shows "Indexer unreachable" (yellow banner) | Kupo stopped: `cd ~/cardano-seed-testnet/experiments/pipeline && ./kupo.sh start`; the page recovers by itself |
| "Blockchain not reachable" in red, block number does not move | The chain stands still. Say so, run `./experiments/demo/demo.sh --step 0` in another window to see why. If it is dead (VM was paused): `./experiments/demo/demo.sh --step 6`, then `./experiments/demo/fresh.sh --yes` takes several minutes: show the **Details** view or the architecture while you wait |
| Sensors do not show up after `--prepare` | Batches come every 5 s, give it 30 s. Check `tail -20 /tmp/demo-logs/gwA.log` |
| A step shows `FAIL` | Read the `hint:` line below it. The script goes on with the next step; you can repeat a single step with `./experiments/demo/demo.sh --step N`. `--prepare` that says the preflight found leftover processes: run `--step 6` first |
| The live box on the page does not move | Look at the terminal: is `--show` still running? The box only follows `demo.sh`; the views still work by clicking the buttons |
| The views look empty / "No batches on the chain yet" | The chain is new and nothing was sent yet. Run `--prepare` and wait one minute |
| "Readings stored permanently" stays at 0 | Normal in the first 5 minutes: batches turn final only 60 blocks (about 5 minutes) after they were written. Show **Trust**: "Final: 0. Waiting: M records ...". Run `--prepare` 5+ minutes before the talk so that the first batches are final |
| You must stop at once | Ctrl-C in the demo window: it stops everything it started and repairs the registry list. Or `./experiments/demo/demo.sh --step 6` |

## What to do on a FAIL (details)

* **Chain stalled** (step 0: "tip not advancing"): `NET=1 ./scripts/check.sh` (all pools should show the same tip); `docker ps | grep Pool` (about 35 containers).
  If it does not come back: `./experiments/demo/fresh.sh --yes` (new chain, takes minutes).
* **Kupo behind or not running:** `cd ~/cardano-seed-testnet/experiments/pipeline && ./kupo.sh status`; start it with `./kupo.sh start`.
  After a new chain: `./kupo.sh wipe` first (`fresh.sh` does it).
* **Page empty / "unknown signer":** check `curl -s http://127.0.0.1:8088/health`; the wallet addresses in
  `experiments/pipeline/gateways.json` must be those of the current gateways A and B (step 0 checks it; `fresh.sh` writes them).
  Page slow after a long time: restart it (`--step 6`, then `--prepare` again); it rebuilds from Kupo.
* **"Approved gateways" shows "-" or the Trust view says "The list could not be read from the chain":** the page could not read the registry coin.
  Check that `/tmp/p0n` exists in the pool-1 container (`fresh.sh` creates it) and that Kupo is caught up.
* **Gateway stuck** (no `sent:` lines): `tail -20 /tmp/demo-logs/gwA.log`. "submit command exit 1" means the transaction could not be built or sent:
  usually the chain is slow. `NO MONEY: wallet ...` means the wallet is empty: `./experiments/demo/sites.sh topup` (nothing is lost, the gateway keeps trying).
* **Port busy:** find the owner with `ss -ltnp | grep 8088` and stop it, or use another port: `PORT=8089 ./experiments/demo/demo.sh` (change the port in the tunnel and the browser, too;
  8080 can be taken by the SEED Internet map).
* **Leftover processes:** `./experiments/demo/demo.sh --step 6`; by hand: `cat /tmp/demo-logs/pids` and kill them.
* **Mac mode only: VM clock.** In Mac mode the VM clock can differ from the Mac clock (step 0 prints a WARN). Everything of the demo uses the VM clock only, so this does not matter; times on the page and in the logs are VM times.
  Do NOT set the VM clock by hand while the chain runs (the nodes would disagree with the slot time); only after a stop of the chain.

## Reset

* Registry back to the start state (A enrolled, B not):
  `docker exec -e P0_DIR=/tmp/p0n $(docker ps --format '{{.Names}}' | grep Pool-1-) bash /tmp/p0-scripts/p1-enroll.sh 42 A`
  and the same with `p1-revoke.sh 42 B`. Show the list with `p1-list.sh 42`. Both scripts can be run again without harm.
  (In Mac mode put `ssh seedvm "..."` around the command.)
* Clear the outboxes and logs, after `--step 6`: `rm -rf /tmp/demo-run-* /tmp/demo-logs`.
* The batches already written stay on the chain forever; the page shows them again after a restart. Only a new chain
  (`fresh.sh`) gives an empty page.

## Fresh chain: `fresh.sh`

`./experiments/demo/fresh.sh --dry-run` prints every command and changes nothing. `./experiments/demo/fresh.sh --check` only looks whether a new chain
can be built (step 0) and changes nothing. `./experiments/demo/fresh.sh` asks you to type "yes"; `--yes` does not ask.
While it builds, a note `~/fresh-unfinished` lies on the chain machine until the last step has passed (`dashboard.sh start` then finishes the build).
It **destroys the running chain** (and the waiting readings of `sites.sh`) and does: new chain with protocol version 9 (`run.sh`), waits for blocks, Kupo wipe + start, copies the contract project and scripts,
administrator + gateway keys and funding (`p0-admin.sh`), Aiken build and parameters (`p0-aiken.sh`), the one-shot registry mint with A enrolled
(`p0-registry.sh`), funds the wallets of A and B (`p1-fund.sh`), writes the new wallet addresses into `experiments/pipeline/gateways.json`, then runs the preflight.
It was run for real, end to end, on 13 November 2026 (every step OK, preflight all PASS, the demo passed on the new chain).
The local mode for the Ubuntu VM (`CHAIN_HOST=local`, the default on Linux) was run for real on 19 November 2026 on an Ubuntu 20.04 arm64 VM (2 CPUs, 4 GB RAM) as a new user:
`fresh.sh --yes` 4 min 25 s with every step OK and the preflight all PASS, then `demo.sh --yes` (old flow) all PASS (5 min 15 s). Not run on amd64. See [`docs/INSTALL.md`](../../docs/INSTALL.md).

## Limits (to say honestly)

* **The administrator key is the weak point.** It sits in the pool-1 container (`/tmp/p0n/admin.skey`). Anyone with docker
  access on the machine can enrol or revoke any gateway. One key, no second signature, no delay.
* **The contract decides only who gets a receipt.** It checks that the transaction minting a receipt is signed by a key
  on the list. It does not stop anybody from sending a transaction with metadata but without a receipt (any wallet can do
  that on this chain), and it cannot read the readings. **The page does not require a receipt:** it stores every well-formed batch
  (label 1000) and only shows the number of receipts it finds in output #0 (view Details, column Receipts). `--receipt-policy <policy id>`
  only chooses which policy's token is counted there; the demo does not set it. So a batch from a wallet that is not approved is not
  stopped by the page; it is shown as "unknown signer", or hidden when the server runs with `--only-listed` and the wallet is not in the gateway file.
* **The page does not verify who signed a batch.** It takes the "signer" from the address of **output #0** of the transaction. That is the address
  the output is paid to, not proof of who signed; anybody can pay a small amount to an approved gateway's address, and then the page shows the batch as sent by that
  gateway ("Approved"; reproduced with a simulated chain reader, not tried on a real chain). A revoked gateway could keep writing the same way. There is no IP or device identity. The gateway name
  inside the metadata is only shown as "says ..."; a mismatch is flagged. This is the first item of [`KNOWN-ISSUES.md`](../../KNOWN-ISSUES.md), not fixed yet.
* **Revocation is not retroactive and not instant.** Batches that are already in a block stay. A transaction built before
  the revocation can still get into the same block. After the revoke, new batches are refused; their readings are lost
  (dead-letter) unless somebody re-sends them.
* The "silent" alarm is on the server clock and only means "no new reading arrived from the chain for N s".
  The leader demo uses 30 s to be quick, the dashboard (`sites.sh`) 90 s; with the real batch time of 30 s use 90 or more (the server default).
* Private chain on one VM, simulated sensors, TCP lines instead of MQTT; the depth of old batches (from before the page server started) is an estimate.
* "Final" here means 60 blocks (k) deep on this private chain with 3 pools; it is not the security of a public chain.
* Each registry change costs a few hundred lovelace of the registry coin (about 5 ADA); thousands of changes are possible.
* What the contract costs (size, fees, how many batches fit in a block) is measured in [`../contract/PHASE3-RESULTS.md`](../contract/PHASE3-RESULTS.md);
  what it does and how it was tested is in [`../contract/PHASE0-NOTES.md`](../contract/PHASE0-NOTES.md).
