{{- define "datalinkruntime.image" -}}
{{- printf "%s/%s:%s" .root.Values.images.repositoryPrefix .component (default .root.Chart.AppVersion .root.Values.images.tag) -}}
{{- end -}}

{{- define "datalinkruntime.podSettings" -}}
automountServiceAccountToken: false
{{- with .Values.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.nodeSelector }}
nodeSelector:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}

{{- define "datalinkruntime.releaseLabel" -}}
app.kubernetes.io/instance: {{ .Release.Name | quote }}
{{- end -}}
