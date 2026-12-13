# Exchange integration

This is the interface an exchange can build against today. It uses the node's existing JSON-RPC;
it adds no listing, price, liquidity or market data, and it never invents a balance. Read
[mainnet readiness](mainnet-readiness.md) first: mainnet's operational checks are not complete just
because this interface exists.

## Security model

- The node's RPC listens on **127.0.0.1 only** and authenticates with the random cookie in
  `<datadir>/.cookie`. Never expose the RPC port, copy the cookie to a public host, or put it in a
  web page.
- The exchange process runs on the same host as the node. Remote administration goes through SSH or
  an authenticated TLS proxy, never a public RPC bind.
- The helper `contrib/exchange/bound_exchange.py` is **read-only**. It never unlocks the wallet,
  signs, or broadcasts. Withdrawals are a separate, reviewed step.
- JSON-RPC amounts are parsed as exact `Decimal` (`parse_float=Decimal`) in both the exchange
  adapter client and the web server, so monetary values never pass through binary float
  internally; Decimals are converted to JSON numbers only when serializing out (and, for
  management-action request bodies, fractional Decimals are converted to canonical money
  TEXT before SQLite binding). The mining management store likewise keeps session rewards
  as exact-decimal TEXT (migration 4, which also canonicalizes legacy REAL values —
  including scientific-notation dust such as `1.0e-08` — to plain decimal on upgrade).
- Keep the node's wallet locked except for the shortest withdrawal window. `walletpassphrase` takes
  a timeout; `walletlock` forgets the seed immediately.
- Treat the node wallet as a **hot wallet**. There is no raw-transaction/cold-storage RPC in this
  interface. If the exchange needs offline signing, it must build and audit that separately.

## Prerequisites

1. A BOUND node on the right network with the address index on:

       boundd --mainnet node --index

   Without `--index`, `getaddressbalance`, `getaddressdeltas` and `getaddressutxos` stop with a
   clear error. The helper refuses to guess from incomplete wallet history.
2. The node's wallet created/restored and encrypted:

       bound-cli createwallet "<passphrase>"
       # or: bound-cli restorewallet "<passphrase>" "<24 words>"

3. A data directory readable only by the node/exchange user. The cookie is removed when the node
   stops. The helper reads it from `<datadir>/.cookie` or `--cookie`.

## Networks

| Network | RPC port | Default data directory | Address prefix |
|---|---|---|---|
| mainnet | 7332 | `~/.bound/mainnet` | `B` |
| testnet | 18332 | `~/.bound/testnet` | `9` |
| regtest | 18543 | `~/.bound/regtest` | `9` |

The helper requires `--network` and checks `getblockchaininfo.chain` before doing anything. It
also calls `validateaddress` on every address. A mainnet address is invalid on testnet, so a
misconfigured exchange fails closed instead of sending coins to the wrong chain. The ETH
adapter additionally pins the numeric `eth_chainId` (mainnet 1, Sepolia 11155111) in its
network config and refuses any node reporting a different chain ID; local dev configs
pin no ID.

## Deposit flow

### 1. Issue an address

For a wallet-backed deposit address:

    python3 contrib/exchange/bound_exchange.py --network mainnet new-address

`getnewaddress` returns one address from the node wallet. Store the mapping from your customer to
that address in the exchange's own database. The wallet seed remains the only backup needed; do not
copy keys or the seed into the exchange database.

### 2. Watch for value

Poll (or run as a service) the read-only helper:

    python3 contrib/exchange/bound_exchange.py --network mainnet deposits \
      --address B... --min-confirmations 6 \
      --state /var/lib/exchange/bound-deposits.json --watch 3600 --interval 30

Each event is one JSON line:

```json
{"event":"deposit","txid":"…","height":123456,"confirmations":6,"confirmed":true,
 "received":"1.25000000","spent":"0.00000000","delta":"1.25000000","time":1795000000}
```

The state file (mode `0600`) remembers confirmed deposits. A later run emits only new deposits. If
a remembered transaction disappears from the confirmed index, the helper emits:

```json
{"event":"reorg_or_unconfirmed","txid":"…","previous_height":123456,
 "previous_received":"1.25000000","min_confirmations":6}
```

Treat that as a reversal and re-check the transaction with `getrawtransaction`/`gettransaction`
before crediting or re-crediting it.

### 3. Decide confirmations

Confirmations are `tip_height - block_height + 1`. The helper reports them for every delta and
utxo. A starting policy:

| Deposit | Confirmations before credit | Notes |
|---|---|---|
| Normal | 6 | about one hour on mainnet |
| Large / high risk | 12–24 | exchange policy, not a consensus rule |
| Coinbase output | 100 | consensus maturity; the helper lists these under `immature_coinbase` and sets `mature` |
| Reorged / missing | 0 | never credit; reverse if already credited |

A deposit is not final because it is in the mempool. `getaddressdeltas` covers confirmed history
only; to see pending wallet transactions use `listtransactions`/`gettransaction` (the wallet must
contain the address) or the explorer's `/mempool` page. Do not credit pending value.

