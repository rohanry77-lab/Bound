# BOUND incident runbook

Operational runbook for security and availability incidents. It contains **no secrets**:
no seed words, private keys, tokens, or credentials belong in this file or in any
incident log.

Markers used throughout:

- **[IMPLEMENTED]** — procedure backed by code or docs already in this repository
  (source cited).
- **[OWNER TO COMPLETE]** — owner-specific fact that must be filled in by the project
  owner/operator before this runbook is publishable as complete. Do not guess these.
- **[UNVERIFIED ASSUMPTION]** — operational assumption that has not been drilled or
  specified in code yet; treat as a hypothesis to validate, not a guarantee.

Companion documents: [mainnet readiness](mainnet-readiness.md),
[running a server](running-a-server.md), [release process](release-process.md),
[launch day](launch-day.md), [hardening](hardening.md),
[exchange integration](exchange-integration.md), [security policy](../SECURITY.md).

## Owner-completed fields (fill before relying on this runbook)

| Field | Value |
|---|---|
| Incident lead | Project/repository owner (GitHub: `Sonic-Bound/Bound`) |
| Escalation contacts (24/7) | [OWNER TO COMPLETE] |
| Release administrators (GitHub repo admins / workflow approvers) | Repository owner (GitHub: `Sonic-Bound/Bound`); any additional admins/approvers: [OWNER TO COMPLETE] |
| Windows code-signing certificate holder (once procured) | [OWNER TO COMPLETE] |
| DNS zone registrar account holder (`bound.sarl`) | [OWNER TO COMPLETE] |
| Seed host operators (each seed host) | [OWNER TO COMPLETE] |
| Explorer host operator | [OWNER TO COMPLETE] |
| Exchange hot-wallet operators / withdrawal approvers | [OWNER TO COMPLETE] |
| Status page / public announcement channel | GitHub repository and releases (`Sonic-Bound/Bound`); dedicated status page, if any: [OWNER TO COMPLETE] |
| Backup storage locations and retention | [OWNER TO COMPLETE] |
| Backup custodians (offline seed/backup holders, per location) | [OWNER TO COMPLETE] |
| Escalation time targets (ack / mitigate / communicate) | [OWNER TO COMPLETE] |
| GitLab project administrators / CI runner maintainer | [OWNER TO COMPLETE] |
| Windows MSVC release-build host custodian (or CI runner approver) | [OWNER TO COMPLETE] |
| Independent second machine custodian (wallet-restore drills) | [OWNER TO COMPLETE] |
| Off-device network probe operator (independent network) | [OWNER TO COMPLETE] |

## 1. Triage and escalation

**[IMPLEMENTED]** External vulnerability reports go through GitHub private vulnerability
reporting (**Security → Report a vulnerability**); only maintainers see them
([security policy](../SECURITY.md)). Bugs that cannot hurt anyone may use the public
issue tracker.

Initial triage (operator, on receipt of any report or alert):

1. Record: time (UTC), reporter/channel, affected version/commit and network, and the
   exact symptom. Do not paste secrets into tickets.
2. Classify: consensus/money-loss potential, wallet/seed exposure, node crash/stall,
   seed/explorer availability, exchange accounting discrepancy.
3. If a wallet seed or passphrase may be exposed, treat every address in that wallet as
   compromised immediately (see §6) — do not wait for confirmation.
4. Escalate to the incident lead [OWNER TO COMPLETE] within the target time
   [OWNER TO COMPLETE]; for consensus/money-loss findings, follow the private reporting
   path first and do not disclose details publicly until a fix is released
   ([security policy](../SECURITY.md)).
5. Preserve evidence (§8) before restarting or redeploying anything.

## 2. Release-signing key custody and rotation

**[IMPLEMENTED]** Release artifacts carry **GitHub artifact attestations signed through
Sigstore** from the tagged commit by the release workflow
([release process](release-process.md), `.github/workflows/release.yml`). Nobody holds
a private signing key for these attestations; trust binds to the workflow identity and
the tag. SHA-256 checksums ship with each release.

- Windows code signing: **not yet in place** — needs a purchased certificate
  ([release process](release-process.md)); until then SmartScreen warns. Certificate
  holder and storage: **[OWNER TO COMPLETE]**.
- Repo/worfklow approvers who can tag releases: **[OWNER TO COMPLETE]**.
- Rotation: attestations need no key rotation (OIDC/short-lived). If the Windows
  certificate is ever procured: **[OWNER TO COMPLETE — issuance, storage (HSM/cloud
  KMS) and renewal/expiry procedure]**. If a maintainer account is compromised, rotate
  that account's credentials and review tags/releases published since
  **[OWNER TO COMPLETE — GitHub account recovery procedure]**. **[UNVERIFIED ASSUMPTION]**
  that any compromise is detected by artifact-attestation verification failures —
  verify attestations on published artifacts during any release-integrity incident.

