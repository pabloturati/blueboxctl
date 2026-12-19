#!/bin/bash
# E12 baseline N2: one sandboxed medium run with plain gcloud.
# THIS COSTS MONEY: it starts a real job in your project. Read it before you run it.
#
# Starts exactly one execution. If its outcome is unclear it stops, keeps everything and
# prints what to check. It never sends the job or the execution a second time.
#
# Needs: PROJECT REGION BUCKET WORKER IMAGE, all set by hand. No value comes from gcloud.
set -euo pipefail
: "${PROJECT:?}" "${REGION:?}" "${BUCKET:?}" "${WORKER:?}" "${IMAGE:?}"
cd "$(dirname "$0")/../.."

RUN="native-$(date +%s)"
FILES="gs://$BUCKET/runs/$RUN"
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
where=(--project="$PROJECT" --region="$REGION")
step() { printf '%s %s\n' "$(date +%s)" "$*" >&2; }
stop() {
  step "STOPPED: $*. Nothing was sent again. Job $RUN, files $FILES"
  exit 20
}

step preflight
[[ "$IMAGE" == *@sha256:* ]] || stop "the image is not pinned by digest"
[[ -z "$(gcloud run jobs list "${where[@]}" --format='value(metadata.name)')" ]] ||
  stop "the project already has a job"
gcloud storage buckets describe "gs://$BUCKET" --project="$PROJECT" \
  --format='yaml(location,soft_delete_policy,public_access_prevention,lifecycle_config)' >&2

step upload
sed -e "s|@RUN@|$RUN|g" -e "s|@BUCKET@|$BUCKET|g" -e "s|@WORKER@|$WORKER|g" \
  -e "s|@IMAGE@|$IMAGE|g" experiments/native/job.yaml > "$WORK/job.yaml"
cp workloads/params/medium.json "$WORK/params.json"
: > "$WORK/.keep"
gcloud storage cp workloads/collatz.py "$WORK/params.json" "$FILES/in/" --project="$PROJECT"
gcloud storage cp "$WORK/.keep" "$FILES/out/.keep" --project="$PROJECT"

step "create the job, without running it"
gcloud run jobs replace "$WORK/job.yaml" "${where[@]}" || stop "creating the job failed or is unclear"

step "execute once and wait"
gcloud run jobs execute "$RUN" "${where[@]}" --wait || stop "the execution failed or is unclear"
count=$(gcloud run jobs executions list --job="$RUN" "${where[@]}" --format='value(metadata.name)' | wc -l)
[[ "$count" -eq 1 ]] || stop "expected one execution, found $((count))"

step "collect and check"
gcloud storage cp "$FILES/out/histogram.json" "$WORK/histogram.json" --project="$PROJECT"
python3 - "$WORK/histogram.json" <<'PY' || stop "the checksum is wrong"
import json, pathlib, sys
sys.path.insert(0, "workloads")
from merge import checksum, merge
found = checksum(merge([json.loads(pathlib.Path(sys.argv[1]).read_text())]))
frozen = json.loads(pathlib.Path("workloads/collatz.v1.json").read_text())["sizes"]["medium"]
print("checksum", found)
sys.exit(found != frozen["sha256"])
PY

step "clean up and confirm"
gcloud run jobs delete "$RUN" "${where[@]}" --quiet
gcloud storage rm --recursive "$FILES/" --project="$PROJECT"
[[ -z "$(gcloud run jobs list "${where[@]}" --format='value(metadata.name)')" ]] ||
  stop "a job is still listed"
if left=$(gcloud storage ls "$FILES/" --project="$PROJECT" 2>&1); then
  stop "files are still listed: $left"
elif [[ "$left" != *"matched no objects"* ]]; then
  stop "the file check gave no clear answer"
fi
step done
