{{- define "dashboard.source" -}}
{{- $source := dict -}}
{{- range $path := list "Dockerfile" "requirements.txt" "dashboard.py" "templates/index.html" "static/dashboard.css" -}}
  {{- $_ := set $source $path (required (printf "Missing dashboard build input %s" $path) ($.Files.Get (printf "app/%s" $path))) -}}
{{- end -}}
{{- toJson $source -}}
{{- end -}}

{{- define "dashboard.imageTag" -}}
{{- printf "%s-%s" .Values.architecture (include "dashboard.source" . | sha256sum | trunc 24) -}}
{{- end -}}
