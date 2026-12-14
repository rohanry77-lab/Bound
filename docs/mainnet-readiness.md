# Mainnet readiness audit

**Status: not a declaration that mainnet is ready.** This is the audit record, the checks that
have passed, and the checks an operator must still run against the real mainnet chain before
calling the deployment secure. Mainnet's consensus parameters already exist in the code; this
document does not change any of them.

Date of this audit: 12 December 2026. Working tree: `Sonic-Bound/Bound`, version `1.1.0`, with
two pre-existing local modifications noted below.

## What was audited

- consensus: `src/core/params.*`, `validation.*`, `consensus.*`, `pow.*`, `merkle.*`, `transaction.*`,
  `block.*`, `genesis.*`, `asert`/difficulty, subsidies and supply;
- networking: magic, ports, seeds, handshake, headers presync, peer limits, ban/discouragement;
- mining: subsidy, coinbase maturity, block selection, thread limits, RPC mining controls;
- wallet: key derivation, Argon2id + XChaCha20-Poly1305 encryption, locking, signing, coin selection;
- RPC: method surface, cookie authentication, HTTP parsing and limits, loopback binding;
- storage: chain directory separation, genesis/network metadata, block files, LevelDB;
- explorer: live data only, blocks/transactions/addresses/search/confirmations, response headers;
- web wallet/management stack: session token, RPC allow-list, Origin handling, static file serving;
- tests, docs, release/deployment units, backups.

## Network parameters (verified from `src/core/params.cpp`)

| | Mainnet | Testnet | Regtest |
|---|---|---|---|
| Magic | `d6b3e8f7` | `b3d8eaf1` | `c1e5a9d2` |
| P2P / RPC ports | 7333 / 7332 | 18333 / 18332 | 18544 / 18543 |
| Address version | `0x46fb` (`B…`) | `0xf0` (`9…`) | `0xf0` (`9…`) |
| Block spacing | 600 s | 60 s | 600 s |
| Subsidy | 50 BOUND, halving 210,000 | 5 BOUND, halving 2,100,000 | 50 BOUND, halving 210,000² |
| Difficulty | ASERT, every block, never below limit | daily retarget, max 4× | fixed |
| Genesis hash | `be44789ea517f65d9c690a4690e45ac5189777ff1d34b1ced3d73c3c20674bad` | `019fd113f42b4265bd706686e723bb46282772e655334b9c024f5c960e7ae8d1` | `50c65d2c8b59bc4dd295e7afa6d42c52a138df9a3b02df467db4c4693d2e0456` |
| Genesis time | 2026-11-16 10:24:21 UTC | 2026-11-01 00:00:00 UTC | 2026-11-01 00:00:00 UTC |
| Coinbase maturity | 100 | 100 | 100 |
| `minimum_chain_work` | measured floor at height 6609¹ | measured floor at height 7548¹ | 0 |

¹ Mainnet's floor is the measured chainwork at height 6609, set 2026-12-14 from a two-node
snapshot at height 6753 (both nodes agreed: tip `3c608905…e60`, chainwork `0x21acbfe1de32`).
Testnet's floor is the measured chainwork at height 7548, set the same day from two agreeing
synced nodes at height 8988 (chainwork `0x1910a64b3`). See "Update 2026-12-14" below.

² Regtest deliberately uses mainnet's 210,000-block halving schedule. Verified against the built
core library: 50 BOUND through height 209,999, 25 BOUND from 210,000, 12.5 BOUND from 420,000, and
0 from the 64th halving. This affects regtest only; mainnet and testnet consensus are unchanged.
The `Networks.RegtestNeverRetargets` expectation and the related comments/docs were updated to
match this configuration.

The three genesis blocks load and pass proof-of-work validation from a fresh data directory:

```
$ ./build-android/boundd --mainnet --datadir /tmp/opencode/bound-audit-main info
network          mainnet
tip              be44789ea517f65d9c690a4690e45ac5189777ff1d34b1ced3d73c3c20674bad ...
difficulty       1.00 for the next block, adjusted every block (ASERT)
```

The same check passed for testnet and regtest. Chainstate metadata records the network and genesis,
and `Chainstate::load()` refuses a data directory from another network or a replaced genesis.

## Verified controls

### Consensus

- Every output and running total is bounded by `kMaxMoney`; fees are bounded by their inputs.
- Duplicate inputs, coinbase maturity, signature validation, merkle root, proof of work and block
  size are checked before a block is connected.
- Mainnet uses ASERT with a two-day half-life and a difficulty-1 floor; the Bitcoin Cash test
  vectors pass.
- Mainnet's 50 BOUND / 210,000 schedule reproduces Bitcoin's 20,999,999.9769 BOUND supply.
- No premine: the genesis output pays a key nobody can sign for and is excluded from the UTXO set.
- Existing tests: `Networks.*`, `Consensus.*`, `Validation.*`, `Reorg.*`, `Asert.*`, `Genesis.*`,
  `BoundHash.*`, `Transaction.*`, `Mempool.*` all pass.

### Network isolation

- Distinct magic, ports, address versions and genesis hashes per network.
- Default data directories are `~/.bound/<network>`; `take_network()` rejects conflicting flags.
- A chainstate from another network/genesis is refused instead of merged.
- Address parsing uses the active network's version, so a mainnet address is invalid on testnet
  and vice versa.
- `Networks.EveryGenesisIsValid`, `Networks.ChosenOnTheCommandLine`,
  `Networks.MainnetAddressesStartWithB` and the persistence tests pass.

### Wallet and keys

- One 32-byte seed derives every key; the seed is stored encrypted with Argon2id and
  XChaCha20-Poly1305, bound to the network and wallet context.
- Spending requires an unlocked wallet; `walletlock` forgets the seed.
- `dumpseed` is available only over the loopback RPC and is not in the web server's allow-list.
- Backups and the management database never store the RPC cookie or private keys.

### RPC and web wallet

