{{/* Release-derived names and release-scoped selectors (RC1-858). */}}

{{- define "sandbox-erp.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "sandbox-erp.labels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{- define "sandbox-erp.selector" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "sandbox-erp.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "sandbox-erp.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{- define "sandbox-erp.image" -}}
{{- if and .Values.image.digest .Values.image.tag -}}
{{- fail "set image.digest (deployed) or image.tag (local kind), not both" -}}
{{- else if .Values.image.digest -}}
{{- printf "%s@%s" .Values.image.repository .Values.image.digest -}}
{{- else if .Values.image.tag -}}
{{- printf "%s:%s" .Values.image.repository .Values.image.tag -}}
{{- else -}}
{{- fail "set image.digest (deployed) or image.tag (local kind)" -}}
{{- end -}}
{{- end -}}

{{/* The sandbox's environment: nonsecret settings inline, every token from the operator-owned Secret. */}}
{{- define "sandbox-erp.env" -}}
{{- $secret := required "existingSecret is required (an operator-owned Secret; the chart never creates one)" .Values.existingSecret -}}
- name: SANDBOX_FAULTS_ENABLED
  value: {{ .Values.config.faultsEnabled | ternary "1" "0" | quote }}
{{- with .Values.config.resetOwner }}
- name: SANDBOX_RESET_OWNER
  value: {{ . | quote }}
{{- end }}
{{- range $env, $key := dict "SANDBOX_DATABASE_URL" .Values.secretKeys.databaseUrl "SANDBOX_API_TOKEN" .Values.secretKeys.apiToken "SANDBOX_ADMIN_TOKEN" .Values.secretKeys.adminToken "SANDBOX_RESET_TOKEN" .Values.secretKeys.resetToken }}
- name: {{ $env }}
  valueFrom:
    secretKeyRef:
      name: {{ $secret | quote }}
      key: {{ $key | quote }}
{{- end }}
{{- end -}}