### 4. Reconcile

    python3 contrib/exchange/bound_exchange.py --network mainnet reconcile --address B...

The JSON contains:

- `confirmed.balance`, `confirmed.received`, `confirmed.sent`, `confirmed.txcount`, `confirmed.utxos`;
- `deposits[]` with confirmations and spent/received deltas;
- `immature_coinbase[]` with maturity;
- `tip_height` and `best_block_hash`.

Compare this with the exchange ledger. A mismatch is an incident, not a reason to edit the chain or
the wallet.

## Withdrawal flow

Withdrawals run through the exchange database (`ExchangeDB`) and the persistent
service; the read-only adapters and `JsonRpcClient` never broadcast. The sequence is:

### 1. Request: validate and reserve

`PersistentDepositScanService.plan_withdrawal(network, destination, amount, user_id,
asset_id, fee_estimate, idempotency_key)`:

- checks the asset exists, is `active`, and matches the network's coin;
- validates the destination with the adapter (`validateaddress` for BOUND/BTC, local
  format/EIP-55 check for ETH) and confirms the connected chain;
- delegates to `ExchangeDB.request_withdrawal`, which atomically reserves
  `amount + fee` (available → locked) and records a `pending_approval` row with an audit
  trail. Amount/fee precision beyond the asset's decimals is rejected, never rounded.
- **Idempotency:** pass a unique `idempotency_key` per customer request. Re-submitting
  the same key returns the existing withdrawal without locking funds twice.

A read-only preview of the exact node call is still available without reserving anything:

    python3 contrib/exchange/bound_exchange.py --network mainnet withdraw-plan \
      --address B... --amount 1.25 --fee-rate 10

### 2. Admin approval or rejection

`approve_withdrawal` / `reject_withdrawal` require an existing user with
`role='admin'` who is **not** the requesting user (four-eyes); violations raise
`PermissionError`. Approval moves the withdrawal to `signed`. Rejection releases the
reservation exactly once (locked → available, status `rejected`); a second rejection or
any later approval/completion raises instead of moving funds again. `list_withdrawals`
is the admin queue.

### 3. Broadcast — only from `signed`, only on explicit authorization

Broadcasting lives in `contrib/exchange/adapters/broadcast.py`
(`BroadcastClient` + `broadcast_withdrawal`), separate from the read-only client, which
still blocks every broadcast method. It re-checks DB status `signed` before sending:

- The withdrawal is **claimed atomically** (`signed → broadcasting`) before any network
  send, so concurrent attempts cannot double-pay; only the claim holder sends.
- **BOUND/BTC:** `sendtoaddress` via the node wallet. If the operator supplies a
  passphrase it is used for a short unlock window and the wallet is re-locked in a
  `finally` block (including after an unlock timeout); passphrases are never stored.
  The reserved fee is an accounting reservation only and is **never** passed as the
  `sendtoaddress` fee-rate parameter (that parameter is a per-byte rate); sends use
  `[destination, amount]` and let the node estimate its fee.
- **ETH:** no keys are ever held by this code. The operator signs externally and
  supplies the raw transaction hex; only `eth_sendRawTransaction` of that exact payload
  is broadcast. The payload is RLP-decoded and verified (chain/recipient/value) before
  sending, its Keccak-256 hash is computed locally (original Keccak padding, not
  SHA3-256) and must equal the node-returned hash, and the sent transaction is then
  looked up and re-verified (recipient, value, successful receipt) before recording.
- On success the txid is recorded (`broadcast` status, `broadcast_at`).
- **Unknown outcome (timeout/no response):** the withdrawal is marked
  `broadcast_unknown` in its audit trail, stays `signed` with funds locked, and is
  **never automatically resent** — for BOUND/BTC a resend would create a new
  transaction. Reconcile first with `reconcile_broadcast(db, adapter, withdrawal_id,
  txid)`, which looks the txid up via the read adapter and records it only on a match.
- **Definitive node rejection:** recorded as `broadcast_failed`; status stays `signed`
  for an explicit operator retry after fixing the cause.

### 4. Verified completion

`complete_withdrawal(withdrawal_id, tx_id)` requires status `broadcast` and a tx_id
matching the recorded broadcast. It debits `amount + fee` from the user's total, posts
the balanced `withdrawal_completion` ledger pair, and marks the withdrawal `completed`.
Completing twice, or with a wrong/missing txid, raises and moves nothing.

Manual fallback (operator-run, outside the service): review with `withdraw-plan`, then

    bound-cli walletpassphrase "<passphrase>" 60
    bound-cli sendtoaddress "B..." "1.25000000" "10"
    bound-cli walletlock
    bound-cli gettransaction "<txid>"

Confirm the txid, destination, amount and fee before telling the customer it is sent. A
transaction in the mempool is not confirmed. If it is stuck, `bumpfee "<txid>"
[fee_rate]` replaces it (full RBF). Never create a second withdrawal for the same request
until the first is provably dropped or replaced.

### 4. Withdrawal controls