- JSON-RPC listens on `127.0.0.1` only, authenticates with a random 32-byte cookie using
  `sodium_memcmp`, and caps header/body sizes.
- The web wallet labels every sensitive action, has a strict CSP, keeps the RPC cookie server-side,
  and allow-lists methods (no `dumpseed`, `createwallet`, `restorewallet`, or raw signing).
- **Fixed in this audit:** the web server now validates the `Host` header and requires the
  `Origin` authority to match it. This closes a DNS-rebinding path where a malicious page could
  read `/api/session` from `127.0.0.1` and call `sendtoaddress`.
- **Fixed in this audit:** a non-loopback `--host` now requires `--allow-remote`, prints a warning,
  and still rejects DNS-name Host headers. Remote use must sit behind an authenticated TLS proxy.
- New tests: `web/tests/test_server_security.py` (6 tests).
- **Fixed:** mining-management payout aggregates are summed in exact `Decimal` (no SQL
  `CAST(amount AS REAL)`/`SUM` over the TEXT amount column, and amount sorting is by
  `Decimal`), converted to float only at the existing 8dp-rounded API boundary.

### Explorer

- Every page is built from live node RPC answers; there is no sample or fabricated data.
- Blocks, transactions, mempool, search by height/hash/txid/address, confirmations, spend state,
  coinbase/maturity state and address deltas are rendered.
- Address pages need `--index`; without it the page says so instead of showing incomplete history.
- Pages carry CSP, `X-Content-Type-Options`, `Referrer-Policy`, and a responsive viewport/table
  layout. Non-mainnet pages state that the coins have no value.

### Exchange helper

- `contrib/exchange/bound_exchange.py` is read-only: deposits, confirmations, reconciliation,
  state de-duplication, reorg detection and a withdrawal *plan*. It never signs or broadcasts.
- It enforces the expected network and only calls allow-listed RPC methods.
- New tests: `contrib/exchange/test_bound_exchange.py` (8 tests).

## Test results (12 December 2026)

Build: Termux clang 21, Release, `BOUND_BUILD_TESTS=ON`, GoogleTest 1.16 built into
`/tmp/opencode/gtest-install`.

```
$ ctest --test-dir build-android --output-on-failure -j 4
429 tests run, 429 passed, 0 failed
```

`BoundHash.Speed` is intentionally disabled in this build. The storage tests need a writable
temporary directory on Android:

```
$ mkdir -p /tmp/opencode/ctest-tmp
$ TMPDIR=/tmp/opencode/ctest-tmp ctest --test-dir build-android -R 'LevelDbStore|FlatFileBlockStore|DiskPersistence|SetAsideReplacedChain'
100% tests passed, 0 failed out of 12
```

Web and exchange tests:

```
$ python3 -m unittest discover -s web/tests -v
Ran 25 tests ... OK
$ python3 -m unittest discover -s contrib/exchange -v
Ran 8 tests ... OK
```

`boundd`, `bound-cli`, `bound-explorer`, `bound-seeder`, `bound_tests` and `bound_fuzz` all build.
The running regtest node and the production web server were not restarted or modified.

### Release-build readiness (local evidence, 2026-12-13)

Verified locally on this Termux host (clang 21.1.8, CMake 4.3.4, Ninja 1.13.2); **not** a
release-host verification:

- Fresh configure with the `linux-release` equivalent flags
  (`-G Ninja -DCMAKE_BUILD_TYPE=Release -DBOUND_BUILD_TESTS=ON -DBOUND_GUI=OFF`, plus
  `-DGTest_DIR=/tmp/opencode/gtest-install/lib/cmake/GTest` — Termux has no system GTest;
  without it configure fails at `find_package(GTest)`) completes successfully.
- ASan/UBSan (`-DBOUND_SANITIZE=address,undefined`) and TSan (`-DBOUND_SANITIZE=thread`)
  configures also complete, with `-fsanitize=address,undefined` / `-fsanitize=thread`
  present in `compile_commands.json`. Configure-level only: no sanitizer build was run here.
- The existing `build-android` tree (Release, `BOUND_GUI=OFF`) builds `boundd`/`bound-cli`;
  the full C++ suite passes there (427 passed, 1 documented disabled).
- No workflow references any long-lived secret (`secrets.*` absent from
  `.github/workflows/`): release attestations use Sigstore via OIDC (`id-token: write`
  only on the publish job, `release.yml:157–160`); the draft release uses the automatic
  `GITHUB_TOKEN`. Windows code signing remains uncertified (SmartScreen warning).

Still **external/unverified** (must be run on the actual hosts before any release claim):

- `linux-release` preset build+test on an Ubuntu 22.04 x86_64 / 24.04-arm host with the
  workflow's dependency set (system packages for CI; vcpkg-built libsodium/leveldb via
  `package-linux.sh` for the release tarballs, glibc floors 2.35/2.39).
- Windows MSVC build+test and installer package (`cmake --preset msvc -DBOUND_GUI=ON`,
  vcpkg from `VCPKG_INSTALLATION_ROOT`, Inno Setup 6 via Chocolatey in the release
  workflow) — no MSVC/vcpkg toolchain exists on this host.
- Sanitizer builds *run* under ASan/UBSan/TSan, and the libFuzzer job (45 s/target),
  on CI runners (`ci.yml` sanitizers/threads/fuzz jobs) — configure-verified here only.

