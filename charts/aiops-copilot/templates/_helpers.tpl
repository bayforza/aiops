{{- define "aiops.name" -}}aiops-copilot{{- end -}}

{{- define "aiops.fullname" -}}
{{- if contains "aiops-copilot" .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-aiops-copilot" .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "aiops.labels" -}}
app.kubernetes.io/name: {{ include "aiops.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{- define "aiops.selector" -}}
app.kubernetes.io/name: {{ include "aiops.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: copilot
{{- end -}}

{{- define "aiops.serviceAccount" -}}
{{- if .Values.serviceAccount.create -}}{{ default (include "aiops.fullname" .) .Values.serviceAccount.name }}{{- else -}}{{ default "default" .Values.serviceAccount.name }}{{- end -}}
{{- end -}}

{{- define "aiops.secretName" -}}
{{- if .Values.secrets.existingSecret -}}{{ .Values.secrets.existingSecret }}{{- else -}}{{ include "aiops.fullname" . }}-env{{- end -}}
{{- end -}}

{{- define "aiops.ollamaUrl" -}}
http://{{ include "aiops.fullname" . }}-ollama.{{ .Release.Namespace }}.svc:11434
{{- end -}}

{{- define "aiops.gatewayUrl" -}}
http://{{ include "aiops.fullname" . }}-gateway.{{ .Release.Namespace }}.svc:{{ .Values.gateway.port }}
{{- end -}}

{{/* Agentgateway's config.yaml (llm mode): the bundled Ollama models, gateway.models and the optional cloud. */}}
{{- define "aiops.gatewayConfig" -}}
{{- $models := list -}}
{{- if .Values.ollama.enabled -}}
{{- $ollama := printf "%s/v1" (include "aiops.ollamaUrl" .) -}}
{{- $names := .Values.ollama.models -}}
{{- if .Values.ollama.embeddingModel -}}{{- $names = append $names .Values.ollama.embeddingModel -}}{{- end -}}
{{- range $names | uniq -}}
{{- $models = append $models (dict "name" . "provider" "openAI" "params" (dict "model" . "baseUrl" $ollama "apiKey" "local")) -}}
{{- end -}}
{{- end -}}
{{- range .Values.gateway.models -}}
{{- $params := dict -}}
{{- with .model -}}{{- $_ := set $params "model" . -}}{{- end -}}
{{- with .baseUrl -}}{{- $_ := set $params "baseUrl" . -}}{{- end -}}
{{- if .apiKeyEnv -}}{{- $_ := set $params "apiKey" (printf "$%s" .apiKeyEnv) -}}{{- else if .baseUrl -}}{{- $_ := set $params "apiKey" "local" -}}{{- end -}}
{{- $models = append $models (dict "name" .name "provider" (default "openAI" .provider) "params" $params) -}}
{{- end -}}
{{- with .Values.gateway.cloud -}}
{{- if .enabled -}}
{{- $params := dict "model" .model "apiKey" (printf "$%s" .apiKeyEnv) -}}
{{- with .baseUrl -}}{{- $_ := set $params "baseUrl" . -}}{{- end -}}
{{- $models = append $models (dict "name" .name "provider" (default "openAI" .provider) "params" $params) -}}
{{- end -}}
{{- end -}}
{{- $cfg := dict
  "config" (dict "adminAddr" "127.0.0.1:15000" "statsAddr" (printf "0.0.0.0:%v" .Values.gateway.metrics.port) "readinessAddr" "0.0.0.0:15021")
  "gateways" (dict "default" (dict "port" .Values.gateway.port))
  "llm" (dict "gateways" (list "default") "models" $models) -}}
{{- toYaml (mergeOverwrite $cfg (deepCopy .Values.gateway.extraConfig)) -}}
{{- end -}}

{{- define "aiops.postgresSecret" -}}
{{- if .Values.postgres.existingSecret -}}{{ .Values.postgres.existingSecret }}{{- else -}}{{ include "aiops.fullname" . }}-postgres{{- end -}}
{{- end -}}

{{/* The copilot's config.yaml: values.config plus what follows from the bundled services. */}}
{{- define "aiops.config" -}}
{{- $cfg := deepCopy .Values.config -}}
{{- $gw := printf "%s/v1" (include "aiops.gatewayUrl" .) -}}
{{- $llmDefault := "" -}}
{{- if .Values.gateway.enabled -}}{{- $llmDefault = $gw -}}{{- else if .Values.ollama.enabled -}}{{- $llmDefault = printf "%s/v1" (include "aiops.ollamaUrl" .) -}}{{- end -}}
{{- $llm := default dict $cfg.llm -}}
{{- if and $llmDefault (not $llm.base_url) -}}
{{- $_ := set $llm "base_url" $llmDefault -}}
{{- end -}}
{{- $_ := set $cfg "llm" $llm -}}
{{- if .Values.gateway.enabled -}}
{{- $locals := list -}}
{{- range (default list $cfg.local_llms) -}}
{{- $l := deepCopy . -}}
{{- if not $l.base_url -}}{{- $_ := set $l "base_url" $gw -}}{{- end -}}
{{- $locals = append $locals $l -}}
{{- end -}}
{{- if $cfg.local_llms -}}{{- $_ := set $cfg "local_llms" $locals -}}{{- end -}}
{{- if .Values.gateway.cloud.enabled -}}
{{- $cloud := default dict $cfg.cloud -}}
{{- $_ := set $cloud "provider" "openai" -}}
{{- $_ := set $cloud "base_url" $gw -}}
{{- $_ := set $cloud "model" .Values.gateway.cloud.name -}}
{{- $_ := set $cloud "api_key_env" nil -}}
{{- $_ := set $cfg "cloud" $cloud -}}
{{- end -}}
{{- $g := default dict $cfg.gateway -}}
{{- $_ := set $g "enabled" true -}}
{{- $_ := set $g "url" (include "aiops.gatewayUrl" .) -}}
{{- $_ := set $g "metrics_url" (printf "http://%s-gateway.%s.svc:%v/metrics" (include "aiops.fullname" .) .Release.Namespace .Values.gateway.metrics.port) -}}
{{- $_ := set $cfg "gateway" $g -}}
{{- end -}}
{{- $kn := default dict $cfg.knowledge -}}
{{- if .Values.postgres.enabled -}}
{{- $_ := set $kn "backend" "pgvector" -}}
{{- end -}}
{{- if and .Values.ollama.enabled .Values.ollama.embeddingModel -}}
{{- $emb := default dict $kn.embedding -}}
{{- $_ := set $emb "provider" "openai" -}}
{{- $_ := set $emb "model" .Values.ollama.embeddingModel -}}
{{- $_ := set $emb "base_url" (ternary $gw (printf "%s/v1" (include "aiops.ollamaUrl" .)) .Values.gateway.enabled) -}}
{{- $_ := set $kn "embedding" $emb -}}
{{- end -}}
{{- $_ := set $cfg "knowledge" $kn -}}
{{- if .Values.extraRunbooks -}}
{{- $_ := set $cfg "extra_runbooks_dirs" (append (default list $cfg.extra_runbooks_dirs) "/etc/aiops-runbooks") -}}
{{- end -}}
{{- toYaml $cfg -}}
{{- end -}}
