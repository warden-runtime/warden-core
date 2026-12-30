#!/usr/bin/env bash
# Build the engine and worker images, start docker-compose.example.yml on an empty database,
# and run the mock saga to the end. Uses its own project name, ports, settings, and volumes.
set -euo pipefail
cd "$(dirname "$0")/.."

port="${SMOKE_ENGINE_PORT:-18000}"
tmp="$(mktemp -d)"
export ENGINE_URL="http://127.0.0.1:${port}"
printf 'POSTGRES_DB=engine_db\nPOSTGRES_USER=smoke\nPOSTGRES_PASSWORD=smoke\n' >"$tmp/env"
cat >"$tmp/override.yml" <<YML
services:
  postgres:
    ports: !reset []
  migrate:
    env_file: !override ["$tmp/env"]
  engine:
    env_file: !override ["$tmp/env"]
    ports: !override ["127.0.0.1:${port}:8000"]
  worker:
    env_file: !override ["$tmp/env"]
YML

compose() {
	docker compose --project-name warden-smoke --project-directory . --env-file "$tmp/env" \
		-f docker-compose.example.yml -f "$tmp/override.yml" "$@"
}
finish() {
	status=$?
	if [ "$status" -ne 0 ]; then
		compose logs --tail 80 || true
	fi
	compose down --volumes --rmi local --timeout 5 >/dev/null 2>&1 || true
	rm -rf "$tmp"
	exit "$status"
}
trap finish EXIT

compose build
compose up --detach --wait --wait-timeout 120 engine worker
for service in engine worker; do
	uid="$(compose exec -T "$service" id -u)"
	if [ "$uid" = 0 ]; then
		echo "FAIL: the $service image runs as root" >&2
		exit 1
	fi
done

warden() { uv run --extra cli warden "$@"; }
for manifest in worker.mock-mcp step.mock-greet step.mock-summarize saga.mock-mcp; do
	warden deploy -f "config/${manifest}.yaml"
done
started="$(warden start saga -n mock-mcp-saga -v 0.1.0 --input '{"name":"Ada"}')"
trace_id="$(grep -oE '[0-9a-f]{32}' <<<"$started" | head -n 1)"
for _ in $(seq 30); do
	saga="$(curl -fsS "${ENGINE_URL}/v1/sagas/${trace_id}")"
	case "$saga" in
	*'"status":"COMPLETED"'*)
		echo "OK: images built, migrated, and ran saga ${trace_id} to COMPLETED"
		exit 0
		;;
	*'"status":"FAILED"'*) break ;;
	esac
	sleep 1
done
echo "FAIL: the mock saga did not complete: ${saga}" >&2
exit 1
