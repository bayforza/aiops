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

`eval/lab/` has 11 faults for the kind lab: each incident is collected once and analysed with both settings.

```bash
kubectl --context kind-aiops apply -f eval/lab/manifests.yaml   # then wait about two minutes
python -m eval.lab.run -c environments/mac.yaml                 # --no-llm for the rules alone
kubectl --context kind-aiops delete namespace aiops-eval
```

One run on 2026-12-10, k8sgpt v0.4.41 in a container, Ollama on an M1 Pro. Right category, of 11:

| Model | `[rules]` | `[rules, k8sgpt]` |
|---|---|---|
| none | 7 | 8 |
| qwen2.5:3b-instruct | 7 | 8 |
| qwen2.5:7b-instruct | 6 | 9 |

k8sgpt adds what our rules do not look at: a missing Secret mount (with every model), and with the 7b model a
Service whose selector matches nothing and a PVC with an unknown StorageClass. No case got worse. It adds about
2 to 3 seconds per incident here. Several of the faults were picked because k8sgpt has an analyzer for them, so the
gain on ordinary incidents is smaller.

The default stays `[rules]` because the standard image has no k8sgpt binary. Where you build it in,
turn it on.
