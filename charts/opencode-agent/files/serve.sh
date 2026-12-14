#!/bin/sh
# Runs OpenCode with the workspace lock: one OpenCode per workspace volume.
#
# kagent rolls the Deployment with maxSurge 1 and maxUnavailable 0, so the old pod stops only
# once the new pod is Ready, and the new pod is Ready only once its OpenCode listens. Waiting
# for the lock alone would wait forever. The new pod therefore asks for the workspace in
# HANDOVER while it waits; the holder stops its OpenCode, frees the lock and idles, not Ready,
# until the rollout removes its pod. A request older than HANDOVER_FRESH_SECONDS is from a pod
# that is gone and is not followed. A pod that already took the workspace once in the last
# HANDOVER_REPEAT_SECONDS and failed (its new revision does not start) is not handed it again:
# it waits for the fallback below, as without a handover.
#
# Usage: serve.sh <command and arguments of the OpenCode server>
set -u

LOCK=${OPENCODE_LOCK:-/workspace/.opencode.lock}
HANDOVER=${OPENCODE_HANDOVER:-/workspace/.opencode.handover}
FRESH=${HANDOVER_FRESH_SECONDS:-30}
ASK_EVERY=${HANDOVER_ASK_SECONDS:-5}
CHECK_EVERY=${HANDOVER_CHECK_SECONDS:-2}
WAIT=${HANDOVER_WAIT_SECONDS:-60}
REPEAT=${HANDOVER_REPEAT_SECONDS:-600}
# the last pod this workspace was handed to, and when
HANDED=${OPENCODE_HANDED:-$HANDOVER.last}
# the readiness probe passes while this file exists
UNANSWERED=${OPENCODE_UNANSWERED:-/tmp/opencode-handover-unanswered}
BACKUP_DB=${OPENCODE_BACKUP_DB:-/etc/opencode-agent/backup-db.sh}
ME=${OPENCODE_POD:-$(hostname)}

log() { echo "serve: $*" >&2; }

# a request names its pod and is renewed while that pod waits
ask() {
	while :; do
		echo "$ME" >"$HANDOVER.$ME" && mv -f "$HANDOVER.$ME" "$HANDOVER"
		sleep "$ASK_EVERY"
	done
}

# the pod a fresh request names, unless it is this one
asked_by() {
	req=$(cat "$HANDOVER" 2>/dev/null) || return 1
	[ -n "$req" ] && [ "$req" != "$ME" ] || return 1
	changed=$(stat -c %Y "$HANDOVER" 2>/dev/null) || return 1
	now=$(date +%s)
	[ $((now - changed)) -le "$FRESH" ] || return 1
	set -- $(cat "$HANDED" 2>/dev/null)
	if [ "${1:-}" = "$req" ] && [ $((now - ${2:-0})) -le "$REPEAT" ]; then
		return 1
	fi
	echo "$req"
}

exec 9>>"$LOCK"
rm -f "$UNANSWERED"
if ! flock -n -x 9; then
	log "workspace held by another pod; asking for it"
	asker=""
	waiter=""
	getter=""
	trap 'kill $asker $waiter $getter 2>/dev/null; exit 0' TERM INT
	ask &
	asker=$!
	# A holder that never hands over (a pod of chart 0.13, or a hung one) would hold the
	# rollout forever. After HANDOVER_WAIT_SECONDS the readiness probe passes on this file
	# while the pod waits, as before the handover, so the rollout stops the holder.
	(
		sleep "$WAIT"
		log "no handover in ${WAIT}s; Ready while waiting so that the rollout stops the holder"
		touch "$UNANSWERED"
	) &
	waiter=$!
	# in the background, so that a stop while waiting is handled at once
	flock -x 9 &
	getter=$!
	wait "$getter"
	kill "$asker" "$waiter" 2>/dev/null
	wait "$asker" "$waiter" 2>/dev/null
	rm -f "$UNANSWERED"
	log "workspace taken over"
fi
rm -f "$HANDOVER.$ME"
[ "$(cat "$HANDOVER" 2>/dev/null)" = "$ME" ] && rm -f "$HANDOVER"

trap 'exit 0' TERM INT
sh "$BACKUP_DB" || exit $?
# OpenCode does not inherit the lock: the lock ends with this script
"$@" 9>&- &
child=$!
trap 'kill -TERM "$child" 2>/dev/null; wait "$child"; exit 0' TERM INT

while kill -0 "$child" 2>/dev/null; do
	if req=$(asked_by); then
		log "handing the workspace to $req"
		echo "$req $(date +%s)" >"$HANDED"
		kill -TERM "$child" 2>/dev/null
		wait "$child"
		flock -u 9
		exec 9>&-
		trap 'exit 0' TERM INT
		# idle without OpenCode until the rollout stops this pod. The asking pod takes the
		# lock at once; a lock that stays free means it is gone, and a restart of this
		# container takes the workspace back
		free=0
		while [ "$free" -lt "$FRESH" ]; do
			sleep "$CHECK_EVERY" &
			wait $!
			if (exec 8>>"$LOCK" && flock -n -x 8); then
				free=$((free + CHECK_EVERY))
			else
				free=0
			fi
		done
		log "nobody took the workspace in ${FRESH}s; restarting to serve it again"
		exit 1
	fi
	sleep "$CHECK_EVERY" &
	wait $!
done
wait "$child"
