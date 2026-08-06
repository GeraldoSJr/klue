# Cluster Autoscaler emulation mode — design

Date: 2026-07-29

## Goal

Run a KLUE emulation driven by the Kubernetes **Cluster Autoscaler** (CA) instead of Karpenter,
with the same command shape and the same guarantees the Karpenter mode already offers. CA must
provision KWOK nodes whose configuration comes from the trace's `instance_types.json`.

Target command:

```bash
./execute-emulation.sh --sim --use-cluster my-cluster --data-path ~/emulation-data/data-1hour \
  --use-cluster-autoscaler --skip-infra --skip-setup
```

## Background

CA ships a `kwok` cloud provider (`cluster-autoscaler/cloudprovider/kwok`). It reads:

- `kwok-provider-config` ConfigMap — `readNodesFrom`, node group grouping key, taint behaviour;
- `kwok-provider-templates` ConfigMap (key `templates`) — a `v1/List` of template `Node` objects.

Template nodes are grouped into node groups by a label or annotation key; `min-count`,
`max-count` and `desired-count` annotations set the group bounds. On scale-up CA creates nodes
named `<nodegroup>-<rand5>` carrying `kwok.x-k8s.io/node: fake` (so the KWOK controller drives
them) and `cluster-autoscaler.kwok.nodegroup/name: <group>`, with `providerID: kwok:<name>`.
Templates are read **once at provider start-up**.

No CA source change is needed, which is the main structural difference from the Karpenter mode
(a fork whose `instance_types.json` is `go:embed`-ed and therefore rebuilt with `ko`).

## Decisions

| Area | Decision |
| --- | --- |
| Install | Helm chart from `https://kubernetes.github.io/autoscaler`, submodule pinned for source/version reference |
| Expander | `random` (CA default) |
| Scale-down | CA defaults (10m unneeded time, 10s scan interval) |
| Setup phase | Full parity — CA mode supports the non-`--skip-setup` path |
| Node groups | One per instance type, `fromNodeLabelKey: node.kubernetes.io/instance-type` |
| Group bounds | `min-count: 0`, `max-count: 100000`, `desired-count` = setup nodes of that type |
| Taints | Single `kwok.x-k8s.io/node=fake:NoSchedule` taint on templates, `nodes.skipTaint: true` |
| Templates | Generated from `<data-path>/instance_types.json`, overridable with `--templates-path` |
| Metrics | ServiceMonitor + `cluster_autoscaler_*` metrics in `src/metrics.txt` |

## Components

### CLI (`execute-emulation.sh`)

- `--use-cluster-autoscaler`, mutually exclusive with `--use-karpenter`.
- `--templates-path PATH` (CA only) — applied verbatim instead of generating templates.
- `--nodepool-path` remains required for Karpenter only.
- The `KARPENTER` variable becomes `PROVISIONER` ∈ `karpenter | cluster-autoscaler | none`, passed
  to `setup.sh` and `main.py`.

### Install (`kwok-karpenter-install/setup.sh`)

- Submodule `kwok-karpenter-install/cluster-autoscaler-code` → `kubernetes/autoscaler`, shallow,
  pinned to `cluster-autoscaler-release-1.35`.
- `helm upgrade --install cluster-autoscaler` into `kube-system` with `cloudProvider=kwok`,
  `maxNodesTotal=100000`, stock expander and scale-down settings.
- Applies `configuration-files/cluster-autoscaler/kwok-provider-config.yaml` and
  `configuration-files/cluster-autoscaler/cluster-autoscaler-servicemonitor.yml`.
- KWOK and kube-prometheus installation is unchanged; `setup.sh karpenter-on|karpenter-off`
  keeps working.

### Templates generator (`src/util/k8s_objects/kwok_provider_templates_generator.py`)

One template `Node` per `instance_types.json` entry:

