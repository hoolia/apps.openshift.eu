{{/* Names */}}
{{- define "mautic.name" -}}
{{- .Chart.Name -}}
{{- end }}

{{- define "mautic.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end }}
{{- end }}

{{/*
The public host: the host of upstream.mautic.siteUrl, the one host name
source (Route, SAML entity ID, OAuth resource).
*/}}
{{- define "mautic.host" -}}
{{- $siteUrl := required "upstream.mautic.siteUrl is required: Mautic builds its links from it" .Values.upstream.mautic.siteUrl -}}
{{- $parts := urlParse $siteUrl -}}
{{- $host := $parts.host -}}
{{- if not $host -}}
{{- fail (printf "upstream.mautic.siteUrl %q has no host" $siteUrl) -}}
{{- end -}}
{{- $host -}}
{{- end }}

{{/* Common labels of this chart's own objects */}}
{{- define "mautic.commonLabels" -}}
app: {{ include "mautic.name" . }}
app.kubernetes.io/name: {{ include "mautic.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/part-of: {{ include "mautic.name" . }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" }}
{{- end }}

{{/* Values of a generated secret: a value wins; else what the cluster
already holds; else a new one (the managed Template passes every value, so
Argo CD never regenerates one). */}}
{{- define "mautic.secretValue" -}}
{{- $found := lookup "v1" "Secret" .ctx.Release.Namespace .name -}}
{{- $existing := dict -}}
{{- if $found }}{{- $existing = $found.data }}{{- end -}}
{{- if .value -}}
{{ .value | b64enc | quote }}
{{- else if hasKey $existing .key -}}
{{ index $existing .key | quote }}
{{- else -}}
{{ randAlphaNum (int .length) | b64enc | quote }}
{{- end -}}
{{- end }}

{{/* ConfigMap and Job that carry the IdP SAML metadata */}}
{{- define "mautic.samlMetadataConfigMap" -}}
mautic-saml-metadata
{{- end }}
