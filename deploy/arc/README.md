# Self-Hosted Kubernetes ARC Reference Deployment (`deploy/arc/`)

`recursion-foundry-ci` works out of the box on **GitHub-hosted runners (`ubuntu-latest`)** with zero cluster infrastructure. Use this reference deployment only when you want self-hosted [GitHub Actions Runner Controller (ARC)](https://docs.github.com/en/actions/hosting-your-own-runners/managing-self-hosted-runners-with-actions-runner-controller/about-actions-runner-controller) runners on Kubernetes (for example, to connect runners to an internal LLM gateway, private container registry, or high-RAM test environment).

> **Security prerequisite:** Read [`../../SECURITY.md`](../../SECURITY.md), [`../../docs/threat-model.md`](../../docs/threat-model.md), and [`../../docs/sandboxing-and-networking-lessons.md`](../../docs/sandboxing-and-networking-lessons.md) before deploying self-hosted runners.

---

## Files in This Directory

| File | Purpose |
| --- | --- |
| `values-runner-scale-set.example.yaml` | Parameterized Helm values for `gha-runner-scale-set` with ephemeral `emptyDir` storage, `automountServiceAccountToken: false`, resource + `ephemeral-storage` caps, **No-DinD default**, and a fully-commented opt-in DinD block with its risks spelled out. |
| `networkpolicy-runners.yaml` | Default-deny Ingress + Egress `NetworkPolicy` set for the runner namespace. Allows only DNS, explicit internal services (optional), and HTTPS-only public internet while blocking RFC1918 (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), cloud metadata (`169.254.0.0/16`), CGNAT, benchmark/reserved ranges, and node IPs. |
| `psa-labels.sh` | Idempotent script enforcing Kubernetes Pod Security Admission labels (`baseline` on controller/support namespaces; `privileged` on the runner namespace only when DinD is explicitly enabled, `baseline` in the default No-DinD mode). |

> **Note on `seccompProfile: RuntimeDefault`:** it meaningfully hardens the *unprivileged* runner container in No-DinD mode. It is **void for the privileged DinD sidecar** (`privileged: true` disables seccomp enforcement for that container) — do not count it as a DinD control; the real DinD compensating controls are the fork-PR ban, egress policy, and trusted-contributor scope.

---

## Architecture & Trust Boundaries

- **Separate namespaces:** Install the ARC controller + scale-set listeners in `arc-systems` (PSA `enforce=baseline`) and ephemeral runner pods in `arc-runners`. In ARC chart `v0.15.0+`, listener pods automatically run in the controller namespace rather than the runner namespace.
- **Dedicated ARC GitHub App:** Use a **third** GitHub App solely for ARC runner registration (repo `Administration: read/write` or org `Self-hosted runners: read/write`), separate from the Worker App and Reviewer App. Never mount the ARC registration private key into runner pods.
- **Ephemeral pods & storage:** Every workflow job receives a fresh pod with `emptyDir` volumes (`work`, `dind-sock`, `dind-externals`) that are destroyed on job exit. Never attach persistent hostPath or shared RWX PVCs to runner pods.
- **Scale-to-zero (`minRunners: 0`):** Keeps idle attack surface at zero. Note that jobs queue briefly (~15–45s) during cold scale-up.

---

## Deployment Steps

### 1. Create Namespaces & Apply Pod Security Admission Labels

```bash
kubectl create namespace arc-systems --dry-run=client -o yaml | kubectl apply -f -
kubectl create namespace arc-runners --dry-run=client -o yaml | kubectl apply -f -

# For DinD sidecar mode (default):
./deploy/arc/psa-labels.sh

# Or for hardened No-DinD mode (enforces PSA baseline on arc-runners too):
RUNNER_PRIVILEGED=false ./deploy/arc/psa-labels.sh
```

### 2. Apply Default-Deny NetworkPolicies

Edit `deploy/arc/networkpolicy-runners.yaml`:
- Replace the RFC 5737 placeholder `198.51.100.10/32` with your Kubernetes node IP(s).
- Keep or remove the optional internal policies (`allow-llm-gateway-egress`, `allow-observability-egress`, `allow-internal-registry-egress`) to match your cluster.

Then apply:

```bash
kubectl apply -f deploy/arc/networkpolicy-runners.yaml
```

> **CNI note (k3s / kube-router):** If you add any egress policy targeting a Kubernetes Service ClusterIP (for example, an in-cluster API server or NodePort service), remember that `kube-router` evaluates egress rules **post-DNAT**. Always target backend pods via `namespaceSelector` + `podSelector` or allow the post-DNAT endpoint IP:port explicitly. See [`../../docs/sandboxing-and-networking-lessons.md`](../../docs/sandboxing-and-networking-lessons.md).

### 3. Install the ARC Controller (Pinned Chart Version)

```bash
ARC_CHART_VERSION="0.15.0"

helm upgrade --install arc \
  oci://ghcr.io/actions/actions-runner-controller-charts/gha-runner-scale-set-controller \
  --version "${ARC_CHART_VERSION}" \
  --namespace arc-systems
```

> **CRD upgrade note:** Helm does not upgrade CRDs automatically on chart upgrades. When upgrading across ARC versions with schema changes (such as `0.14.x -> 0.15.0`), pull and untar the controller chart and apply its CRDs using server-side apply (`kubectl apply --server-side --force-conflicts -f <chart>/crds/`) before upgrading the scale set.

### 4. Create the ARC GitHub App Secret

Never commit private keys or secrets to Git. Upsert idempotently:

```bash
kubectl create secret generic arc-github-app \
  --namespace arc-runners \
  --from-literal=github_app_id="<ARC_APP_ID>" \
  --from-literal=github_app_installation_id="<ARC_INSTALLATION_ID>" \
  --from-file=github_app_private_key=/path/to/arc-app.private-key.pem \
  --dry-run=client -o yaml | kubectl apply -f -
```

### 5. Deploy the Runner Scale Set

Copy and customize `values-runner-scale-set.example.yaml` (keep your local copy outside Git or gitignored if it contains environment-specific endpoints):

```bash
cp deploy/arc/values-runner-scale-set.example.yaml values-runner-scale-set.local.yaml
# Edit githubConfigUrl, runnerScaleSetName, image pins, and optional env vars.

helm upgrade --install ci-agents \
  oci://ghcr.io/actions/actions-runner-controller-charts/gha-runner-scale-set \
  --version "${ARC_CHART_VERSION}" \
  --namespace arc-runners \
  -f values-runner-scale-set.local.yaml
```

### 6. Verify Before Pointing Production Workflows

1. Confirm NetworkPolicy enforcement from an ephemeral test pod in `arc-runners`:
   - Public HTTPS (`https://api.github.com`) succeeds.
   - Plain HTTP (`http://example.com`) is blocked (HTTPS-only egress by default).
   - Cloud metadata (`169.254.169.254`), RFC1918 internal services not in the allowlist, and other cluster namespaces fail immediately.
2. Confirm `allow_fork_prs = false` in `.agentic-ci.toml` **and** that untrusted fork PRs are disabled in repository Actions settings. There is no "require maintainer approval" alternative that makes fork PRs safe on shared-kernel `runc` runners — a maintainer-approved fork PR still executes untrusted code on the same kernel as your secrets. Fork PRs must run on GitHub-hosted runners only.
3. Run a smoke workflow targeting `runs-on: ci-agents` and verify both clean job execution and pod termination (`kubectl get pods -n arc-runners`).
