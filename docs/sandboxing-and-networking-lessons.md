# Sandboxing & Networking Lessons from Production

Running autonomous AI coding agents on self-hosted Kubernetes ARC runners exposes failure modes that rarely surface in toy demos or single-run smoke tests. This document shares two concrete production incidents we hit — one in **micro-VM container sandboxing** and one in **Kubernetes NetworkPolicy dataplane behavior** — along with the exact root causes, compensating controls, and verification patterns baked into `deploy/arc/`.

---

## Lesson 1: Kata Containers (`kata-qemu-runtime-rs`) + Privileged DinD Sidecars

### Why We Deployed Kata

Our self-hosted ARC runner scale set runs an ephemeral `runner` container paired with a Kubernetes native sidecar (`initContainers` with `restartPolicy: Always`) running `dockerd` (`privileged: true`) so integration tests can spin up databases and service containers.

Under standard `runc`, a privileged `dind` sidecar shares the host Linux kernel and removes meaningful container isolation. To narrow the kernel-escape blast radius — and as a prerequisite before ever considering third-party or fork PRs — we deployed [Kata Containers](https://katacontainers.io/) via the `kata-deploy` Helm chart (`deploymentMode: job`), registering the **`kata-qemu-runtime-rs`** `RuntimeClass` on the node while keeping the node default runtime as `runc` (GPU workloads cannot combine with Kata and remain on `runc` / `nvidia`).

### What Failed in Production

A minimal synthetic canary (testing network egress and basic pod startup inside the micro-VM) and an initial single `runner-smoke` workflow **both passed** under `kata-qemu-runtime-rs`.

However, once real Docker-dependent CI and agent jobs ran on the scale set, jobs began failing mid-execution:

- **Symptom:** Docker-dependent steps (`docker login`, starting Postgres/Redis service containers) abruptly died with `Cannot connect to the Docker daemon at unix:///var/run/docker.sock`.
- **Mechanism:** Our `dind` sidecar used an `exec` `startupProbe` that gated runner startup on both `docker info` and inspecting preloaded base images (`postgres`, `redis`) so the main runner container would not race ahead of image preload. Under `kata-qemu-runtime-rs`, the preload/probe sequence intermittently missed its threshold (`postgres` present, `redis` still loading or stalled when `failureThreshold` expired). Kubelet restarted the `dind` sidecar, tearing down the shared `/var/run/docker.sock` mid-job.
- **Why the canary missed it:** The failure was **intermittent and timing-sensitive**, not deterministic. A single green smoke test only exercised the happy path; it did not stress repeated daemon startup + image preload + concurrent guest I/O across virtiofs.

### Secondary Operational Discovery: Memory Overcommit Math

Moving from `runc` to Kata changes host memory economics immediately:
- Under `runc`, Linux overcommits idle container memory limits cleanly — 8 runner pods with 10–12 GiB limits can share a single host if only 2–3 are actively compiling at once.
- Under Kata, each micro-VM reserves/locks guest RAM up front (plus `RuntimeClass` overhead). Running the same `maxRunners` ceiling under Kata rapidly pushes the host into swap pressure or OOM kills. Any Kata adoption MUST lower `maxRunners` proportionally to physical free RAM.

### Rollback & Compensating Controls

We rolled runner pods back to **`runc`** (a zero-downtime Helm values change removing `runtimeClassName`, taking effect on the next ephemeral scale-up) while keeping Kata installed on the node for controlled repro testing.

Because `runc` + privileged `dind` does **not** provide hardware isolation against malicious code, we enforce strict compensating controls:
1. **Strict fork-PR ban:** `[repo].allow_fork_prs = false` in `.agentic-ci.toml` plus repository-level Actions settings blocking untrusted fork PRs.
2. **Default-deny egress NetworkPolicy:** Runner pods can reach only DNS, explicit internal services (LLM gateway / tracing / registry), and public internet minus RFC1918 + `169.254.0.0/16` (`deploy/arc/networkpolicy-runners.yaml`).
3. **Ephemeral pods & storage:** Every job gets a fresh pod with `emptyDir` volumes and `automountServiceAccountToken: false`.

### Concrete Re-Adoption Gates

Before re-enabling Kata (or any micro-VM `RuntimeClass`) on DinD runners — or before ever permitting untrusted fork PRs — require all of the following gates:

1. **Decouple DinD where possible (preferred):** Migrate image-build jobs to **rootless BuildKit / Kaniko** and run No-DinD runners for pure unit/lint/agent jobs. Eliminating `privileged: true` removes the hardest Kata interaction entirely and allows PSA `enforce=baseline` on the runner namespace.
2. **Twin-pod controlled repro:** If DinD inside a micro-VM is unavoidable, run side-by-side `kata-qemu-runtime-rs`, legacy Go shim (`kata-qemu`), and `runc` control pods to isolate whether stalls originate in `runtime-rs`, virtiofs socket/overlayfs I/O, or probe timeout budgets.
3. **Repeated multi-run soak test:** Extend the smoke workflow to assert both `docker info` connectivity from the `runner` container **and** full service-container lifecycle (pull/preload, start, TCP query, teardown), and require **N consecutive green runs** (e.g., 10/10 under concurrency) rather than a single green canary.
4. **Right-sized concurrency & probe budgets:** Explicitly lower `maxRunners` to fit physical RAM without swap, and tune `startupProbe` `failureThreshold` / `periodSeconds` against P99 micro-VM boot + preload latency.

---

## Lesson 2: `kube-router` Post-DNAT Egress `ECONNREFUSED` on Service ClusterIPs

### The Bug

When locking down a Kubernetes namespace with a `default-deny-all` Ingress/Egress `NetworkPolicy` on **k3s** (which uses **`kube-router`** as its embedded NetworkPolicy controller), we added what looked like a textbook egress allowlist rule for the Kubernetes API server:

```yaml
# INCOMPLETE on kube-router (fails after DNAT!)
egress:
  - to:
      - ipBlock:
          cidr: 10.43.0.1/32   # kubernetes.default Service ClusterIP
    ports:
      - protocol: TCP
        port: 443
```

Almost immediately after deploying default-deny egress, pods began failing API calls — not with a timeout, but with **`ECONNREFUSED`** — while *other* pods in the same namespace appeared to keep working.

### Root Cause: Post-DNAT Evaluation + Active `REJECT` + Startup Race

Three subtle `kube-router` behaviors combined to make this maddeningly easy to misdiagnose:

1. **Post-DNAT egress matching:**
   In Linux netfilter with kube-proxy + `kube-router`, `kube-proxy` performs **DNAT in `PREROUTING`** before the `FORWARD` chain evaluates `kube-router`'s pod egress policy chains.
   - Pod sends SYN to `10.43.0.1:443` (ClusterIP).
   - `kube-proxy` rewrites the destination to `<node-ip>:6443` (e.g., `198.51.100.10:6443`).
   - `kube-router` checks the packet's **post-DNAT** destination (`198.51.100.10:6443`) against the pod's egress ipset (`10.43.0.1:443`).
   - **No match.** The packet hits the default-deny rule.
   *(The exact same post-DNAT behavior affects host-bound NodePort services and host-container reverse proxies where DNAT rewrites the destination to a backend pod IP or Docker bridge IP.)*

2. **Active `REJECT` instead of silent `DROP`:**
   Unlike several other CNIs that silently `DROP` denied traffic (producing timeouts), `kube-router` defaults to **`REJECT`**, returning TCP RST / ICMP unreachable. Application logs report `connection refused` (`ECONNREFUSED`), which strongly misleads engineers into suspecting a crashed service or wrong port rather than a NetworkPolicy block.

3. **First-connection race masks the bug for long-lived watches:**
   When a pod starts, there is a brief window before `kube-router` finishes programming that pod's iptables chains. Controllers and agents that open a single long-lived HTTP/2 watch connection to the API server during startup can **win the race** and stay healthy indefinitely via `ESTABLISHED,RELATED` conntrack state — while sidecars or subsequent short-lived connections (or any reconnect after a watch reset) immediately crashloop with `ECONNREFUSED`.

### The Fix Pattern

1. **For pod-backed in-cluster Services (e.g., LLM gateway, tracing collector, internal registry):**
   Never write `ipBlock` rules for a ClusterIP. Always use **`namespaceSelector` + `podSelector`** matching the backend pods and **backend container port** (for example, `port: 4000` on the gateway pods, or `port: 5000` on the registry pods). `kube-router` populates ipsets with the real backend pod IPs, which match post-DNAT packets cleanly.
2. **For host-bound endpoints (Kubernetes API server, NodePort services):**
   Allow **both** the pre-DNAT target and the post-DNAT endpoint IP:port so the policy works across both pre-DNAT and post-DNAT CNI implementations:

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: allow-kubernetes-api-egress
  namespace: example-workload
spec:
  podSelector: {}
  policyTypes:
    - Egress
  egress:
    - to:
        # Pre-DNAT ClusterIP (portable across pre-DNAT CNIs)
        - ipBlock:
            cidr: 10.43.0.1/32
        # Post-DNAT node endpoint (required for kube-router)
        - ipBlock:
            cidr: 198.51.100.10/32
      ports:
        - protocol: TCP
          port: 443
        - protocol: TCP
          port: 6443
```

*(Note: ARC runner pods themselves have `automountServiceAccountToken: false` and do **not** need Kubernetes API access — only controller/monitoring pods need this rule. For runner pods pulling from an internal registry via NodePort, `deploy/arc/networkpolicy-runners.yaml` applies this exact dual pattern: node IP `:30050` + registry pods `:5000`.)*

### Fast Debugging Pattern (`NFLOG` + `tcpdump`)

When a pod sees mysterious `ECONNREFUSED` under `kube-router` NetworkPolicies, do not guess — inspect the exact post-DNAT packets hitting the reject chain via `kube-router`'s built-in `NFLOG` target (group `100` by default):

```bash
# On the Kubernetes node: capture packets rejected by kube-router NetworkPolicies
sudo tcpdump -ni nflog:100 -nn
```

You will immediately see the **post-DNAT** destination IP and port (e.g., `10.42.0.25.51422 > 198.51.100.10.6443: Flags [S]`), confirming in seconds whether a ClusterIP/NodePort rule missed because of DNAT.

> **Operational caution:** Never blindly flush `iptables` on a Kubernetes host to debug connectivity — doing so destroys `kube-proxy`, `kube-router`, and container runtime NAT chains simultaneously. Always triage via `nflog:100` or targeted chain counter diffs (`iptables -nvL`).
