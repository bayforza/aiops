SHELL := /bin/bash
PY ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)
# Which environment: environments/$(ENV).yaml (docs/environments.md). The live cluster runs from Windows
# with scripts/ops/ops.ps1, not from here. CONFIG=config.yaml still works for a single-file setup.
ENV ?= mac
CONFIG ?= environments/$(ENV).yaml

.PHONY: setup cluster monitoring up run doctor eval eval-rules demo-ui test lint down scenario-%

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

up: cluster monitoring

run:              ## start the copilot webhook receiver on :8080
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
