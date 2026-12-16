#!/bin/sh
# Pull a Docker Hub image with a read-only fallback registry. GitHub-hosted
# runners share Docker Hub auth rate limits, so a transient Hub 401/429
# otherwise fails every independent CI job at once.
set -eu

image=$1
case $image in
  opensuse/*)
    fallback="registry.opensuse.org/$image"
    ;;
  */*)
    fallback="mirror.gcr.io/$image"
    ;;
  *)
    fallback="mirror.gcr.io/library/$image"
    ;;
esac

pull() {
  candidate=$1
  for attempt in 1 2 3; do
    if docker pull -q "$candidate"; then
      return 0
    fi
    if [ "$attempt" -lt 3 ]; then
      sleep $((attempt * 10))
    fi
  done
  return 1
}

if pull "$image"; then
  exit 0
fi

echo "docker.io pull failed for $image; trying $fallback" >&2
pull "$fallback"
if [ "$fallback" != "$image" ]; then
  docker tag "$fallback" "$image"
fi
