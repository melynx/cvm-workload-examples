# Portal socket and verifierd dashboard

The dashboard uses one stateless verifierd on a private Unix socket.
The parent and the verifier share a format 18 directory. The socket peer
does not mount it. The dashboard submits the same format 3 session evidence
and challenge twice. Each request carries the expected `base_image` and
`workload`, the `session_evidence` and the original `expected_challenge`.

- `POST /v1/verify/session-bundle/chain` sends the measured registry settings.
- `POST /v1/verify/session-bundle/trust-packs` sends both signed archives
  as unpadded base64url and their measured publisher public keys.

Both calls check Intel TDX collateral online by default.
`GET /v1/config` reports only the allowed Portal ports and network ranges.
The dashboard reads trust details from each verification response.

The dashboard image uses `USER 0:1000`. UID 0 lets it use its own Portal
socket. GID 1000 matches the verifierd socket group. Both services use
`gid-group = "verifier"` so the group maps to the same host group.
Keep the verifierd socket at mode `0660`. The dashboard mounts the
directory read-only and can still connect to the socket.

The dashboard collects the three pre-session responses before opening
its HTTP listener. Portal waits for `/healthz` using `[workload.readiness]`.
This keeps session registration from racing the checks for HTTP 503.

The dashboard is available on TCP port 3300. The machine-readable result is
available at `/api/snapshot`.

```sh
curl -fsS http://VM_IP:3300/api/snapshot | jq
```

The dashboard shows:

- the chain verifier's authority coordinates and observed trust-input sources;
- each verified trust pack's kind, issuer, revision, validity window, and digest;
- the measured trust-pack publisher public keys;
- the session binding reported by each verifier;
- the shared Intel TDX collateral source;
- the assumptions that remain outside the proof, including the lack of pack
  digest pins;
- every portal route, readiness, signing, session-rotation, socket-isolation,
  platform, and verifier check.

## Why this run uses local session binding

Set the deployment target's `registration` field to `"off"`. The portal then
commits a local-bound hardware session.

Trust authority and session binding are separate choices. The chain verifier
can verify a local-bound session while still reading policy from Solidity.
Trust-pack mode has no trusted chain coordinates, so it cannot authenticate a
chain-bound session. Local binding lets both policy authorities verify the
same evidence. The dashboard requires this setup and fails if the evidence is
chain-bound.

This test does not prove that the session was registered on chain. A caller
that relies on registration must separately require chain-bound evidence.

## Build inputs

Atakit pulls the [public verifierd v0.1.0 image](../README.md#verifierd-v010)
by digest during the build and bundles it in the workload. No GHCR login
or local verifier archive is required.

[Verify the downloaded digest](../README.md#verifierd-v010) before
building. The `.atawl` pins this verifier as part of the measured workload.

You also need a GCP vTPM AK root certificate that you already trust. Treat it
as a publisher input. Do not trust a new root only because the session under
test supplied it.

Run the build helper from this directory:

```sh
./scripts/build-e2e.sh \
  --gcp-ak-root-cert /path/to/gcp-ak-root.pem \
  --chain-rpc-url http://hoodi-fork.example:8545 \
  --chain-id 31337 \
  --session-registry 0x0123456789abcdef0123456789abcdef01234567
```

Use the live chain coordinates after the clean fork reset and contract graph
deployment. The helper requires them for every build. It replaces the explicit
placeholders in a staged copy of `atakit-workload.toml`; it does not change the
checked-in manifest. This prevents a new archive from silently measuring a
registry address from an older fork.

The helper performs these steps in order:

1. It stages the workload source and injects the supplied chain RPC URL, chain
   ID, and `SessionRegistry` address into the measured environment.
2. It runs `atakit-imgbuild measurement-pack` for
   `automata-linux:v0.4.2-debug` unless `--measurement-pack` supplies an
   existing pack.
3. It builds `portal-socket-dashboard-v0.3.0.atawl`.
4. It builds `collateral.atatp` from the trusted GCP AK root.
5. It builds `workload.atatp` from the workload archive and measurement pack.

Outputs are written below `.runtime/`. The helper prints the exact workload
archive and unmeasured-data root to use for deployment.

The manifest measures the publisher public key used by the local `owner` key.
The helper refuses a different key. You may set `WORKLOAD_SIGNING_KEY` or
`COLLATERAL_SIGNING_KEY` to aliases for the same provisioned key.

## Publish and deploy

The chain verifier needs the v0.3.0 workload policy in the configured
`hoodi-fork` registry. Publish the archive printed by the helper:

```sh
atakit workload publish \
  .runtime/build/portal-socket-dashboard-v0.3.0.atawl \
  --chain hoodi-fork --yes
```

Then deploy with a GCP TDX target whose effective registration mode is off:

```sh
atakit cloud deploy \
  .runtime/build/portal-socket-dashboard-v0.3.0.atawl \
  --unmeasured-data-root .runtime/unmeasured \
  --target GCP_TDX_REGISTRATION_OFF_TARGET
```

The workload measures the publisher public keys and the registry settings.
The dashboard reads both archives from unmeasured data on each check.
Verifierd validates their signatures and validity windows. The results show
which digests were used. The workload accepts any current pack from the
corresponding trusted publisher. Pinning the workload pack inside the same
workload would create a circular dependency.
