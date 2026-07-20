# Engineering lesson trust

`public-key.pem` is reviewed provisioning material for the durable engineering-lesson
signing key. It is not the release-manifest key and must not rotate with deployments.

Production retrieval trusts only the root-owned regular file at
`/root/.hermes/engineering-lessons/public-key.pem`. An operator provisions that file
from the exact reviewed commit:

```bash
install -d -o root -g root -m 0700 /root/.hermes/engineering-lessons
install -o root -g root -m 0444 \
  lesson-trust/public-key.pem \
  /root/.hermes/engineering-lessons/public-key.pem
test ! -L /root/.hermes/engineering-lessons/public-key.pem
sha256sum \
  lesson-trust/public-key.pem \
  /root/.hermes/engineering-lessons/public-key.pem
```

The two hashes must match. Runtime code never falls back to the mutable checkout copy
or `/root/.hermes/release-manifest/public-key.pem`.

The lesson-signing private key remains outside the repository and Maya. The default
operator location is `$HOME/.codex/signing/engineering-lessons/private-key.pem`, inside
a `0700` directory with file mode `0600`. Never print, commit, upload, or copy it into a
release. An encrypted backup requires a separate operator decision; if none is approved,
record that accepted risk because key loss blocks new lesson writes.

For a rotation:

1. Generate a new Ed25519 key in the protected operator directory.
2. Re-sign every unchanged canonical `*.receipt.json` file and verify each detached
   signature against the new public key.
3. Update `lesson-trust/public-key.pem`, the detached signatures, and the key fingerprint
   in the review evidence.
4. Run the complete lesson test file and verify every stored record is retrievable.
5. Merge the reviewed commit, provision the new host public key, and only then activate
   the matching release.

Git history is the authoritative transition log: receipt bytes and their SHA-256
identifiers remain unchanged, while the old public key and detached signatures remain
recoverable from the parent commit.

The 2026-07-19 rotation separated lesson provenance from the per-deployment manifest
key after a manifest-key rotation made valid lessons invisible to default searches.