Evidence distinctions that must hold in any release-integrity incident (see
[mainnet readiness](mainnet-readiness.md)): **MinGW-w64 cross-builds never prove MSVC
compatibility** (only a native MSVC build+test of bound-qt and the Inno installer counts);
**TSan compilation/configuration is not TSan runtime verification** — in the Termux/proot
environment TSan execution fails at init even under `setarch -R`, so only a completed run
on a compatible native runner counts; and historical CI/release PASS evidence for `v1.1.0`
is scoped to commit `e3549ec` only and does not cover later trees. Local archives are not
official release assets, and an archive's filename architecture must be verified against
its ELF/PE machine before trust (a local `x86_64`-named tarball was found to contain
AArch64 binaries — see readiness doc item 5).

## 3. DNS seed failure, rotation, and malicious peers

**[IMPLEMENTED]** Mainnet seeds in code: `seed.bound.sarl`, `seed2.bound.sarl`, then two
static node addresses (`src/core/params.cpp:107–115`); `bound-seeder` crawls the network
and answers DNS on UDP/53 (`src/app/seeder_main.cpp`); testnet uses the static addresses
directly (`params.cpp:50–53`).

Failure response, in order:

1. Check whether the failure is DNS, the seeder host, or the seeder process:
   `getent ahostsv4 seed.bound.sarl` from an off-host network; seeder service state via
   the `bound-seeder@` systemd unit ([running a server](running-a-server.md)).
2. If one seed host is down, the other name and the static fallbacks keep bootstrap
   working; do not republish DNS until the replacement host is verified serving the
   correct network (regtest/testnet/mainnet seeds are separate programs/names).
3. Malicious or eclipse-style peers: ban by node ID/address with the `setban` RPC
   (cookie-authenticated, loopback RPC only); inspect with `listbanned`/`getpeerinfo`;
   `clearbanned` to undo mistakes. Seed rotation (changing the addresses a seed returns)
   is a DNS/seeder-host operation: redeploy `bound-seeder` pointing at validated nodes
   **[OWNER TO COMPLETE — DNS registrar change procedure]**.

**Verified 2026-12-14 — seed diversity FAIL (production), fix implemented locally:**
direct UDP/53 queries proved each seed host serves only its own zone name — GCP
(`136.86.151.244`) answers `seed2.bound.sarl` but REFUSES `seed.bound.sarl`, and Azure
(`104.211.211.39`) is the exact mirror — so if one host is down, one name dies (basic
resolution still works via both IPs for both names plus the static fallbacks). A local
multi-zone `bound-seeder` fix (repeated `--host/--ns`, one process serving both names) is
implemented and tested but **uncommitted and not deployed**; production deployment remains
**BLOCKED** on seed-host operator access and owner approval (see
[mainnet readiness](mainnet-readiness.md)). Adding an operator independent of GCP/Azure
also remains outstanding. Do not treat seed diversity as sufficient until both names answer
from both seeders in production.

## 4. Node compromise and safe shutdown

**[IMPLEMENTED]** The RPC cookie is regenerated at every node start and the cookie file
is removed on shutdown (`src/node/node.cpp` `CookieFile`); the RPC port is loopback-only
with cookie auth (see [mainnet readiness](mainnet-readiness.md) verified controls).

1. **Isolate first, investigate second:** firewall off the P2P port (7333 mainnet) at the
   host/network level [OWNER TO COMPLETE — perimeter procedure]; do not connect the
   suspect host to other nodes.
2. **Lock the wallet** (`walletlock` RPC) before any other wallet action, to forget the
   seed in memory.
3. **Stop the node:** `bound-cli stop`, or `systemctl stop boundd@<network>`
   (`contrib/systemd/boundd@.service`). Killing -9 only if the process will not stop —
   an unclean stop may leave LevelDB recovery work for next start, which the node
   handles, but prefer clean shutdown.
4. **Preserve evidence (§8)** — datadir snapshot, logs, `peers.dat`, banlist — before
   restarting on the same datadir. Assume the cookie file, `peers.dat`, and any
   non-wallet datadir files are readable by the attacker.
5. **Wallet:** if the host was compromised, treat the wallet seed as exposed (§6) even
   if `walletlock` was invoked promptly; move funds only from a known-clean machine.
6. Rotate host credentials and the RPC cookie is automatic on next start (new random
   cookie); do not copy the old datadir's cookie anywhere.

## 5. Mining-stop emergency procedure (documentation only)

**[IMPLEMENTED]** Mining is controlled by the node itself: the `setmining` RPC
(`setmining false`) stops local block production without stopping the node, and not
starting `boundd ... node --mine <address>` leaves mining off entirely
(`src/app/main.cpp` usage). Emergency stop, in order of preference:

1. `bound-cli --<network> setmining false` (keeps the node syncing/serving).
2. If RPC is unavailable: `systemctl stop boundd@<network>` (§4).
3. Verify: `getmininginfo` shows mining off, or the process is gone.
Never start mining as part of incident handling; restarting production mining after an
incident is a separate, owner-approved decision **[OWNER TO COMPLETE — who may
authorize (re)start]**.