GitHub Actions evidence for commit `e3549ec8a8e2303df42dd953b155207638d378c6` (tag
`v1.1.0`), gathered 2026-12-13 via the public API and by downloading the published
assets: CI run 43884001761 — Linux (GCC+Qt), ASan+UBSan, TSan, libFuzzer and Windows
(MSVC+Qt) jobs all **success**. Release run 43884085121 (push of tag `v1.1.0`) — version
check, Windows x64, Linux x86_64 and Linux aarch64 packages and publish all **success**;
release `v1.1.0` is published with SHA256SUMS-verified assets
(`bound-1.1.0-x86_64-linux-gnu.tar.gz` 5ea7ba8b…, `bound-1.1.0-aarch64-linux-gnu.tar.gz`
8c72e2dc…, `bound-1.1.0-win64.zip` f416a8a5…, `bound-1.1.0-win64-setup.exe` e4352539… —
all four digests match both the GitHub API asset digests and the shipped SHA256SUMS;
tarball/zip contents list the expected binaries, licenses and systemd units;
x86_64/aarch64 ELF machines verified 62/183). **Scope limit:** this evidence covers the
committed `e3549ec` tree only. The current working tree carries extensive uncommitted
changes (all Phase 5/6 and readiness work), so a fresh dispatch on today's code is still
outstanding and **blocked**: this environment has no GitHub authentication (`gh auth
status`: not logged in; no `GH_TOKEN`), and a *clean-tag* candidate additionally requires
the owner's explicit approval to commit the current tree and create/push a tag — neither
was done here. Manual unblock: `gh auth login`, commit the intended release candidate,
dispatch `Release` as a dry run (`workflow_dispatch`, nothing published) for package
evidence, then tag only on approval.

Current-tree (release-candidate commit `8f95736`, 2026-12-13) local evidence, run on this
Termux host: Linux x86_64 `boundd`/`bound-cli`/`bound_tests`/`bound_fuzz` build targets
succeed; full C++ suite **427 passed** (1 documented disabled); self-mutating fuzz run
(300 runs/target) clean; ASan+UBSan build **427 passed** with `detect_leaks=0`
(LeakSanitizer cannot read `/proc/<pid>/task` in this sandbox); TSan build succeeds but
execution fails at TSan init on this host's memory layout even under `setarch -R` —
TSan *execution* evidence therefore remains the CI run above. Still blocked: GitHub
dispatch/push for this commit (no credentials in this environment — `gh auth status`:
not logged in; `git push` has no credential helper), aarch64/Windows packaging (no
cross-compiler/MSVC here), and any tag — all require owner authentication and an
explicit tagging decision.

### Mining pre-start checks (verified locally, 2026-12-13 — mining NOT started)

- **Configuration:** mining is off unless `boundd node --mine <address>` or the
  `setmining` RPC enables it (`src/app/main.cpp`, `src/rpc/methods.cpp`); the payee
  address is validated against the active network's address version at startup
  (`src/node/node.cpp`). Regtest difficulty is fixed/trivial, mainnet ASERT from
  difficulty 1, coinbase maturity 100 on all networks (`src/core/params.cpp`).
- **Wallet safety:** node wallet starts locked (seed forgotten until
  `walletpassphrase`); unlock windows are bounded by timeout and `walletlock`
  re-locks immediately. RPC is loopback-only with a per-start cookie (0600 file in
  a 0700 datadir) — never expose RPC publicly.
- **Payout accounting:** the management store ingests coinbase rewards as exact
  Decimal TEXT and aggregates without float (`web/management.py`); session rewards
  are TEXT since migration 4. The Phase 6 regtest drill verified send → confirm →
  payout/ledger reconciliation end-to-end (actual chain fee 0.00000191 vs 0.01
  reserved) on disposable wallets only.
- **Before any production mining start:** the external blockers below must clear —
  in particular (mainnet's `minimum_chain_work` snapshot is now set, 2026-12-14: see
  the update above) an external port probe confirming only 7333 is reachable, and a
  tested seed backup restore on a second machine. Do not start mining to "test" these.

### Update 2026-12-14 (storage hardening, `minimum_chain_work`, optional tests)

Verified locally on this Termux host against the uncommitted working tree (the 2026-12-13
release-candidate table below is superseded where they conflict):

- **Block storage hardened** (`src/core/storage.*`): `MemoryBlockStore` and
  `FlatFileBlockStore` are now thread-safe, share one `kMaxRecordSize` cap enforced on append
  and read, the flat store takes an exclusive directory lock (`.lock`, flock/LockFileEx) so a
  second writer fails to open instead of handing out duplicate `BlockPos` values, new files and
  the block directory are fsynced (file *and* directory entry), and a pre-existing file larger
  than a 32-bit offset can name rotates instead of wrapping. Covered by new tests in
  `tests/test_storage.cpp` (concurrency, one-writer, oversized record, >4 GiB sparse file,
  numbering gaps, oversized block, rotation boundaries, truncated payload) and
  `CrashTest.AnyWriteCanBeTheLastOnDisk` in `tests/test_persistence.cpp`.
- **`minimum_chain_work` set on mainnet** to the measured chainwork at height 6609
  (`0x2138b73806a6…`), derived from the two-node snapshot at height 6753 recorded in
  `src/core/params.cpp`; `Networks.MainnetHasAVerifiedMinimumChainWork` asserts
  `0 < floor <= snapshot` and that regtest stays 0 (testnet's floor was set later the same
  day, in the completion pass below). The snapshot was taken outside this environment; it is
  recorded in the code comment, not re-derived here.
- **Tests are now opt-in at configure time** (`BOUND_BUILD_TESTS`, default OFF): release and
  packaging builds no longer require GoogleTest to be installed. CI passes
  `-DBOUND_BUILD_TESTS=ON` explicitly in every job that builds or runs tests
  (`.github/workflows/ci.yml`); the packaging scripts needed no change.
- **`src/app/datadir.h`**: environment lookup uses `getenv` on every platform (MinGW lacks
  plain `_dupenv_s`; nothing here sets variables while reading them).
- **Evidence:** full C++ suite **441 passed** (1 documented disabled,
  `BoundHash.Speed`), self-mutating fuzz 300 runs/target clean, and a fresh default configure
  (no GTest) plus full build of `boundd`/`bound-cli`/`bound-explorer`/`bound-seeder`/`bound_fuzz`
  succeeds on this host. The running regtest node and web/control-center servers were **not**
  restarted: they still run the pre-change `build-android/boundd` binary, so picking up the
  storage lock and directory syncs requires an operator restart of that node.

### Completion pass 2026-12-14 — remaining readiness tasks

