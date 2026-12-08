# k8sgpt as a signal provider

[k8sgpt](https://github.com/k8sgpt-ai/k8sgpt) has analyzers for many Kubernetes objects. The copilot can run
them next to its own rules (ROADMAP E2, [ADR 0001](adr/0001-hybrid-engines.md)). k8sgpt adds facts; the rules,
the evidence score and the policy gate still decide.

## What it does

For each incident with a namespace, the copilot runs

```bash
k8sgpt analyze --output json --filter Pod,Deployment,ReplicaSet,Service,PersistentVolumeClaim,Node,Ingress \
  --namespace <alert namespace>
```

- **Never with `--explain`.** k8sgpt calls no model, and nothing leaves the cluster.
- Only results about the alert's workload, pod or service are used (and a Node result only when the alert
  names that node). k8sgpt analyses the whole namespace, so the rest is ignored.
- Known texts become the signal kinds the rules already use: `oom_killed`, `image_pull`, `config_error`,
  `probe_failure`, `disk_full`, `node_not_ready`, `crash_loop`. Their weights are at or below the rules' own
  weights, so k8sgpt confirms a rule and does not outvote it.
- Other texts (for example "Service has not ready endpoints") go to the model as one `k8sgpt_finding` signal.
- If k8sgpt is missing, fails or takes longer than `timeout_s`, the incident shows `signals/k8sgpt: ...` among
  the collector errors and the analysis goes on with the rules.

Signals from k8sgpt show `k8sgpt` as their source in the incident detail.

## Turn it on

```yaml
config:
  signals:
    providers: [rules, k8sgpt]
    k8sgpt:
      filters: [Pod, Deployment, ReplicaSet, Service, PersistentVolumeClaim, Node, Ingress]
      timeout_s: 25
      max_unmapped: 5
```

The image needs the k8sgpt binary. Build it in, checked against the release's `checksums.txt`:

```bash
docker build --build-arg K8SGPT_VERSION=v0.4.41 -t <registry>/aiops-copilot:<version> .
```

For `make run` on the Mac, install k8sgpt (`brew install k8sgpt`); it uses `kubernetes.kubeconfig` and
`kubernetes.context` from the config.

## Access

k8sgpt runs with the copilot's own credentials: in the cluster the chart's read-only ClusterRole (`get`, `list`,
`watch`, including `networking.k8s.io/ingresses` for the Ingress analyzer), on a workstation the read-only
kubeconfig. It needs no write access and no model key. Its config file goes to `$HOME/.config/k8sgpt`, which the
chart points at the pod's `/tmp` volume.

## Eval

The provider must show a gain before it is turned on by default. Recorded k8sgpt output for the demo
applications is in `tests/fixtures/k8sgpt-demo.json`; compare `providers: [rules]` with `[rules, k8sgpt]` on
the lab scenarios before enabling it on a live cluster.