## 6. Wallet backup/restore and recovery precautions

**[IMPLEMENTED]** The wallet seed (24 words, milestone 17) is the backup of every key;
`dumpseed` (unlocked wallet, loopback cookie RPC only) and `restorewallet
"<words>" "<passphrase>"` exist for break-glass recovery
(`src/rpc/methods.cpp`). The web wallet deliberately excludes `dumpseed`.

1. **Never** print, log, screenshot, or ticket a seed or passphrase. Incident records
   state only *that* a restore happened, by whom [OWNER TO COMPLETE], and when.
2. Backups live offline [OWNER TO COMPLETE — medium, location, custodians]; a seed
   backup is verified by restoring it on a second machine (**checklist in
   [mainnet readiness](mainnet-readiness.md)**) — an untested backup is assumed bad.
3. On suspected seed exposure: create a *new* wallet on a clean machine, transfer
   funds out, and retire the exposed seed permanently — never "re-secure" it.
   **[UNVERIFIED ASSUMPTION]** sweep timing: exposed-seed funds can be moved by anyone
   at any time; treat minutes as the timescale.
4. Restored wallets start locked; unlock only via `walletpassphrase` for the shortest
   window, then `walletlock`. Keep the node wallet locked by default
   ([exchange integration](exchange-integration.md)).
5. Losing both the seed backup and the wallet file is unrecoverable by design — there
   is no escrow or reset. Note this in every user-facing incident communication.

## 7. Exchange withdrawal pause, reconciliation, incident handling

**[IMPLEMENTED]** Withdrawals move `requested → signed (admin-approved) → broadcast →
completed`, with atomic broadcast claiming, no blind resend after unknown outcomes
(reconcile-by-txid first), and exactly-once completion
([exchange integration](exchange-integration.md), `adapters/broadcast.py`).

Pause (no dedicated pause switch exists — the pause *is* withholding the next
authorization step):

1. Stop approving: leave withdrawals in `pending_approval`; do not call
   `approve_withdrawal`. **[OPERATOR ACTION — halt the service process if approvals
   are automated: OWNER TO COMPLETE]**
2. Stop broadcasting: do not invoke the broadcast step for any `signed` withdrawal.
   A withdrawal already `broadcasting` (claimed, outcome unknown) must be reconciled
   by txid lookup — never resent blindly.
3. Reconcile before resuming: `bound_exchange.py reconcile` per address plus the
   exchange ledger invariants (every ledger group balanced; per-asset ledger-user-sum
   equals balances; locked == outstanding reservations). Any mismatch is an incident,
   not a rounding adjustment.
4. Rejected withdrawals release reservations exactly once; a reservation consumed by a
   deposit reorg settles at rejection with the shortfall recorded in the audit trail.
5. Resume only after the cause is understood and recorded in §8; the first resumed
   withdrawal should be small and watched to confirmation
   **[UNVERIFIED ASSUMPTION — resume criteria are an operator judgment, not coded]**.

## 8. Evidence preservation, communication, post-incident review

**[IMPLEMENTED]** Evidence sources available without touching production data
inappropriately: node logs and datadir snapshots (copy before restarting a suspect
node), `ExchangeDB.backup_to()` snapshots (transaction-guarded; see
[exchange integration](exchange-integration.md)), management-store backups
(`list_backups` in `web/management.py`), git commit hashes and release attestations
(§2).

1. Snapshot first (files, logs, DB backup), hash (`sha256sum`) the snapshot manifest,
   and record who took it and when (UTC) — in the incident ticket, without secrets.
2. Preserve the failing input/artifact for crashes (e.g. the `bound_fuzz` input file,
   per [security policy](../SECURITY.md)).
3. Communications: single incident lead (§1) owns all external statements via
   **[OWNER TO COMPLETE — channel]**; security reports stay private until a fix ships
   ([security policy](../SECURITY.md)); user-facing text must not state a cause before
   it is verified.
4. Post-incident review within **[OWNER TO COMPLETE — target window]**: timeline,
   root cause with file/line references, what detection existed vs. what was missing,
   corrective actions with owners, and checklist updates to
   [mainnet readiness](mainnet-readiness.md) where a control was found missing.
5. Close the loop: every corrective action becomes a tracked, tested change — an
   incident that ends in a chat message has not been fixed.
6. For any release artifact involved in an incident, verify its SHA-256 **and** that the
   ELF/PE machine (`readelf -h`: x86_64 = 62, AArch64 = 183; PE = `0x8664`) matches the
   architecture in its filename before trusting it — a local `x86_64`-named tarball was
   previously found to contain AArch64 binaries (readiness doc item 5, corrected
   2026-12-14). Preserve the exact artifact bytes as found; do not rename or rebuild it
   in place.