Each item classified **PASS / FAIL / BLOCKED / NOT TESTED** with same-day evidence. Local
build evidence from the exact HEAD commit follows in "Clean-build evidence" below.

- **Testnet `minimum_chain_work` — PASS.** Two fresh testnet data dirs synced independently
  (both seeds as sources) and agreed exactly at height 8988: tip
  `809003a6…c308cd2a`, chainwork `0x1910a64b3`. Measured work at height 7548 (one nominal day
  behind at 60 s spacing) was `0xb74fb4bf` on **both** nodes; that is now testnet's floor in
  `src/core/params.cpp`, asserted in `Networks.MainnetHasAVerifiedMinimumChainWork`
  (`Networks.*` 7/7 pass). A third fresh node built with the floor synced to the same tip.
  Caveat: both verifications ran on this one host (separate data dirs, same seeds/network
  path), not on independent operators' machines.
- **DNS seed diversity — BLOCKED (proven defect on seed hosts; fix needs host access).**
  Direct UDP/53 queries 2026-12-14: GCP `136.86.151.244` answers `seed2.bound.sarl` with
  2 A records but returns REFUSED (rcode 5, 0 answers) for `seed.bound.sarl`; Azure
  `104.211.211.39` is the exact mirror (answers `seed.bound.sarl`, REFUSED for
  `seed2.bound.sarl`). Each seeder evidently serves only its own name. Public resolution
  still returns both IPs for both names and fresh nodes sync via either host, so basic
  operation works, but there is no cross-coverage: if one host is down, one name dies.
  Fix (host operators): serve both zones on both seeders. **Local multi-zone implementation
  completed 2026-12-14 (uncommitted, not deployed):** `bound-seeder` now accepts repeated
  `--host/--ns/--mbox` (paired by position, single `--ns` shared, duplicates rejected), one
  `DnsServer` serving all configured zones; new `Dns.AnswersForSeveralZones` test plus the
  existing seeder tests pass (8/8 `Dns.*`/`Seeder.*`), and a live loopback UDP/53-style test
  on port 15353 answered NOERROR for both `seed.bound.sarl` and `seed2.bound.sarl` from one
  process (REFUSED for other names). Production deployment on the GCP/Azure hosts still
  needs host access and owner approval; adding an operator/region independent of GCP/Azure
  also remains outstanding.
- **Second-machine wallet restore — BLOCKED (no second machine); same-host rehearsal PASS.**
  Isolated rehearsal in disposable regtest data dirs on this host: created a wallet, mined
  101 blocks (100.00000000 spendable), `dumpseed` over loopback RPC, restored into a second
  fresh data dir — the restored wallet derived the *identical* first address and, once its
  chain synced to the same height (101), reported the identical balance (100.00000000).
  Wallet integrity, key derivation and balances verified end-to-end. This is **not** a
  second-machine test: the genuine article still needs an independent machine, offline
  transfer of the 24 words, and a wipe of the test data dir afterwards (procedure as
  previously written). Seed material from the rehearsal was destroyed with the test dirs;
  production data (`wallet2/`) was not touched.
- **Exchange dry-run — PASS (evidence reused; no regression risk).** The complete
  lifecycle (deposits, trading, Decimal accounting, withdrawal plan/broadcast path,
  confirmations, reorg/refund handling) was proven 2026-12-13 in the Phase 5/6 test suites
  and the regtest drill recorded above. Since that evidence, commits `4b6c27b` and this
  pass touched only storage, consensus params (node policy), CMake/CI and docs — no
  exchange, web or RPC code changed — so no re-run was required.
- **Port probe — PASS for bindings, FAIL for service health (pre-existing).** Loopback
  bindings confirmed from process command lines and connection probes: web wallet
  `--host 127.0.0.1` (8765), Control Center `--host 127.0.0.1` (8766), node RPC loopback
  (18545). No unintended public binding was found, so nothing was changed. However, at
  probe time the web UI (8765) accepted no connection from this network namespace and
  Control Center (8766) accepted TCP but never answered HTTP, and the regtest node's RPC
  (18545) accepted TCP but did not answer a `bound-cli` call (timed out after 120 s;
  probe killed). These services were already in that state before this pass and were not
  restarted (see regtest restart below). An off-device probe confirming only 7333 (and,
  for testnet, 18333) reachable from the internet remains **NOT TESTED** — it cannot be
  done from the device itself.
- **Incident runbook — PARTIAL (provable fields filled; contacts still outstanding).**
  Filled from known facts only: incident lead and release administrators = repository
  owner (GitHub `Sonic-Bound/Bound`), status channel = GitHub repo/releases. Still
  `[OWNER TO COMPLETE]`: 24/7 escalation contacts, code-signing holder, DNS registrar
  holder, seed/explorer host operators, exchange withdrawal approvers, off-site backup
  locations/retention, and escalation time targets. Nothing was invented.
- **Regtest restart — PASS (executed 2026-12-14 with explicit owner confirmation).** The
  running node (old PID 3481, `build-android/boundd --regtest --datadir wallet2 …
  --rpcport 18545 --nolisten`) predated the storage-hardening commit. It was stopped
  gracefully (Control Center → web wallet → boundd), then restarted with identical
  arguments on the current binary: new PID 15997, height 210744, tip
  `7da79d0b…e59fa`, wallet intact (89,461 transactions), `blocks/.lock` created as expected.
  Web wallet (new PID 16083, 8765) and Control Center (new PID 16108, 8766) restarted with
  their original arguments; both answer HTTP 200 and the node RPC answers instantly —
  the pre-restart unresponsiveness is gone. No data was migrated or lost. Procedure as
  prepared below.

### Clean-build evidence (2026-12-14, exact commit `76c90cb`)

Built from a `git archive` of commit `76c90cb` (no `.git`, no working-tree extras) on this
Termux host — **local packages, not official release assets** (the official v1.1.0 assets for
`e3549ec` were verified 2026-12-13 above; a new tag needs owner approval):

