#!/bin/sh
set -eu
cd "$(dirname "$0")"
manifest=atakit-workload.toml
if [ "${1:-}" = "--gpu" ]; then
    manifest=atakit-workload-gpu.toml
    shift
fi
# Stage only the container inputs. Large operator files stay outside its layers.
output=${OUTPUT_DIR:-$PWD/dist}
mkdir -p "$output"
stage=$(mktemp -d "${TMPDIR:-$output}/kernel-regression.XXXXXX")
trap 'rm -rf "$stage"' EXIT
cp Containerfile probe.py benchmarks.py "$stage"
cp "$manifest" "$stage/atakit-workload.toml"
atakit workload build --engine podman --dir "$stage" --output "$output" "$@"
