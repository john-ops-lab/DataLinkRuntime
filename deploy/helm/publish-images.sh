#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 2 ]]; then
  echo "Usage: bash publish-images.sh VERSION REGISTRY/PROJECT" >&2
  exit 2
fi

version=$1
destination=$2
if [[ ! "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+(-[A-Za-z0-9.-]+)?$ ]] ||
   [[ ! "$destination" =~ ^[a-z0-9][a-z0-9.-]*(:[0-9]+)?(/[a-z0-9][a-z0-9._-]*)+$ ]]; then
  echo "Use the bundle version and a registry/project without an https scheme or trailing slash" >&2
  exit 2
fi

components=(control web postgres rabbitmq)
for component in "${components[@]}"; do
  docker image inspect "docker.io/dlr-offline/$component:$version" >/dev/null
done
for component in "${components[@]}"; do
  target="$destination/$component:$version"
  docker tag "docker.io/dlr-offline/$component:$version" "$target"
  docker push "$target"
done
