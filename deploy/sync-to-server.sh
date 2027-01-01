#!/usr/bin/env bash
# Preview by default. The source marker must independently identify the learner.
set -euo pipefail

die() { printf 'sync: %s\n' "$1" >&2; exit 1; }
[[ $# == 2 || ( $# == 3 && ${3:-} == --apply ) ]] || die "usage: $0 PROFILE_ID SOURCE_DIR [--apply]"
PROFILE=$1
[[ "$PROFILE" =~ ^[0-9a-f]{32}$ ]] || die "expected one full profile ID"
HOST="${SATPREP_HOST:?set SATPREP_HOST to the serving box hostname or IP}"
USER="${SATPREP_USER:-$USER}"
REMOTE="${SATPREP_REMOTE_DIR:-dev/sat}"
[[ "$REMOTE" =~ ^[A-Za-z0-9._/-]+$ && "$REMOTE" != /* && "$REMOTE" != *".."* ]] \
    || die "SATPREP_REMOTE_DIR must be a safe relative path"
cd -- "$2"
[[ -f profile_id && ! -L profile_id && $(cat profile_id) == "$PROFILE" ]] \
    || die "missing or mismatched source profile_id"
[[ -f outputs/wrong_questions.json && ! -L outputs/wrong_questions.json ]] \
    || die "missing Bluebook JSON"
for folder in outputs artifacts artifacts/html artifacts/images; do
    [[ -d "$folder" && ! -L "$folder" ]] || die "missing or linked $folder"
done

remote() {
    case "$1" in
        check-transfer|ingest|analyze) [[ $# == 1 ]] || die "unexpected argument" ;;
        prepare|publish) [[ ${2:-} =~ ^[a-f0-9]{32}$ ]] || die "invalid transfer ID" ;;
        *) die "unknown remote action" ;;
    esac
    ssh "$USER@$HOST" "bash -lc 'cd -- \"$REMOTE\" && .venv/bin/python -B -m satprep.maintenance $1 $PROFILE ${2:-}'"
}

TARGET="$USER@$HOST:$REMOTE/data/profiles/$PROFILE/imports/bluebook/"
remote check-transfer
printf 'Bluebook JSON, HTML and images from %s to %s\n' "$PWD" "$TARGET"
if [[ ${3:-} != --apply ]]; then
    echo 'Dry run only. Verify the nickname and ID before repeating with --apply.'
    exit 0
fi

BATCH=$(python3 -c 'import uuid; print(uuid.uuid4().hex)')
remote prepare "$BATCH"
rsync -rcR outputs/wrong_questions.json artifacts/html/ artifacts/images/ "${TARGET}batch-$BATCH/"
remote publish "$BATCH"
remote ingest
remote analyze
