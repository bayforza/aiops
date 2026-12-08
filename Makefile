SHELL := /bin/bash
PY ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)
# Which environment: environments/$(ENV).yaml (docs/environments.md). The live cluster runs from Windows
# with scripts/ops/ops.ps1, not from here. CONFIG=config.yaml still works for a single-file setup.
ENV ?= mac
CONFIG ?= environments/$(ENV).yaml

.PHONY: setup cluster monitoring up run doctor eval eval-rules demo-ui test lint down scenario-% image lab-install lab-ui lab-uninstall lab-argocd helm-lint

setup:            ## install tools, pull the model, create venv (macOS)
	./scripts/setup-mac.sh

cluster:          ## create the kind cluster
	kind create cluster --config deploy/kind/kind-config.yaml

monitoring:       ## Prometheus + Alertmanager + Grafana + Loki + Alloy
	helm repo add prometheus-community https://prometheus-community.github.io/helm-charts >/dev/null
	helm repo add grafana https://grafana.github.io/helm-charts >/dev/null
	helm repo update >/dev/null
	helm upgrade --install kps prometheus-community/kube-prometheus-stack -n monitoring --create-namespace \
	  -f deploy/monitoring/kube-prometheus-values.yaml --wait --timeout 10m
	helm upgrade --install loki grafana/loki -n monitoring -f deploy/monitoring/loki-values.yaml --wait --timeout 10m
	helm upgrade --install alloy grafana/alloy -n monitoring -f deploy/monitoring/alloy-values.yaml --wait
	kubectl apply -f deploy/monitoring/extras.yaml

up: cluster monitoring lab-install  ## kind + monitoring + the copilot, all in the cluster

# The copilot, Ollama and (optionally) pgvector run inside the kind cluster, like on any other cluster.
IMAGE ?= aiops-copilot:dev
LAB_ADMIN_PASSWORD ?= change-me-lab-admin
image:            ## build the container image
	docker build -t $(IMAGE) .

lab-install: image  ## install the chart into kind (namespace aiops); UI login: admin / LAB_ADMIN_PASSWORD
	kind load docker-image $(IMAGE) --name aiops
	IMAGE=$(IMAGE) ./scripts/lab-install.sh '$(LAB_ADMIN_PASSWORD)'

lab-ui:           ## open the in-cluster UI on http://localhost:8080/ui/
	kubectl -n aiops port-forward svc/aiops-copilot 8080:8080

lab-argocd:       ## Argo CD in kind + the payment-gateway Application, for the argocd_sync action (docs/actions.md)
	helm repo add argo https://argoproj.github.io/argo-helm >/dev/null 2>&1 || true
	helm upgrade --install argocd argo/argo-cd -n argocd --create-namespace -f deploy/argocd/values.yaml --wait
	kubectl apply -f deploy/argocd/payment-gateway.yaml
	@echo "next: charts/aiops-copilot/examples/lab-actions-values.yaml (token command at the top)"

lab-uninstall:
	helm uninstall aiops-copilot -n aiops

helm-lint:
	helm lint charts/aiops-copilot -f charts/aiops-copilot/examples/lab-values.yaml

run:              ## development only: run the copilot from the source tree on :8080
	$(PY) -m aiops_copilot.cli -c $(CONFIG) serve --port 8080

doctor:           ## check the environment: sources reachable, cluster access read-only
	$(PY) -m aiops_copilot.cli -c $(CONFIG) doctor

scenario-%:       ## make scenario-oom | scenario-bad-deploy | scenario-image-pull | scenario-config-error | scenario-reset
	./scripts/scenario.sh $*

eval:             ## RCA accuracy + latency of the local model on recorded incidents
	$(PY) -m eval.run_eval -c $(CONFIG)

eval-rules:       ## same, rules only (no LLM): the baseline the model must beat
	$(PY) -m eval.run_eval -c $(CONFIG) --no-llm

demo-ui:          ## fill the UI database with the recorded incidents (then: make run, open :8080/ui/)
	$(PY) -m eval.run_eval -c $(CONFIG) --store out/mac/aiops.db

train-data:       ## operator-confirmed incidents -> out/.../training/train.jsonl for LoRA (docs/local-first.md)
	$(PY) -m aiops_copilot.cli -c $(CONFIG) export-training-data

test:
	$(PY) -m pytest -q

lint:
	$(PY) -m ruff check src tests eval

down:
	kind delete cluster --name aiops
