# ADR 0006: One Helm chart, login with LDAP / Active Directory, light collectors for every layer

- **Status:** Accepted, 2026-12-06
- **Decider:** Bayram Karagöz

## Context

The copilot ran as a Python process on a Mac or a Windows workstation, plus plain manifests for one live cluster
(ADR 0004). Customers expect one `helm install` into any Kubernetes cluster, a login backed by their directory,
and analysis beyond pods: hypervisors (VMware, Nutanix), databases, the network, Elasticsearch / OpenSearch /
Graylog logs, Tempo / Jaeger traces and application repositories.

ADR 0001 said we should not write collectors that HolmesGPT already has. That holds for deep, open-ended
investigation. But the first pass must work without an agent loop: on CPU, air-gapped, in seconds, and its
facts must be stable enough to build memory signatures from.

## Decision

1. **Helm chart** `charts/aiops-copilot`: the copilot (read-only ClusterRole, non-root, read-only root
   filesystem, NetworkPolicy), optional Ollama with a model pull Job and GPU support, optional PostgreSQL with
   pgvector, optional clone of the GitOps repository. The lab (kind on the Mac) uses the same chart
   (`make lab-install`); no copilot or model process runs on the Mac itself. HolmesGPT is installed from its
   own chart with `examples/holmes-values.yaml`.
2. **Login**: local users with scrypt hashes and LDAP / Active Directory (service bind, user search, user bind,
   `memberOf` to roles viewer / operator / admin). Sessions are HMAC-signed cookies, so no session store.
   The Alertmanager webhook takes a bearer token. The chart refuses an Ingress without login.
3. **Light collectors** (one or two read-only API calls each) turn other layers into `Finding`s and
   `TraceSummary`s, which become signals: vCenter REST, Prism Central v3, PostgreSQL/MySQL statistics views
   with read-only sessions, network metrics from Prometheus, Elasticsearch/OpenSearch/Graylog search, Tempo
   TraceQL and Jaeger query, GitHub/GitLab commits. New categories: infrastructure, database, network.
   Open-ended investigation stays with HolmesGPT behind the `Investigator` interface.

## Consequences

- (+) Same install everywhere; the Mac lab tests the real deployment.
- (+) Directory groups decide who can rate, resolve and mark fixes applied.
- (+) Infrastructure problems get the same rules → memory → model path as pod problems.
- (-) Ollama on CPU inside kind is slower than Ollama with Metal on the Mac host; a 3B model is the lab default.
- (-) More collectors to maintain; each is optional, off by default and tested against recorded API answers.
