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

{{- define "aiops.postgresSecret" -}}
{{- if .Values.postgres.existingSecret -}}{{ .Values.postgres.existingSecret }}{{- else -}}{{ include "aiops.fullname" . }}-postgres{{- end -}}
{{- end -}}

{{/* The copilot's config.yaml: values.config plus what follows from the bundled services. */}}
{{- define "aiops.config" -}}
{{- $cfg := deepCopy .Values.config -}}
{{- $llm := default dict $cfg.llm -}}
{{- if and .Values.ollama.enabled (not $llm.base_url) -}}
{{- $_ := set $llm "base_url" (printf "%s/v1" (include "aiops.ollamaUrl" .)) -}}
{{- end -}}
{{- $_ := set $cfg "llm" $llm -}}
{{- $kn := default dict $cfg.knowledge -}}
{{- if .Values.postgres.enabled -}}
{{- $_ := set $kn "backend" "pgvector" -}}
{{- end -}}
{{- if and .Values.ollama.enabled .Values.ollama.embeddingModel -}}
{{- $emb := default dict $kn.embedding -}}
{{- $_ := set $emb "provider" "openai" -}}
{{- $_ := set $emb "model" .Values.ollama.embeddingModel -}}
{{- $_ := set $emb "base_url" (printf "%s/v1" (include "aiops.ollamaUrl" .)) -}}
{{- $_ := set $kn "embedding" $emb -}}
{{- end -}}
{{- $_ := set $cfg "knowledge" $kn -}}
{{- if .Values.extraRunbooks -}}
{{- $_ := set $cfg "extra_runbooks_dirs" (append (default list $cfg.extra_runbooks_dirs) "/etc/aiops-runbooks") -}}
{{- end -}}
{{- toYaml $cfg -}}
{{- end -}}