- **Linux aarch64:** default configure (`-DBOUND_GUI=OFF`, tests OFF) + full build succeeds.
  `boundd` is ELF64, machine 183 (aarch64). Packaged locally as
  `bound-1.1.0-aarch64-linux-local.tar.gz`,
  SHA-256 `fc6540580b55e1320f7488861148ef2db6e0b866c5156f474db88629530bfa2b`
  (binaries + LICENSE + README; contents listed and verified).
- **Windows x86-64 core (MinGW-w64 cross-build):** full build succeeds; `boundd.exe` is PE
  machine `0x8664` (x86-64). Packaged locally as
  `bound-1.1.0-win64-mingw-core-local.zip`,
  SHA-256 `150e859ad0415cd8cc729896309e48818d4581f7b969df7e236480af35459afb`
  (4 core `.exe` + LICENSE; contents listed and verified). Note: no `bound-qt` GUI.
- **Official Windows installer / MSVC+Qt GUI — BLOCKED:** no genuine Windows host exists in
  this environment. Preparing it needs: a Windows 10/11 x64 machine or CI runner with MSVC,
  Inno Setup 6 and vcpkg (`VCPKG_INSTALLATION_ROOT`), then
  `cmake --preset msvc -DBOUND_GUI=ON -DBOUND_BUILD_TESTS=ON`, build, `ctest`, and
  `contrib/release/package-windows.ps1 -RequireInstaller`. The MinGW core build above proves
  the core code compiles for win64; it is **not** a substitute for the Inno Setup installer
  or the Qt wallet. **MinGW verification never proves MSVC compatibility** — only a native
  MSVC build+test of bound-qt and the installer counts.
- **Official Linux x86_64/aarch64 release tarballs — BLOCKED** on the same tagging/push
  decision: the workflow (`package-linux.sh`, vcpkg triplets) must run on CI or a release
  host after the owner approves the tag (commands below).

### Regtest restart procedure (executed 2026-12-14 with explicit owner confirmation)

Current state: old-binary `boundd` (regtest, `wallet2`, RPC 18545, `--nolisten`) plus web
wallet (8765) and Control Center (8766) on top of it; all three were unresponsive at HTTP/RPC
level during the port probe while their processes remained alive.

1. Confirm no production funds activity is in flight in the web wallet/Control Center.
2. Stop in dependency order: Control Center (8766) → web wallet (8765) → `boundd` (18545),
   using graceful termination; verify each PID has exited and `wallet2` is unlocked
   (LevelDB `.lock` free) before starting anything.
3. Start the current `build-android/boundd` (storage-hardening build) with the *same*
   arguments (`--regtest --datadir wallet2 node --rpcport 18545 --nolisten`); first start
   creates `blocks/.lock` — expected, not data loss. Verify `getblockchaininfo` answers on
   18545 and height/tip match the pre-restart values recorded before stopping.
4. Restart the web wallet (8765), verify it answers and can read the node; then Control
   Center (8766), verify its page/API answers. Rollback at any step: stop the new processes
   and restart the previous command lines; no data migration is involved in either direction.
5. Record new PIDs, heights and the restart time in this section after execution.

### Release-candidate status (2026-12-13, local commits `8f95736` + `c2eace6` + docs)