- `status.capacity`/`status.allocatable` from `resources` (cpu, memory, pods, ephemeral-storage);
- labels: arch/os (+ `beta.kubernetes.io/*`), `node.kubernetes.io/instance-type`,
  `eks-node-viewer/instance-price` from the first available offering, zone from its requirements;
- `kubernetes.io/hostname` is deliberately **omitted** — CA copies template labels verbatim onto
  every replica, so a hostname label would be duplicated across nodes of a group;
- annotations: `kwok.x-k8s.io/node: fake`, `cluster-autoscaler.kwok.nodegroup/{min,max,desired}-count`;
- `spec.taints`: `kwok.x-k8s.io/node=fake:NoSchedule` — the same taint the KWOK-only path uses, which
  the generated workload already tolerates, paired with `nodes.skipTaint: true` so CA does not add a
  second `kwok-provider` taint.

### Orchestration (`src/main.py`)

`apply_nodepool()` becomes a provisioner dispatch:

- Karpenter — `kubectl apply -f <nodepool>` before the tracer (its NodeClaim generator reads the
  NodePool from the cluster);
- Cluster Autoscaler — **after** the tracer, so `desired-count` can reflect the trace's initial
  nodes: apply both ConfigMaps, then `kubectl rollout restart` CA and wait, since CA reads the
  templates only at start-up;
- none — nothing.

### Tracer (`src/tracer/tracer_cluster_autoscaler.py`)

`TracerClusterAutoscaler(TracerKarpenter)` reuses the whole pipeline (it already tolerates a
missing `karpenter_pods_state.csv`), pins the `nodepool` column to `none`, and overrides
`generate_infrastructure_objects()` to emit KWOK `Node` objects instead of NodeClaims, adding
`spec.providerID: kwok:<name>` and `cluster-autoscaler.kwok.nodegroup/name: <instance-type>` so CA
counts them in the right group. The infrastructure `emulation` list stays empty: CA owns node churn,
exactly as Karpenter does. `NodeGenerator` gains an optional `nodegroup` argument for this.

### Setup freeze (`src/infrastructure/manager.py`)

- Karpenter — expand/restore `consolidateAfter` (unchanged).
- Cluster Autoscaler — `before_setup` scales the CA deployment to 0 replicas so it does not react
  while KLUE creates the trace's initial nodes and pins the setup pods; `before_emulation` scales it
  back to 1 and waits for readiness, at which point CA re-reads templates whose `desired-count`
  matches the nodes that exist.

### Unchanged by design

`PodsMapping` detects fake nodes through the `kwok.x-k8s.io/node: fake` annotation, which CA-created
nodes carry. `DeploymentsGenerator` in CA mode produces the same pods as the KWOK-only path
(toleration on `kwok.x-k8s.io/node`, no nodepool affinity).

### Parameter refactor

`karpenter: bool` becomes `provisioner: str` across `Main`, `Manager`, `InfrastructureManager`,
`PodsMapping`, `K8SObjectGenerator`, `DeploymentsGenerator` and the tracers, with constants in
`src/util/provisioners.py`. `tests/test_klue_workflow.py` is updated accordingly.

### Metrics

`src/metrics.txt` gains `cluster_autoscaler_nodes_count`,
`cluster_autoscaler_unschedulable_pods_count`, `cluster_autoscaler_scaled_up_nodes_total`,
`cluster_autoscaler_scaled_down_nodes_total`, `cluster_autoscaler_function_duration_seconds` and
`cluster_autoscaler_errors_total`. Metrics absent from a given run produce empty CSVs, as Karpenter
metrics already do in KWOK-only runs.

## Verification

1. Generated templates parse as a `v1/List` of Nodes and satisfy the provider's expectations
   (grouping label present, annotations integer-valued, capacity quantities well formed).
2. `kubectl apply --dry-run=client` on the rendered ConfigMaps and static manifests.
3. Existing KWOK-only and Karpenter code paths keep producing byte-identical trace output.
4. A real run of the target command against the emulation cluster.
