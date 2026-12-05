#!/bin/sh
set -eu
cd "$(dirname "$0")"
for version in v1 v2; do
    image="localhost/baby-service-upgrade:$version"
    podman build --format docker --build-arg "VERSION=$version" -t "$image" baby
    podman save --format docker-archive -o "measured-data/$version.tar" "$image"
done
podman save --format docker-archive -o parent.tar docker.io/library/python:3.12-alpine
exec atakit workload build --dir . --engine podman "$@"
