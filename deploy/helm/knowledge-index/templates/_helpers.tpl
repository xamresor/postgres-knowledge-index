{{/* Names and labels. */}}
{{- define "ki.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "ki.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "ki.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
app.kubernetes.io/name: {{ include "ki.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "ki.selector" -}}
app.kubernetes.io/name: {{ include "ki.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "ki.image" -}}
{{- printf "%s:%s" .Values.image.repository (default .Chart.AppVersion .Values.image.tag) -}}
{{- end -}}

{{- define "ki.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "ki.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{/* The Secret with the server's env (the chart's own, or existingSecret). */}}
{{- define "ki.secretName" -}}
{{- default (printf "%s-server" (include "ki.fullname" .)) .Values.secrets.existingSecret -}}
{{- end -}}

{{/* Where KI_DATABASE_URL comes from: database.existingSecret (its key database.existingSecretKey), else the
server Secret (the chart's, or secrets.existingSecret), key KI_DATABASE_URL. */}}
{{- define "ki.dbSecretName" -}}
{{- if .Values.database.existingSecret -}}
{{- .Values.database.existingSecret -}}
{{- else -}}
{{- include "ki.secretName" . -}}
{{- end -}}
{{- end -}}

{{- define "ki.dbSecretKey" -}}
{{- if .Values.database.existingSecret -}}
{{- .Values.database.existingSecretKey -}}
{{- else -}}
KI_DATABASE_URL
{{- end -}}
{{- end -}}

{{- define "ki.configMapName" -}}
{{- default (printf "%s-config" (include "ki.fullname" .)) .Values.config.existingConfigMap -}}
{{- end -}}

{{- define "ki.embedUrl" -}}
{{- if .Values.embeddings.url -}}
{{- .Values.embeddings.url -}}
{{- else if .Values.embed.enabled -}}
{{- printf "http://%s-embed:11435/v1" (include "ki.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/* Environment that the server, the migration and the build share. */}}
{{- define "ki.commonEnv" -}}
- name: KI_DATABASE_URL
  valueFrom:
    secretKeyRef:
      name: {{ include "ki.dbSecretName" . }}
      key: {{ include "ki.dbSecretKey" . }}
{{- with .Values.database.schema }}
- name: KI_PG_SCHEMA
  value: {{ . | quote }}
{{- end }}
{{- with (include "ki.embedUrl" .) }}
- name: KI_EMBED_URL
  value: {{ . | quote }}
{{- end }}
- name: KI_DOCS_MODE
  value: {{ .Values.embeddings.docsMode | quote }}
{{- with .Values.server.addons }}
# The server and the build must agree on the add-ons: code-grep, for one, decides what a build publishes.
- name: KI_ADDONS
  value: {{ . | quote }}
{{- end }}
# No systemd unit to restart after a docs sync (bin/embed_client.py).
- name: KI_EMBED_RELEASE
  value: "off"
{{- end -}}

{{/* The writable folders of a pod with a read-only root file system. */}}
{{- define "ki.scratchMounts" -}}
- name: data
  mountPath: /var/lib/knowledge-index
- name: tmp
  mountPath: /tmp
- name: home
  mountPath: /home/ki
- name: config
  mountPath: /etc/knowledge-index
  readOnly: true
{{- end -}}

{{- define "ki.configVolume" -}}
- name: config
  configMap:
    name: {{ include "ki.configMapName" . }}
{{- end -}}
