# BOUND mainnet deployment & verification procedures (prepared 2026-12-14)

Exact, copy-ready procedures for every remaining external gate. **Nothing here has been
executed against production** — each section needs the stated approval/access first.
Statuses/evidence live in [mainnet-readiness.md](mainnet-readiness.md) and the live
dashboard (`http://127.0.0.1:8766/readiness`); this file is the *how*.

## A. Commit + GitHub CI / TSan / Windows (approval + GitHub auth required)

```sh
git add src/seeder/dns.cpp src/seeder/dns.h src/seeder/dns_server.cpp src/seeder/dns_server.h \
        src/app/seeder_main.cpp tests/test_seeder.cpp docs/mainnet-readiness.md docs/incident-runbook.md
git commit -m "dns: serve both seed names from each seeder; update readiness evidence"
git add .gitlab-ci.yml && git commit -m "ci: add minimal GitLab CI configuration"   # separate, optional
git push origin main            # existing .github/workflows/ci.yml covers Linux, ASan/UBSan,
                                # TSan (threads job, native ubuntu runner), libFuzzer, Windows MSVC+Qt
gh workflow run ci.yml --ref main && gh run watch "$(gh run list --workflow ci.yml --limit 1 --json databaseId -q .[0].databaseId)"
```

Expected: all 5 jobs PASS **on the pushed commit** (first current-tree TSan-runtime and
MSVC/Qt evidence). Windows job first run builds Qt via vcpkg (~1 h, then cached).

## B. Release dry-run + artifact verification (no publishing)

```sh
gh workflow run release.yml --ref main   # workflow_dispatch = dry run, publishes nothing
gh run download <release-run-id> --dir artifacts
scripts/verify-release-artifacts.sh artifacts/*.tar.gz artifacts/*.zip artifacts/*.exe
sha256sum -c artifacts/SHA256SUMS
gh attestation verify <each artifact> --repo Sonic-Bound/Bound
```

Expected: `check` (tag/version/notes consistency), Windows x64, Linux x86_64 + aarch64
packages succeed; verifier prints every binary's ELF/PE machine matching its filename
(x86_64=62, AArch64=183, PE=`0x8664`). Tag/publish only on separate explicit approval.

## C. GitLab pipeline (authenticated session required — establish out-of-band, never in chat)

```sh
glab api projects/90292659 | python3 -c "import sys,json;d=json.load(sys.stdin);print(d.get('default_branch'),d.get('build_timeout'))"
glab api 'projects/90292659/runners'   # confirm hosted runners, tags, run_untagged
git push gitlab main                   # only after Phase-1 approval
```

Expected: `linux`, `sanitizers`, `fuzz` jobs pass untagged on hosted runners
(untagged → small Linux x86-64, 2 vCPU/8 GB; job cap 3 h).

## D. Production DNS multi-zone deployment (both hosts, approval + host access required)

Per host (GCP `136.86.151.244`, Azure `104.211.211.39`), as the seed operator:

```sh
# 1. Install the committed multi-zone seeder, keeping the previous binary for rollback:
sudo cp /usr/local/bin/bound-seeder /usr/local/bin/bound-seeder.prev
sudo install -m0755 bound-seeder /usr/local/bin/bound-seeder   # built from the approved commit
# 2. Serve BOTH names (replace <...> with this host's delegated names):
printf '%s\n' 'BOUND_SEEDER_OPTIONS="--dnsaddr <this-private-ip> --node 127.0.0.1 --host seed.bound.sarl --ns <seed-ns-name> --host seed2.bound.sarl --ns <seed2-ns-name>"' \
  | sudo tee /etc/bound/seeder-mainnet.conf
# 3. Restart the unit (contrib/systemd/bound-seeder@.service):
sudo systemctl restart bound-seeder@mainnet
sudo systemctl status bound-seeder@mainnet --no-pager
```

Verify from an independent resolver (both names × both IPs must answer):

```sh
for ip in 136.86.151.244 104.211.211.39; do
  for n in seed.bound.sarl seed2.bound.sarl; do echo "== @$ip $n"; dig +short @"$ip" "$n" A; done
done
```

Expected: NOERROR with A records for both names from both IPs (unrelated names still REFUSED).
Rollback: `sudo cp /usr/local/bin/bound-seeder.prev /usr/local/bin/bound-seeder`, restore the
previous one-pair `seeder-mainnet.conf`, `sudo systemctl restart bound-seeder@mainnet`.

## E. Independent mainnet node verification (second operator)

```sh
boundd --mainnet --datadir <fresh-separate-datadir> node --nolisten    # never wallet2/
bound-cli --mainnet --datadir <fresh-separate-datadir> getblockchaininfo
bound-cli --mainnet --datadir <fresh-separate-datadir> getblockhash 6609   # chainwork must equal params floor
```

Expected: both operators agree on tip hash/height/chainwork (ours at preparation time:
height 6766, tip `5eb53152…e22f`, chainwork `0x21b59b702fb5` — re-check live, chain grows).

## F. Second-machine restore rehearsal (owner-operated, seed never leaves machine 2)

Use `scripts/restore-drill.sh` on the independent machine (guards refuse production paths;
seed entered via hidden prompt, never printed/logged/stored here). Compare **first receiving
address + balance at equal height** with the source test wallet, then wipe the drill datadir.
Same-host rehearsals do **not** count as PASS for this gate.

## G. Off-device security probe (from an independent network only)

```sh
scripts/off-device-probe.sh <node-host> mainnet      # expect: 7333 OPEN, all others closed
scripts/off-device-probe.sh <node-host> testnet      # expect: 18333 OPEN, all others closed
```

Save raw output with timestamp/source as evidence. Any unexpected OPEN port is an incident
(see [incident-runbook.md](incident-runbook.md)), not a silent firewall change.

## H. Owner information still required

Every `[OWNER TO COMPLETE]` field in the incident runbook (24/7 contacts and time targets,
release/GitLab approvers, code-signing holder, DNS registrar holder and change procedure,
seed/explorer operators, exchange approvers, backup locations/retention/custodians, GitHub
recovery, status channel, restore approver, communication channel, review window), plus a
decision on a Windows code-signing certificate. Supply verbatim — nothing is invented here.
