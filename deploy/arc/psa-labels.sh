#!/usr/bin/env bash
# Enforce Kubernetes Pod Security Admission (PSA) labels on ARC namespaces.
#
# - Controller namespace (default: arc-systems):
#     enforce=baseline  (no privileged pods, hostNetwork, hostPath, or hostPID)
#     audit=restricted  (visibility into restricted-profile gaps)
#     warn=restricted
#
# - Runner namespace (default: arc-runners):
#     When DinD sidecar mode is enabled (RUNNER_PRIVILEGED=true, default):
#       enforce=privileged (required by privileged dockerd sidecar)
#       audit=restricted
#       warn=restricted
#       Compensating controls: strict fork-PR ban, default-deny egress
#       NetworkPolicy (networkpolicy-runners.yaml), and optional micro-VM
#       RuntimeClass (e.g. Kata Containers).
#     When DinD sidecar is disabled (RUNNER_PRIVILEGED=false, no-dind mode):
#       enforce=baseline (recommended whenever jobs do not need Docker)
#
# Usage:
#   ./psa-labels.sh
#   CONTROLLER_NAMESPACE=arc-systems RUNNER_NAMESPACE=arc-runners \
#     RUNNER_PRIVILEGED=false KUBECTL_ARGS="--context my-cluster" ./psa-labels.sh
#
# Idempotent: safe to re-run at any time (--overwrite).

set -euo pipefail

CONTROLLER_NAMESPACE="${CONTROLLER_NAMESPACE:-arc-systems}"
RUNNER_NAMESPACE="${RUNNER_NAMESPACE:-arc-runners}"
RUNNER_PRIVILEGED="${RUNNER_PRIVILEGED:-true}"
KUBECTL_BIN="${KUBECTL_BIN:-kubectl}"
# Optional extra flags such as "--kubeconfig ~/.kube/config --context my-ctx".
KUBECTL_ARGS="${KUBECTL_ARGS:-}"

# Additional non-privileged support namespaces to enforce at baseline (space-separated).
EXTRA_BASELINE_NAMESPACES="${EXTRA_BASELINE_NAMESPACES:-}"

# shellcheck disable=SC2086
kctl() {
  "$KUBECTL_BIN" $KUBECTL_ARGS "$@"
}

apply_psa() {
  local ns="$1"
  local enforce_level="$2"
  echo "Labeling namespace '${ns}' (enforce=${enforce_level}, audit=restricted, warn=restricted)"
  kctl label namespace "$ns" \
    "pod-security.kubernetes.io/enforce=${enforce_level}" \
    "pod-security.kubernetes.io/audit=restricted" \
    "pod-security.kubernetes.io/warn=restricted" \
    --overwrite
}

apply_psa "$CONTROLLER_NAMESPACE" "baseline"

if [[ "$RUNNER_PRIVILEGED" == "true" ]]; then
  apply_psa "$RUNNER_NAMESPACE" "privileged"
else
  apply_psa "$RUNNER_NAMESPACE" "baseline"
fi

for ns in $EXTRA_BASELINE_NAMESPACES; do
  apply_psa "$ns" "baseline"
done

echo
kctl get namespace "$CONTROLLER_NAMESPACE" "$RUNNER_NAMESPACE" \
  -L pod-security.kubernetes.io/enforce \
  -L pod-security.kubernetes.io/audit \
  -L pod-security.kubernetes.io/warn
