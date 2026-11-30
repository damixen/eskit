#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

reset=false
yes=false
usage() { echo 'Usage: ./setup.sh [--reset [--yes]]'; }
die() { echo "ERROR: $*" >&2; exit 1; }
for arg in "$@"; do
    case "$arg" in
        --reset) reset=true ;;
        --yes) yes=true ;;
        -h|--help) usage; exit 0 ;;
        *) usage; die "Unknown argument: $arg" ;;
    esac
done
if $yes && ! $reset; then die '--yes requires --reset'; fi
for cmd in docker curl python3; do command -v "$cmd" >/dev/null || die "Missing $cmd"; done
[[ -f seed.py ]] || die 'Missing seed.py'
[[ -f docker-compose.yml ]] || die 'Missing docker-compose.yml'
compose=(docker compose -p eskit-demo -f docker-compose.yml)
url=http://127.0.0.1:9201
container=eskit-demo-es

# Fail closed if the Compose configuration differs from the isolated demo layout.
"${compose[@]}" config --format json | python3 -c '
import json, sys
c = json.load(sys.stdin)
s = c.get("services", {}).get("elasticsearch", {})
e = s.get("environment", {})
assert c.get("name") == "eskit-demo", "Unexpected project"
assert set(c["services"]) == {"elasticsearch"}, "Unexpected services"
assert s.get("container_name") == "eskit-demo-es", "Unexpected container"
assert e.get("cluster.name") == "eskit-demo", "Unexpected cluster"
p = s.get("ports", [])
assert len(p) == 1 and p[0].get("host_ip") == "127.0.0.1" and str(p[0].get("published")) == "9201" and p[0].get("target") == 9200, "Unexpected ports"
assert set(c.get("volumes", {})) == {"es-data", "es-snapshots"}, "Unexpected volumes"
for k, v in c["volumes"].items():
    assert v.get("name") == "eskit-demo_" + k and not v.get("external") and not v.get("driver_opts") and v.get("driver", "local") == "local", "Unsafe volume configuration"
assert {(v.get("type"), v.get("source"), v.get("target")) for v in s.get("volumes", [])} == {("volume", "es-data", "/usr/share/elasticsearch/data"), ("volume", "es-snapshots", "/mnt/snapshots")}, "Unexpected mounts"
' || die 'Compose safety validation failed'

# Verify ownership of any existing container and volumes before removing anything.
if docker container inspect "$container" >/dev/null 2>&1; then
    [[ $(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$container") == eskit-demo ]] || die 'Container belongs to another project'
fi
for v in es-data es-snapshots; do
    if docker volume inspect "eskit-demo_$v" >/dev/null 2>&1; then
        [[ $(docker volume inspect -f '{{index .Labels "com.docker.compose.project"}}' "eskit-demo_$v") == eskit-demo ]] || die "Unexpected volume ownership: $v"
    fi
done
identity() { curl --noproxy '*' -fsS --max-time 5 "$url/"; }
check_identity() { python3 -c 'import json,sys; d=json.load(sys.stdin); assert d.get("cluster_name")=="eskit-demo", "Wrong cluster"; assert d.get("cluster_uuid") not in (None,"","_na_"), "Cluster not initialized"; print(d["cluster_uuid"])'; }
if current=$(identity 2>/dev/null); then
    printf '%s' "$current" | check_identity >/dev/null || die 'Unexpected cluster on port 9201'
fi
if $reset; then
    echo 'WARNING: This deletes all demo indices, snapshots and repository storage.'
    if ! $yes; then
        read -r -p 'Type eskit-demo to confirm: ' answer
        [[ $answer == eskit-demo ]] || die 'Reset cancelled'
    fi
    "${compose[@]}" down -v
fi
"${compose[@]}" up -d

echo 'Waiting for Elasticsearch...'
uuid=''
for ((i=0; i<120; i++)); do
    if current=$(identity 2>/dev/null); then
        uuid=$(printf '%s' "$current" | check_identity) || die 'Unexpected cluster identity'
        break
    fi
    sleep 2
done
[[ -n $uuid ]] || die 'Elasticsearch readiness timeout'
# Confirm the endpoint and the intended container identify the same cluster.
inside=$(docker exec "$container" curl -fsS http://localhost:9200/ | check_identity)
[[ $inside == "$uuid" ]] || die 'Endpoint does not match demo container'
echo "Demo cluster UUID: $uuid"
assert_identity() { [[ $(identity | check_identity) == "$uuid" ]] || die 'Cluster identity changed'; }
api() { curl --noproxy '*' -fsS --max-time 60 "$@"; }
assert_identity
docker exec -u 0 "$container" chown 1000:0 /mnt/snapshots
docker exec "$container" test -w /mnt/snapshots || die 'Snapshot directory not writable'
repos=$(api "$url/_snapshot/_all")
if printf '%s' "$repos" | python3 -c 'import json,sys; sys.exit(0 if "demo_repo" in json.load(sys.stdin) else 1)'; then
    printf '%s' "$repos" | python3 -c 'import json,sys; r=json.load(sys.stdin)["demo_repo"]; assert r["type"]=="fs" and r["settings"]["location"]=="/mnt/snapshots/demo_repo"' || die 'Unexpected demo_repo configuration'
else
    assert_identity
    api -X PUT "$url/_snapshot/demo_repo" -H 'Content-Type: application/json' -d '{"type":"fs","settings":{"location":"/mnt/snapshots/demo_repo"}}'
    echo
fi
indices=$(api "$url/_cat/indices/demo-*?format=json&expand_wildcards=all")
snapshots=$(api "$url/_snapshot/_all/_all?ignore_unavailable=true")
if printf '%s\n%s\n' "$indices" "$snapshots" | python3 -c 'import json,sys; i=json.loads(sys.stdin.readline()); s=json.loads(sys.stdin.readline()); sys.exit(0 if not i and not s["snapshots"] else 1)'; then
    assert_identity
    python3 seed.py --url "$url" --start-date 2026-11-01 --seed 42
else
    echo 'Existing demo indices or snapshots detected; skipping seeding to preserve data.'
    echo 'Use --reset to restore the original dataset (including after a partial seed).'
fi
assert_identity
echo 'Demo environment ready at http://127.0.0.1:9201'
echo 'Refresh the ESKit demo host cache before using it.'
