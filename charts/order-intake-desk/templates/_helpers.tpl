{{/* Release-derived names and release-scoped selectors (RC1-858): two named installations never collide. */}}

{{- define "order-intake-desk.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "order-intake-desk.labels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{- define "order-intake-desk.selector" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "order-intake-desk.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "order-intake-desk.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{/* Exactly one of image.digest / image.tag, digest preferred (ADR 0049: immutable deployed references). */}}
{{- define "order-intake-desk.image" -}}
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

{{/* One secret env var: name, secret, key. */}}
{{- define "order-intake-desk.secretEnv" -}}
- name: {{ .name }}
  valueFrom:
    secretKeyRef:
      name: {{ .secret | quote }}
      key: {{ .key | quote }}
{{- end -}}
