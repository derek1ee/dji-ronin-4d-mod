# DJI Ronin 4D — Cryptographic Commitments

I have working methods for two things on the DJI Ronin 4D with the X9-6K camera, firmware 01.05.1802:

- **ProRes on CFexpress** (v1 and v2): recording ProRes 422HQ, 4444XQ, and RAW on standard CFexpress Type B cards, without DJI PROSSD.
- **Open gate** (6008x4016, 3:2): chosen from the camera's own menu, recorded as ProRes RAW, played back on the camera, with LiDAR autofocus.

## Open gate revealed (2026-12-03)

The open-gate method is now public. `commitment_og-reveal.json` reveals the 12 sealed open-gate leaves (4–15). The v1 leaves stay sealed.

```bash
python3 verify_commitment.py commitment_og-reveal.json
```

The root must be the open-gate root below. The scripts that apply this method are on the [`mods`](https://github.com/derek1ee/dji-ronin-4d-mod/tree/mods) branch.

## Open gate (2026-12-02)

I have a working method for open gate (6008x4016, 3:2) on the X9-6K. Open Gate is chosen from the camera's own image-area menu. The camera records it as ProRes RAW at 24.00 and 23.976 fps and plays the clips back, and LiDAR autofocus works in open gate.

This commitment is a new tree of 16 leaves: 4 public and 12 sealed. It holds none of the v1 or v2 leaves, so it can be revealed on its own while v1 stays sealed. Its public leaf 2 names the v1 and v2 roots.

```bash
# Verify the open-gate commitment (4 public leaves, 12 sealed)
python3 verify_commitment.py commitment_og.json

# Check its timestamp (needs the OpenTimestamps client)
ots verify commitment_og.json.ots
```

- Open-gate root: `808e143bfb88f91034b4001183a3c306b77a109b0e5a49705d6f6c0f39ecbb76`
- Timestamp: `commitment_og.json.ots`, stamped 2026-12-02, with a Bitcoin block attestation.
- The v1 and v2 roots are in public leaf 2 and in the fields `v1_merkle_root` and `v2_merkle_root`.

The public leaves:

- **Firmware** 01.05.1802, with its Android build string.
- **Camera**: X9-6K (IMX410 sensor), camera component 10.02.02.37.
- **Prior commitments**: the v1 and v2 roots.
- **Claim**: what the method does, as in the first paragraph of this section.

The sealed leaves state the files, their stock and changed SHA-256, how each part works, the procedure, and what was verified on the camera and when. When the open-gate scripts are published on the `mods` branch, I will publish `commitment_og-reveal.json`, which holds the 12 sealed leaves:

```bash
python3 verify_commitment.py commitment_og-reveal.json
```

The root must be the open-gate root above.

## v2 revealed (2026-12-02)

The v2 method is now public. `commitment_v2-only-sealed.json` reveals the 6 v2 leaves (14–19). The v1 leaves stay sealed.

```bash
python3 verify_commitment.py commitment_v2-only-sealed.json
```

The root must be the v2 root below. The scripts that apply this method are on the [`mods`](https://github.com/derek1ee/dji-ronin-4d-mod/tree/mods) branch.

## v2 — Second method discovered (2026-11-19)

A second, simpler method was found that requires no binary patching.

The v2 commitment extends the original tree from 14 to 20 leaves, adding 6 sealed leaves covering this new approach. The original 14 leaves (and their nonces) are preserved unchanged, so v1 proofs remain valid.

```bash
# Verify v2 (3 public leaves, 17 sealed)
python3 verify_commitment.py commitment_v2.json

# Verify v1 (original, unchanged)
python3 verify_commitment.py commitment.json
```

- v1 root: `061fa578e8e2bfac92a9d0df697ef57f109da4fdbf1d2ee4f6ef43bd19d563a1`
- v2 root: `edffe141ca38e6aa7576f86f11e1e34f0d8b941f0c3fc0a4c2fac84225b92573`
- v2 references v1 root in `v1_merkle_root` field for chain continuity

## What the v1 public leaves prove

- **Firmware 01.05.1802** — the exact build this targets
- **Camera component 10.02.02.37** — the specific camera module version
- **Original library SHA-256** — proves I held the actual binary from this firmware. Anyone with the same firmware can independently compute this hash and confirm it matches.

## Commitment details

- Scheme: `merkle-sha256-ds-v1` (domain-separated SHA-256 Merkle tree)
- v1: 14 leaves (3 public, 11 sealed)
- v2: 20 leaves (3 public, 17 sealed) — extends v1 with a second method
- Open gate: 16 leaves (4 public, 12 sealed) — a separate tree
- Leaf encoding: canonical JSON, SHA-256 with 0x00 domain prefix
- Node encoding: SHA-256 with 0x01 domain prefix
- Each sealed leaf has a 256-bit random nonce (public leaves: 128-bit)
- v1, v2 and open gate are timestamped with OpenTimestamps (Bitcoin block attestation)

No dependencies beyond Python 3 stdlib.

## Later

When the procedures are published, sealed files will be released. The methods can be revealed independently:

- **Open gate** (`commitment_og-reveal.json`) — reveals the 12 sealed open-gate leaves; v1 stays sealed (published 2026-12-03)
- **v2 only** (`commitment_v2-only-sealed.json`) — reveals the 6 new v2 leaves while keeping v1 sealed (published 2026-12-02)
- **v1 only** (`commitment-sealed.json`) — reveals the original 11 sealed v1 leaves
- **Both** (`commitment_v1_v2-sealed.json`) — reveals all 20 leaves at once

Run the verifier against any of these to confirm the leaves match the published roots.
