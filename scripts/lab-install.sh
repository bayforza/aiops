#!/usr/bin/env bash
# Install the AIOps Copilot chart into the kind lab cluster (namespace aiops).
# Usage: scripts/lab-install.sh <admin-password>     (normally through `make lab-install`)
set -euo pipefail

context="$(kubectl config current-context)"
if [[ "$context" != kind-* ]]; then
  echo "refusing: current kubectl context is '$context', not a kind cluster" >&2
  exit 1
fi

password="${1:?admin password}"
image="${IMAGE:-aiops-copilot:dev}"

# The hash is made by the image itself: nothing to install on the Mac.
hash="$(docker run --rm "$image" hash-password --password "$password")"
secret="$(openssl rand -hex 32)"

helm upgrade --install aiops-copilot charts/aiops-copilot -n aiops --create-namespace \
  -f charts/aiops-copilot/examples/lab-values.yaml \
  --set-string "config.auth.users[0].username=admin" \
  --set-string "config.auth.users[0].role=admin" \
  --set-string "config.auth.users[0].password_hash=${hash}" \
  --set-string "secrets.values.AIOPS_SESSION_SECRET=${secret}"

kubectl -n aiops rollout status deploy/aiops-copilot --timeout 5m
echo "UI: make lab-ui, then http://localhost:8080/ui/ (admin / the password you gave)"
echo "The model download runs in the background: kubectl -n aiops logs -f job/aiops-copilot-ollama-pull-<revision>"