| # | Item | Status | Evidence |
|---|---|---|---|
| 1 | Approved files committed locally | PASS | `8f95736` (36 files: Phase 5/6, hardening, tests, docs) + `c2eace6` (evidence doc); excluded pre-existing modifications (`CMakeLists.txt`, `src/core/params.cpp`, `README.md`, `docs/milestone-10.md`) and all data/backup/build artifacts remain unstaged |
| 2 | Linux builds current code | PASS (x86_64 local) | `boundd`/`bound-cli`/`bound-explorer`/`bound-seeder`/`bound_tests`/`bound_fuzz` build from committed tree; full C++ suite 427 passed (1 disabled) |
| 3 | Windows installer | BLOCKED (no Windows host; GitHub dispatch unauthenticated) | v1.1.0 installer evidence stands for `e3549ec` only |
| 4 | Sanitizers/fuzz | PASS ASan/UBSan+fuzz; BLOCKED TSan execution here | ASan/UBSan build of current code: 427 passed (leak check disabled: Termux `/proc` sandbox). TSan builds but cannot execute on Termux (init memory-map failure even under `setarch -R`); CI TSan evidence remains @ `e3549ec`. **TSan compilation/configure is not TSan runtime verification** — only a completed TSan run on a compatible native runner counts. `bound_fuzz` 300 runs/target clean |
| 5 | Release artifacts/checksums | PARTIAL (archive label FAIL) | **Corrected 2026-12-14 — mislabelled archive:** `/tmp/opencode/release-artifacts/bound-1.1.0-x86_64-linux-gnu.tar.gz` (SHA-256 `5829b2dec220460b0f437329af34346df1015e768b21791184b08e58c941e8df`) is named for x86_64, but ELF inspection (`readelf -h` on its `boundd`) shows **Machine: AArch64** (ELF64, machine 183). It is an **AArch64** local archive despite its filename and must never be distributed or relied on as x86_64. (Local packaging, not the official vcpkg workflow; the correctly labelled local AArch64 archive is `fc654058…bfa2b` above, and the official v1.1.0 assets @ `e3549ec` were separately verified with ELF machines 62/183.) Official aarch64/Windows artifacts for current code BLOCKED as in #2/#3 |
| 6 | Two independent mainnet nodes | BLOCKED | No independent second operator/host available; no node was started for this in this environment |
| 7 | `minimum_chain_work` | PASS (mainnet + testnet, 2026-12-14) | Mainnet: two-node snapshot at height 6753 recorded in `src/core/params.cpp` (floor = measured work at height 6609, one nominal day behind), asserted by `Networks.MainnetHasAVerifiedMinimumChainWork`; the snapshot was taken outside this environment and is not re-derived here. Testnet: two independently synced data dirs on this host agreed at height 8988 (`0x1910a64b3`), floor = measured work at 7548 (`0xb74fb4bf`, one nominal day behind at 60 s spacing), asserted in the same test; a fresh node built with the floor syncs to tip. Both are same-host/seeds-sourced for testnet, not independent operators |
| 8 | DNS seeds | PARTIAL | Both names resolve publicly to the same two static IPs (GCP 136.86.151.244, Azure 104.211.211.39); direct UDP/53 queries answered: Azure returned 2 A records, GCP returned 0 answers at probe time. Seed *diversity* remains thin (same two hosts behind both names). **Superseded 2026-12-14 (see completion pass above):** cross-zone UDP/53 queries proved each host serves only its own name (REFUSED for the other) — production diversity **FAIL/BLOCKED**; a local multi-zone fix is implemented and tested but uncommitted and not deployed |
| 9 | Second-machine wallet restore | BLOCKED | Single machine available; no seed material was exposed or moved |
| 10 | Mainnet exchange dry run | BLOCKED | Public explorer health endpoint returns 200, but a dry run against a synced mainnet *node* (the helper's RPC path) requires external node infrastructure/authorization |
| 11 | Reorg drill + incident readiness | PARTIAL | Service-level reorg/reversal proven repeatedly (incl. ETH); incident runbook drafted ([incident-runbook.md](incident-runbook.md), owner fields pending). Live two-node reorg drill not run in this pass |
| 12 | Final mainnet approval audit | BLOCKED | Cannot pass while items 6–10 lack external evidence |
| 13 | Tag/push/publish | BLOCKED | Needs owner approval + GitHub authentication (none in this environment); nothing pushed or tagged |
| 14 | Mining pre-start verification | PASS (checks only, mining NOT started) | Params verified (subsidy/halving/ASERT/maturity), payee address validated at node start, wallet locked-by-default with bounded unlock, loopback RPC + 0600 cookie/0700 datadir, payout accounting exact-Decimal end-to-end |
| 15 | Mining start + reward verification | NOT RUN | Gate failures above (items 6/7/12/13) prohibit starting; no mainnet mining was performed |

### Owner-operated external procedures (prepared 2026-12-13, not executed)

These require owner authentication, independent machines, or external infrastructure
that this environment does not have. Nothing below was executed; no values are guessed.

**GitHub CI/release dispatch (owner only).** Requires an authenticated `gh` session
and repo write access — neither exists here (`gh auth status`: not logged in; git has
no credential helper, push dry-run fails on credentials). Owner steps:

    gh auth login                      # interactive, owner credentials/MFA — never paste tokens anywhere else
    gh workflow run ci.yml --ref main  # full CI incl. sanitizers/fuzz on committed code
    gh workflow run release.yml        # dry run: artifacts only, nothing published (no tag needed)
    gh run watch <run-id>              # record run ids for both
    gh run download <release-run-id> -D artifacts   # verify SHA256SUMS + digests after download

Pushing the local commits `8f95736..76c90cb` (7 commits ahead of `origin/main` at
`e3549ec`, as of 2026-12-14) is a prerequisite for dispatching current code. Exact owner
commands (nothing here was executed; no credentials exist in this environment):

    git push origin main                       # fast-forward only, never force
    gh workflow run ci.yml --ref main          # full CI on the pushed code
    gh workflow run release.yml --ref main     # dry run: packages only, publishes nothing
    # only after CI/release-run evidence is reviewed and approved:
    git tag v1.1.1 && git push origin v1.1.1   # example version; owner decides

Tagging/publishing remain separate approvals.

**Two-node mainnet sync + chainwork snapshot (owner/hosts).** On two genuinely
independent machines/providers, each with its own empty datadir:

    boundd --mainnet --datadir <A> node --index        # machine A; RPC stays loopback
    boundd --mainnet --datadir <B> node --index        # machine B

Poll until both report the same tip, then at a common height H record from each:
`bound-cli --mainnet --datadir <dir> getblockchaininfo` fields `blocks`,
`bestblockhash`, and exact hex `chainwork` (`src/rpc/methods.cpp:113` — use this hex,
**not** the float-rounded `boundd info` chain-work printout). Acceptance: identical
block hash at height H and identical `chainwork` hex on both nodes, with timestamps.

**`minimum_chain_work` configuration (after the snapshot above only). Done for mainnet
2026-12-14** (floor = snapshot work at height 6609; see the update above and
`src/core/params.cpp`). For testnet, when its chain has comparable work: set its
value to the verified snapshot work
minus a safety margin (e.g. one day of work, measured as the chainwork delta between
the two snapshots 24 h apart — computed from evidence at execution time, never
assumed), encoded as `arith_uint256::from_hex("<hex>")`. Verify in a scratch build:
fresh datadir syncs to tip with the candidate binary (headers store once past the
floor; presync bounds memory below it, `src/net/peerman.cpp:469–478`), and synced
nodes are unaffected. Only then commit it as a versioned release change with a test
asserting `0 < minimum_chain_work <= snapshot tip work`. Testnet likewise, separately.

**DNS seed diversity (infrastructure owner).** Current state from probes: both names
resolve to the same two hosts (GCP 136.86.151.244, Azure 104.211.211.39); direct
UDP/53 queries answered 2 A records from Azure and 0 from GCP. Outstanding: (1)
investigate/fix the GCP seeder's empty answers (service + crawler logs on that host);
(2) add at least one independent operator/region and point one seed name at it;
(3) re-verify from an off-network vantage point that both names answer with live
mainnet addresses.

**Second-machine wallet restore (owner, secrets handled offline only).** Rehearse on
regtest with a disposable wallet first: on machine A create a regtest wallet, note its
address/balance, back up via `dumpseed` over loopback RPC while unlocked, transfer the
words to machine B **offline only** (never chat/logs/tickets), `restorewallet
"<words>" "<passphrase>"` on B, verify identical addresses/balance/txcount, then
`walletlock` and wipe B's test datadir. Production-seed restore follows the identical
steps on the owner's schedule; this document deliberately contains no seed material
and no procedure here was executed.

**Mainnet exchange dry run (owner/operator, read-only).** Against a synced mainnet
node with `--index`, using the read-only helper only:

    python3 contrib/exchange/bound_exchange.py --network mainnet status
    python3 contrib/exchange/bound_exchange.py --network mainnet reconcile --address <addr>
    python3 contrib/exchange/bound_exchange.py --network mainnet deposits \
      --address <addr> --min-confirmations 6 --state <path>   # state file mode 0600

Plus `withdraw-plan` (prints the exact call, sends nothing) for a small amount.
No approval, broadcast, or fund movement is part of the dry run.

**Mining pre-start gates (re-audited 2026-12-13; `minimum_chain_work` updated
2026-12-14).** Verified in code: reward schedule
and ASERT parameters, payee address validated at startup, wallet locked by default
with bounded unlock, loopback RPC with 0600 cookie in a 0700 datadir, exact-Decimal
payout accounting, and the regtest end-to-end drill. **Not passed:** two-node sync
agreement recorded in this environment (the snapshot behind mainnet's floor was
taken externally), and owner authorization to start. Mining must not start until
those clear; see the launch checklist below.

## Mainnet launch checklist

Run these against the real mainnet data directory and record the output. Do not mark an item done
because the code exists; mark it done when the check was run.

- [ ] **Build from a clean tag.** (Local clean-commit builds done 2026-12-14 — see "Clean-build
      evidence" above; the release-host/tag build itself is still outstanding.)
      `cmake --preset linux-release -DBOUND_BUILD_TESTS=ON`, build, and
      run `ctest` with no failures on the release host.
- [x] **Genesis self-check.** `boundd --mainnet genesis` re-mines mainnet's genesis in memory
      only (no datadir/wallet/network I/O) and prints the same hash. Run 2026-12-13 against
      `build-android/boundd` (version 1.1.0, commit `e3549ec8a8e2-dirty`,
      SHA-256 `a2d45e88…3afed`): found in 29 s on 8 threads, nonce 651748, time 1794824661,
      bits `0x1e03ffff`; printed hash
      `be44789ea517f65d9c690a4690e45ac5189777ff1d34b1ced3d73c3c20674bad` matches the pinned
      `p.genesis_hash` in `src/core/params.cpp` byte-for-byte. Sandbox datadir stayed empty
      and `wallet2/` was untouched.
- [ ] **Fresh mainnet sync.** Start `boundd --mainnet node` on an empty data directory, let it sync
      to the network tip, and record height, tip hash, chain work and peer count.
- [x] **Set `minimum_chain_work` (mainnet).** Set 2026-12-14 to the measured chainwork at height
      6609 from the two-node snapshot at height 6753 (see `src/core/params.cpp` and the
      `Networks.MainnetHasAVerifiedMinimumChainWork` test), so a low-work header flood can't make a
      fresh node store a fake chain. Testnet's was set the same day (floor = measured work at
      height 7548 from two agreeing synced nodes at 8988; fresh-node sync verified). This is a node
      policy change, not a consensus change; ship it in a release with tests.
- [ ] **Two independent mainnet nodes agree.** Sync a second node on a different provider and
      compare tip hash, height and chain work.
- [ ] **DNS seeds.** `getent ahostsv4 seed.bound.sarl seed2.bound.sarl` returns the intended
      always-on nodes, and the seeders answer from outside the hosting network.
- [ ] **Explorer against mainnet.** Run `boundd --mainnet node --index` and
      `bound-explorer --mainnet --public`; check `/`, `/block/<height>`, `/tx/<txid>`,
      `/address/<address>`, `/mempool`, `/search`, `/health`.
- [ ] **RPC is not public.** From another host, `nc -vz <server> 7332` fails; only 7333 is open.
- [ ] **Web wallet is not public.** It listens on `127.0.0.1`; if remote access is required, it is
      behind an authenticated TLS reverse proxy and the port is firewalled.
- [ ] **Exchange dry run.** Run the new helper against mainnet with `status`, `reconcile`, and
      `deposits --min-confirmations 6`; confirm the state file is mode `0600`.
- [ ] **Withdrawal drill.** On regtest, plan and send a small withdrawal, confirm it, then verify
      `gettransaction`, `listunspent`, and the change output. Repeat with the node wallet locked to
      prove it refuses.
- [ ] **Reorg drill.** On regtest, create a competing branch and confirm the explorer/helper marks
      the orphaned deposit as `reorg_or_unconfirmed`.
- [ ] **Backups.** Verify a wallet seed backup restores on a second machine, and the chain can be
      re-synced from peers if the data directory is lost.
- [ ] **Incident runbook.** Drafted at [incident-runbook.md](incident-runbook.md) (triage,
      release-key custody/rotation, DNS-seed and malicious-peer response, node compromise
      and safe shutdown, mining-stop, wallet backup/restore, exchange withdrawal pause and
      reconciliation, evidence and communications), with every owner-specific value marked
      `[OWNER TO COMPLETE]`. Remaining before it can be relied on: fill those fields (key
      holders, custodians, contacts, escalation targets) and drill it in a game-day.

## Remaining risks

1. **No real mainnet chain has been validated in this environment.** The genesis and consensus
   tests pass, but a live mainnet sync, a second independent node, and a chain-work snapshot are
   still required.
2. **`minimum_chain_work` is set on mainnet and testnet.** Mainnet's floor is the measured work
   at height 6609, testnet's at height 7548 (both 2026-12-14 snapshots); raise each release as
   the chains grow. Headers presync limits memory below the floor but is not a substitute for a
   real minimum.
3. **No checkpoint or assume-valid mechanism.** A fresh node trusts the most-work chain it sees.
   This is normal for a young chain but worth documenting for exchanges.
4. **Seed diversity is thin.** Both seed names currently resolve to the same two static addresses;
   add independent operators/regions.
5. **Exchange withdrawals use the node's hot wallet.** There is no raw-transaction/cold-storage RPC
   in this interface. An exchange must either isolate the hot wallet or add an offline signer; the
   helper deliberately never broadcasts.
6. **The web wallet is a spending interface.** It must stay on loopback. The new Host/Origin checks
   close DNS rebinding, but they do not make plain HTTP safe over a network.
7. **Cookie and data-directory permissions.** Fixed in code: a newly created data directory is
   `0700` and the RPC cookie is created `0600` (POSIX `open` mode + `fchmod`) regardless of the
   process umask (`create_private_datadir` in `src/app/datadir.h`, `CookieFile` in
   `src/node/node.cpp`; unit tests `DataDir.*`, verified live under `umask 0000`). A pre-existing
   data directory deliberately keeps its operator-set permissions; tighten those by hand when
   provisioning, and keep service units' `UMask=0077` as defence in depth.
8. **Test coverage is Linux/Termux, not the release hosts.** Run the same suite on the exact release
   binaries and on Windows before publishing.

## Exact verification commands

```sh
# Build (Linux/Termux; adjust the preset/compiler for the release host)
cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release -DBOUND_BUILD_TESTS=ON -DBOUND_GUI=OFF
cmake --build build -j 4
ctest --test-dir build --output-on-failure -j 4

# Genesis and network separation (fresh temporary directories; no wallet data touched)
for n in mainnet testnet regtest; do
  ./build/boundd --$n --datadir /tmp/bound-audit-$n info
done

# Web and exchange tests (no real cookie or wallet needed)
python3 -m unittest discover -s web/tests -v
python3 -m unittest discover -s contrib/exchange -v

# Read-only mainnet reconciliation (node must run with --index)
python3 contrib/exchange/bound_exchange.py --network mainnet status
python3 contrib/exchange/bound_exchange.py --network mainnet reconcile --address <address>
python3 contrib/exchange/bound_exchange.py --network mainnet deposits \
  --address <address> --min-confirmations 6 --state /var/lib/exchange/bound-state.json
```

Do not run the [launch-day](launch-day.md) steps, move real funds, or publish a "mainnet ready"
claim until every checklist item above has been run and recorded.

### One-shot completion run (2026-12-14, working tree on `622027c` + uncommitted DNS/docs changes)

- **Builds:** all `build-android` targets build PASS on the current tree. Full suite
  **442 passed** (1 disabled) — first run showed 27 spurious failures because unset `TMPDIR`
  makes libstdc++ use the nonexistent `/data/local/tmp`; with a valid `TMPDIR` the same
  suite passes cleanly (environment artifact, not a code defect).
- **ASan/UBSan:** fresh ASan+UBSan build of the current tree, full suite **442 passed**
  (1 disabled) with `detect_leaks=0` (Termux `/proc` sandbox limitation, as before).
  **Fuzz:** self-mutating `bound_fuzz all --runs 300` clean on all 11 targets.
  **TSan:** still compile-only here — runtime execution fails in proot/Termux even under
  `setarch -R`; never counted as runtime verification.
- **Isolated MAINNET node (dedicated `/tmp` datadir, `--nolisten`, RPC loopback 7332):**
  synced from genesis to tip **6766** (`5eb53152…e22f`) in ~25 s from both seed peers
  (`104.211.211.39:7333`, `136.86.151.244:7333`, `/boundd:1.0.0/`); headers = blocks =
  6766, chainwork `0x21b59b702fb5`. **minimum_chain_work independently re-verified:**
  chainwork at height 6609 from the freshly synced chain is exactly the params floor
  `…2138b73806a6`. No wallet was created or unlocked in that datadir (no-wallet error
  confirmed); node stopped gracefully at 6766. This is one locally synced node on this
  host — **not** two independent operators.
- **Exchange (isolated dry-run completed 2026-12-14):** the isolated mainnet node was
  restarted with `--index` (index synced at 6766), a fresh wallet was created in that
  throwaway `/tmp` datadir only (passphrase/seed held in memory only and discarded — never
  printed; the wallet is therefore unrecoverable by design and holds no funds), and the
  read-only helper then passed against real mainnet data: `status` (index synced, wallet
  locked, balance 0, txcount 0), `status --address` (valid, ismine), `reconcile`
  (balance/received/sent 0, 0 UTXOs, no deposits), and one-shot `deposits` (exit 0, none).
  No transactions, signing, or withdrawals. This proves the helper↔mainnet-node RPC/index
  path; a funded exchange lifecycle still needs owner-operated infrastructure.
- **Release artifact (local, correctly labelled):**
  `/tmp/opencode/release-current/bound-1.1.0-aarch64-linux-local.tar.gz`, SHA-256
  `3b468b708efd7b954ee79a46c59abeda6bf5b207ac384a2c65fd90599765ee9a` — all four binaries
  verified ELF `Machine: AArch64`, matching the filename (contrast the mislabelled
  x86_64-named/AArch64 archive in item 5). Local only; not an official release asset.
- **REGTEST stack** (latest boundd, `wallet2/`): height **210744**, txcount **89461**,
  wallet locked, mining OFF — before and after an environment restart interrupted this
  run; relaunched with identical configuration and verified via RPC + UI. Rollback binary
  preserved at `/tmp/opencode/boundd-4b6c27b.bak`; pre-restart datadir copy at
  `backups/wallet2-pre-restart-20261214-150953` (identical at copy time).

**Verdict (2026-12-14): NOT MAINNET READY.** Mandatory items remain BLOCKED, PARTIAL or
NOT TESTED — including production DNS diversity (FAIL: proved single-zone per host; local
multi-zone fix uncommitted/undeployed), TSan execution on a native runner, official
MSVC+Qt Windows installer and current-code official release artifacts, two independent
mainnet nodes/operators, second-machine wallet restore, off-device port probe, GitLab CI
pipeline evidence, and the owner/custodian fields in [incident-runbook.md](incident-runbook.md).
Historical CI/release PASS evidence is scoped to commit `e3549ec` (v1.1.0) only and does
not cover the current tree.
