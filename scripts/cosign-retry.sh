#!/usr/bin/env bash
# Runs cosign with its arguments, retrying with backoff. The public Sigstore
# services (Fulcio, Rekor) fail now and then for a few minutes; a release
# should wait those out rather than fail. Usage: cosign-retry.sh sign --yes REF
# RETRY_DELAYS (seconds, space-separated) overrides the waits, e.g. in tests.
set -euo pipefail

read -ra delays <<< "${RETRY_DELAYS:-30 90 180}"
attempt=1
until cosign "$@"; do
  if [ "$attempt" -gt "${#delays[@]}" ]; then
    echo "cosign failed after ${attempt} attempts" >&2
    exit 1
  fi
  delay=${delays[$((attempt - 1))]}
  echo "cosign failed (attempt ${attempt}), retrying in ${delay}s" >&2
  sleep "$delay"
  attempt=$((attempt + 1))
done
