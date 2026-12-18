#!/usr/bin/env bash
# Poll the dedicated Lite broker without starting a Python process at idle.
set -euo pipefail

project=${1:-securo-lite}
worker="$project-celery-worker-1"
read -r policy running < <(
    docker inspect --type container --format '{{.HostConfig.RestartPolicy.Name}} {{.State.Running}}' "$worker"
)
if [[ $policy != no ]]; then
    echo "The worker must be created by the Lite profile (restart policy: no)" >&2
    exit 1
fi

# Kombu's default Redis priority buckets and visibility-timeout index.
# Count unacknowledged deliveries too so a replacement worker can recover them.
pending=$(docker exec "$project-redis-1" redis-cli --raw EVAL_RO '
    local pending = redis.call("ZCARD", "unacked_index")
    local sep = string.char(6, 22)
    for _, key in ipairs({"celery", "celery" .. sep .. "3", "celery" .. sep .. "6", "celery" .. sep .. "9"}) do
        pending = pending + redis.call("LLEN", key)
    end
    return pending
' 0)
if [[ ! $pending =~ ^[0-9]+$ ]]; then
    echo "Could not read the Securo job count from Redis" >&2
    exit 1
fi

if (( pending > 0 )) && [[ $running == false ]]; then
    docker start "$worker"
elif (( pending == 0 )) && [[ $running == true ]]; then
    # The empty queue can still have an executing job. SIGTERM gives Celery a
    # warm shutdown, and the unlimited grace period avoids interrupting it.
    docker stop --time -1 "$worker"
fi
