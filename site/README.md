# AIOps Copilot Academy

An animated, step-by-step walkthrough of how an alert becomes a verified fix: grouping, evidence
collection, memory, local LLM, HolmesGPT, optional anonymised cloud, GitOps proposals and the 24-hour
verification loop, the inputs, collectors, approved actions and notifications.

The map has five groups: inputs (left), collectors (top), the six analysis steps inside the cluster
(centre, numbered 1-6), actions and notifications (right). Older lesson node ids that were merged into
one box are mapped in `ALIAS` in `lessons.js`. The lessons explain the concepts and how to connect your
tools; to run the failure scenarios, use the kind lab (`make scenario-*`, see the main README).

Static files only (no build, no external requests). Preview locally:

```bash
python3 -m http.server -d site 8000   # http://localhost:8000
```

Published by `.github/workflows/pages.yml` to https://bayforza.github.io/aiops/.
Lesson content lives in `lessons.js`; node ids, thresholds and audit event names follow the code defaults.