- Maintain an address allow-list and a per-withdrawal/per-day amount limit outside the node.
- Keep the hot wallet balance small; sweep excess to an offline wallet through a reviewed process.
- Run the node wallet locked by default. Unlock only around a reviewed withdrawal, with a short
  timeout.
- Treat `dumpseed` as a break-glass operation: it is available on loopback RPC but is deliberately
  absent from the web wallet's allow-list. Never log its result.

## RPC reference used here

All methods are JSON-RPC 2.0 POSTs to `http://127.0.0.1:<port>/` with the cookie as HTTP Basic auth.

| Method | Params | Use |
|---|---|---|
| `getblockchaininfo` | – | network name, height, tip hash |
| `getindexinfo` | – | whether `--index` is on and synced |
| `validateaddress` | `address` | network/address check |
| `getaddressbalance` | `address` | confirmed balance, received, sent, txcount, utxos |
| `getaddressdeltas` | `address [count] [skip]` | confirmed received/spent deltas, newest first |
| `getaddressutxos` | `address [count] [skip]` | unspent outputs, confirmations, coinbase flag |
| `getnewaddress` | – | fresh deposit address from the wallet |
| `getwalletinfo` | – | balance, txcount, locked state |
| `gettransaction` | `txid` | wallet transaction, confirmations, block hash |
| `getrawtransaction` | `txid [verbosity]` | chain/mempool transaction |
| `getmempoolentry` | `txid` | fee, size, time in mempool |
| `sendtoaddress` | `address amount [fee_rate] [memo]` | withdrawal, wallet must be unlocked |
| `sendall` | `address [fee_rate] [memo]` | sweep, wallet must be unlocked |
| `bumpfee` | `txid [fee_rate]` | replace a stuck withdrawal |
| `walletpassphrase` | `passphrase timeout` | unlock for a bounded time |
| `walletlock` | – | lock immediately |

`getaddress*` methods need `--index`. `send*` and `bumpfee` need an unlocked wallet.

## Reconciliation checklist

- [ ] Every customer deposit address is in the exchange database with a network tag.
- [ ] The node's `getblockchaininfo.chain` matches the expected network.
- [ ] The deposit watcher's state file is on durable storage, mode `0600`, and backed up.
- [ ] Confirmations are counted from the node's tip, not from wall-clock time.
- [ ] Coinbase outputs are not credited before 100 confirmations.
- [ ] Reorg events reverse credits and open an incident.
- [ ] Withdrawal idempotency keys prevent duplicate sends.
- [ ] Hot-wallet balance is capped; the seed backup is tested offline.
- [ ] The RPC port is closed to the internet; the cookie is not in any web/JS/database.
- [ ] The web wallet is loopback-only or behind an authenticated TLS proxy.
- [ ] Daily: compare `getbalance`, `listunspent` and the exchange ledger; investigate every difference.

## Failure behaviour

- Node down or cookie missing: the helper exits non-zero with a message; it does not retry into a
  false balance.
- `ExchangeDB.backup_to()` / `checkpoint()` during an open transaction raise `RuntimeError`
  immediately (same lifecycle guard as `close()`/`initialize()`): backing up uncommitted state
  would either hang forever or snapshot state the source later rolls back. `checkpoint()` also
  raises when the WAL checkpoint cannot complete (busy) instead of silently leaving an
  unsafe-to-copy database.
- Address from another network: `validateaddress` fails; the helper stops.
- Index off: the helper stops and tells you to start the node with `--index`.
- State file corrupt: the helper stops rather than re-emitting or silently dropping deposits.
- A previously confirmed deposit disappears: `reorg_or_unconfirmed`; re-check before acting.
- ETH deposits are credited only with a successful receipt (`status 0x1`): reverted
  transfers (`0x0`), missing receipts, and malformed/unknown receipt statuses are never
  returned by the scanner and never credited, regardless of confirmation depth.
- Self-trades are prevented on every execution path, including the legacy
  `ExchangeDB.match_order` API (same user on both sides → `ValueError`, nothing booked).
- Dashboard deposit aggregates are summed in exact `Decimal` (never SQL float `SUM()` over
  the TEXT amount columns, which reported e.g. 0.1 + 0.2 as 0.30000000000000004); amounts
  are rendered in canonical plain decimal.
- Reorg reversal of a credited deposit posts exactly one compensating ledger pair and
  deducts available-then-locked funds. If the credited coins were already spent or
  withdrawn, the reversal fails closed (raises, rolls back, deposit stays credited) for
  manual incident handling rather than silently clamping balances.
- If a reversal consumed part or all of a pending withdrawal's locked reservation,
  rejecting that withdrawal settles only what is still locked (the shortfall was already
  debited by the reversal — releasing it again would double-credit); the audit trail
  records both amounts. Broadcast claiming likewise refuses a withdrawal whose locked
  backing is below its need, so reversed funds can never be paid out.
- Wallet locked: `withdraw-plan` reports it; `sendtoaddress` fails until a reviewed unlock.

## Tests

    python3 -m unittest discover -s contrib/exchange -v
    python3 -m unittest discover -s web/tests -v

The tests use a fake RPC and temporary files. They never touch a real wallet, cookie or chain.
