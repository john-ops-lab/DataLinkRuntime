#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -ne 3 ]; then
  echo "Usage: bash deploy/kubernetes-lite/build-bundle.sh VERSION arm64|amd64 OUTPUT_DIR" >&2
  exit 2
fi

version=$1
arch=$2
output=$3

if [[ ! "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+(-[A-Za-z0-9.-]+)?$ ]]; then
  echo "Invalid version" >&2
  exit 2
fi
case "$arch" in
  arm64|amd64) ;;
  *) echo "Unsupported architecture: $arch" >&2; exit 2 ;;
esac

repo=$(git -C "$(dirname "$0")" rev-parse --show-toplevel)
cd "$repo"
if [ -n "$(git status --porcelain)" ]; then
  echo "Build from a clean source checkout" >&2
  exit 1
fi
command -v helm >/dev/null || { echo "Helm is required to package the chart" >&2; exit 1; }
commit=$(git rev-parse HEAD)
platform="linux/$arch"
bundle="DataLinkRuntime-$version-k8s-$arch"
mkdir -p "$output"
output=$(cd "$output" && pwd -P)
if [ -e "$output/$bundle.tar.gz" ] || [ -e "$output/$bundle.tar.gz.sha256" ]; then
  echo "Bundle already exists in the output directory" >&2
  exit 1
fi

scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
root="$scratch/$bundle"
source_tree="$scratch/source"
mkdir -p "$root/manifests" "$root/helm" "$source_tree"
git archive "$commit" | tar -x -C "$source_tree"
legacy_dir="$source_tree/deploy/kubernetes-lite"
helm_dir="$source_tree/deploy/helm"
chart_values="$helm_dir/datalinkruntime/values.yaml"
sed "s/kubernetes.io\/arch: arm64/kubernetes.io\/arch: $arch/" "$chart_values" > "$chart_values.tmp"
mv "$chart_values.tmp" "$chart_values"
helm package "$helm_dir/datalinkruntime" --version "$version" --app-version "$version" \
  --destination "$root/helm"
cp "$helm_dir"/{ingress-account.example.yaml,containerd-hosts.example.toml,create-secrets.py,publish-images.sh} "$root/helm/"
for values in values-private-registry.yaml values-preloaded.yaml; do
  sed "s/kubernetes.io\/arch: arm64/kubernetes.io\/arch: $arch/" "$helm_dir/$values" > "$root/helm/$values"
done
sed -e "s/DLR_VERSION=1\.0\.1/DLR_VERSION=$version/" -e "s/DLR_ARCH=arm64/DLR_ARCH=$arch/" \
  "$helm_dir/INSTALL.md" > "$root/helm/INSTALL.md"
control="docker.io/dlr-offline/control:$version"
web="docker.io/dlr-offline/web:$version"
postgres="docker.io/dlr-offline/postgres:$version"
rabbitmq="docker.io/dlr-offline/rabbitmq:$version"
source_postgres=$(awk '$1 == "image:" && $2 ~ /^postgres:/ {print $2}' "$legacy_dir/data.yaml")
source_rabbitmq=$(awk '$1 == "image:" && $2 ~ /^rabbitmq:/ {print $2}' "$legacy_dir/data.yaml")

docker build --platform "$platform" --label "org.opencontainers.image.revision=$commit" \
  --label "org.opencontainers.image.version=$version" -t "$control" -f "$source_tree/docker/control.Dockerfile" "$source_tree"
docker build --platform "$platform" --label "org.opencontainers.image.revision=$commit" \
  --label "org.opencontainers.image.version=$version" -t "$web" -f "$source_tree/docker/web.Dockerfile" "$source_tree"
docker pull --platform "$platform" "$source_postgres"
docker pull --platform "$platform" "$source_rabbitmq"
docker tag "$source_postgres" "$postgres"
docker tag "$source_rabbitmq" "$rabbitmq"

printf 'Source commit: %s\nPlatform: %s\n' "$commit" "$platform" > "$root/IMAGE-MANIFEST.txt"
printf 'PostgreSQL upstream: %s\nRabbitMQ upstream: %s\n\n' "$source_postgres" "$source_rabbitmq" \
  >> "$root/IMAGE-MANIFEST.txt"
for image in "$control" "$web" "$postgres" "$rabbitmq"; do
  actual=$(docker image inspect "$image" --format '{{.Os}}/{{.Architecture}}')
  if [ "$actual" != "$platform" ]; then
    echo "Unexpected image architecture: $image ($actual)" >&2
    exit 1
  fi
  printf '%s ' "$image" >> "$root/IMAGE-MANIFEST.txt"
  docker image inspect "$image" --format '{{.Id}} {{.Os}}/{{.Architecture}}' \
    >> "$root/IMAGE-MANIFEST.txt"
done
docker image save --platform "$platform" "$control" "$web" "$postgres" "$rabbitmq" > "$root/images.tar"

cp "$legacy_dir"/{kustomization.yaml,app.yaml,data.yaml} "$root/manifests/"
sed -e "s/1\.0\.0/$version/g" -e "s/-k8s-arm64/-k8s-$arch/g" \
  "$legacy_dir/INSTALL.md" > "$root/INSTALL.md"
cp "$legacy_dir"/{collect-example.py,THIRD-PARTY.md} "$root/"
cp "$source_tree/LICENSE" "$root/LICENSE"
export DLR_BUNDLE_CONTROL="$control" DLR_BUNDLE_WEB="$web" DLR_BUNDLE_POSTGRES="$postgres"
export DLR_BUNDLE_RABBITMQ="$rabbitmq" DLR_BUNDLE_ROOT="$root"
python3 - <<'PY'
import os
from pathlib import Path

root = Path(os.environ["DLR_BUNDLE_ROOT"])
app = root / "manifests/app.yaml"
app.write_text(
    app.read_text()
    .replace("image: dlr-control:dev", f"image: {os.environ['DLR_BUNDLE_CONTROL']}")
    .replace("image: dlr-web:dev", f"image: {os.environ['DLR_BUNDLE_WEB']}")
    .replace("imagePullPolicy: IfNotPresent", "imagePullPolicy: Never"),
    encoding="utf-8",
)
data = root / "manifests/data.yaml"
lines = []
for line in data.read_text().splitlines():
    key = next((k for k in ("postgres", "rabbitmq") if line.strip().startswith(f"image: {k}:")), None)
    if key is not None:
        indent = line[: len(line) - len(line.lstrip())]
        lines.append(f"{indent}image: {os.environ['DLR_BUNDLE_' + key.upper()]}")
        lines.append(f"{indent}imagePullPolicy: Never")
    else:
        lines.append(line)
data.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY

checksum() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$@"
  else
    shasum -a 256 "$@"
  fi
}
(
  cd "$root"
  find . -type f ! -name SHA256SUMS.txt | LC_ALL=C sort |
    while IFS= read -r file; do
      checksum "${file#./}"
    done > SHA256SUMS.txt
)
tar -czf "$scratch/$bundle.tar.gz" -C "$scratch" "$bundle"
(
  cd "$scratch"
  checksum "$bundle.tar.gz" > "$bundle.tar.gz.sha256"
)
mv "$scratch/$bundle.tar.gz" "$output/"
mv "$scratch/$bundle.tar.gz.sha256" "$output/"
printf 'Bundle: %s/%s.tar.gz\n' "$output" "$bundle"
