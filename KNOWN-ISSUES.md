# Known issues

Read this before you change the code or rely on it. These are the findings of an independent review of commit
`70f070f` (27 November 2026). **None of the code problems (items 1, 3, 4, 5) is fixed yet.** The wrong texts (item 2 and one row of
the smaller issues) were corrected on 3 December 2026. When you fix one, remove it here.

Paths are under `experiments/pipeline/` unless they start with another folder. **Line numbers are those of `70f070f`**: the code has changed
since (`page.html` was rewritten, `server.py` and `reader.py` got new code, the new files `refill.py` and `tamper.py`), so the numbers are
off, in `page.html` by a lot. Search for the function name instead. None of the later changes touched the findings of items 1, 3, 4 and 5.

How sure we are:
* **reproduced**: made to happen again, with a simulated chain reader (not on a real chain);
* **checked**: confirmed by reading the code a second time;
* **reported**: found by the reviewer, not checked again.

## 1. The page does not verify who sent the data (critical, reproduced)

**Anyone who can send a transaction on the chain can appear as an approved gateway.**

* `reader.py:834` takes the "signer" from the address of output #0. That is who **receives** the output, not who
  signed. Anyone can pay a small amount to a gateway's address.
* `reader.py:799-838` stores every well-formed batch. It never requires a receipt token (`receipts` is only shown).
  The demo and `sites.sh` also start the server without `--receipt-policy`, so a receipt of any policy would count.
* Tried: two batches paid to an approved gateway's address, without a receipt, with `--only-listed`. Both appeared as
  signed by that gateway and approved, with no warning. A forged value with a future time became the sensor's latest
  value and stays "latest" (`reader.py:910`).
* The same way a revoked gateway can keep writing.
* Without `--only-listed` (the leader demo, `experiments/demo/demo.sh`), sensor rows are merged by sensor id and kind,
  whoever sent them (`reader.py:894-915`).

What the smart contract really does: it only decides who can **mint a receipt**. It does not stop plain metadata
transactions, and it cannot read the readings.

How to fix: accept a batch only if its receipt was **minted in that transaction** under one fixed policy and the
transaction was **really signed** by the named gateway. A token lying in output #0 does not prove either. Add tests
with forged batches.

## 2. Texts that claimed more than the code does (fixed in the texts, 3 December 2026)

The demo README, the FAQ, the cheat sheet and the pipeline README said that the page ignores transactions without a receipt, that the data of a
refused gateway never reaches the chain, and that the identity is the signer. They now say what the code does: the contract only decides who gets
a receipt; the page stores every well-formed batch and marks a gateway "Not approved" by comparing its wallet address with the registry; output #0
is where the batch is paid to, not proof of who signed (item 1). The code is not changed, so item 1 stays open.

## 3. One malformed transaction can stop the page updating (high, reproduced)

`reader.py:812` fetches and parses a transaction's metadata outside the `try`. Very deeply nested metadata under label
1000 raises in `kupo_reader.py:33-46`; `poll_once` (`reader.py:754-781`) then fails, does not move forward and tries
the same transaction again for ever, also after a restart. Not known: whether a real node and Kupo let such nesting
through.

Fix: handle each transaction on its own, skip a bad one, limit the nesting depth, refuse times far in the future.

## 4. A restarted sensor can silently lose readings (high, checked)

`sensor.py:413`: sequence numbers start at 1 on every start. The gateway answers `dup` (`gateway.py:346`) and the
sensor counts the reading as stored. In the reviewer's test, 19 of 20 readings of a second run were discarded.
`demo.sh` and `sites.sh` avoid it with a time-based `--seq-start`; the program on its own does not.

Fix: take the default start from the clock, or save the last number. Add a restart test.

## 5. It gets slower as history grows (high for long runs)

* The gateway never removes finished batches from its outbox and reads all status files again on each pass
  (`gateway.py:431-439`). Reviewer's measurement: 0.33 s per pass with one day of batches, 6.3 s with seven days.
* The page server keeps everything in memory and sorts it again after new data (`reader.py:894`, `reader.py:937`).
  The page asks every 2 s. Measured: 0.67 s per answer with 24 hours of history and 35 readings per batch
  (reviewer); 1.1 s with seven days and smaller batches (second run).
* The files per batch inside the container are never removed either (`experiments/contract/in-container/p1-batch.sh`).

Until fixed: start from a new chain before a presentation
(`./experiments/demo/dashboard.sh start --new`, which erases the old records).

## Smaller issues (reported)

| Issue | Where |
|---|---|
| After a server restart a batch's depth is estimated and then kept as "final", possibly too early | `reader.py:317`, `738`, `805`; `page.html:563` |
| `POST /api/demo` checks no header or origin: another website in the same browser can change the demo banner | `server.py:229-250` |
| No Host header check, so DNS rebinding might reach the control buttons (suspected only) | `server.py:229-266` |
| Every node container gets the whole testnet folder, with the other nodes' keys and the funding keys | `cardano.py:162` |
| Kupo is downloaded without a checksum check; Aiken's check is skipped if the checksum cannot be read | `install.sh:371-407` |
| Docker base images use tags that move, one is `buildx-latest` | `image/Dockerfile:1-2` |
| The contract folder says Apache-2.0, the repository says GPL-3.0 | `experiments/contract/gateway-registry/aiken.toml:5` |

## Already known limits

One administrator key kept in a node container, no login on the page (reachable only locally by default), simulated and
unauthenticated sensors, no security audit.

## Tests

The review ran the 306 pipeline tests and the 26 cost tests: all passed. It did not run the contract tests,
`experiments/demo/test_dashboard.sh` or anything that needs a chain, a virtual machine or Docker. Missing: tests for a
batch without a receipt or paid to somebody else, for hostile metadata, for a sensor restart and for a long history;
tests of the shell scripts that submit batches and change the registry; automatic test runs (CI).

`dashboard.sh start --new` has only been tried with stand-ins, never on a real new chain.
