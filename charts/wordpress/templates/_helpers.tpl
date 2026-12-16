{{/* Labels that are the same on every object of the chart. */}}
{{- define "wordpress.commonLabels" -}}
app.kubernetes.io/part-of: {{ .Release.Name | quote }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}

{{/* The Secret with the database passwords. */}}
{{- define "wordpress.secretName" -}}
{{- .Values.secrets.existingSecret | default (printf "%s-db" .Release.Name) -}}
{{- end -}}

{{/* The ConfigMap with the tracking settings of the project's Matomo. */}}
{{- define "wordpress.matomoConfigMap" -}}
{{- .Values.matomo.configMap | default (printf "matomo-site-%s" .Release.Name) -}}
{{- end -}}

{{- define "wordpress.restricted" -}}
allowPrivilegeEscalation: false
capabilities:
  drop:
  - ALL
runAsNonRoot: true
seccompProfile:
  type: RuntimeDefault
{{- end -}}

{{/* Apache listens on 8080, as an unprivileged user may. */}}
{{- define "wordpress.apacheConf" -}}
ports.conf: |
  Listen 8080
000-default.conf: |
  <VirtualHost *:8080>
    DocumentRoot /var/www/html
    ErrorLog ${APACHE_LOG_DIR}/error.log
    CustomLog ${APACHE_LOG_DIR}/access.log combined
  </VirtualHost>
{{- end -}}
