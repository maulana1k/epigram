"""The POSIX shell that `epigram deploy` runs on the server.

Every script is static text after a header of quoted assignments (`header`), so no value from epigram.toml is ever part of
the code. Scripts reach the server on the standard input of `sh -s`. Each one is a `main` function called on its last
line, so a connection that breaks while the script is being sent runs nothing. Answers are `epigram-deploy: key=value`
lines on stdout; anything else on stdout (a login banner) is ignored.
"""

from __future__ import annotations

import shlex
from collections.abc import Mapping

ANSWER = "epigram-deploy: "

_SAY = """\
say() { printf 'epigram-deploy: %s\\n' "$*"; }
fail() { say "result=$1"; exit 1; }
"""

# One deploy at a time per app. The lock holds a process id, so a lock left by a crash or a reboot is taken over.
_LOCK = """\
lock() {
  if ! mkdir "$dir/lock" 2>/dev/null; then
    sleep 1
    pid=$(cat "$dir/lock/pid" 2>/dev/null)
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then fail busy; fi
    rm -rf "$dir/lock"
    mkdir "$dir/lock" 2>/dev/null || fail busy
  fi
  echo $$ > "$dir/lock/pid"
}
unlock() { rm -rf "$dir/lock"; }
"""

# Ready means: running, not restarted since it was started, and /readyz answers 200 from inside the container.
# `$2` is the number of restarts to accept: a container that was started before can carry an old count.
_READY = """\
ready() {
  docker exec "$1" python -c "$probe" "$2" >/dev/null 2>&1 </dev/null
}
wait_ready() {
  end=$(( $(date +%s) + timeout ))
  p=$(docker inspect -f '{{index .Config.Labels "epigram.deploy.port"}}' "$1") || return 1
  while :; do
    state=$(docker inspect -f '{{.State.Running}} {{.RestartCount}}' "$1") || return 1
    case $state in true*) ;; *) return 1 ;; esac
    [ "${state#true }" -le "$2" ] || return 1
    ready "$1" "$p" && return 0
    [ "$(date +%s)" -lt "$end" ] || return 1
    sleep 1
  done
}
"""

INSPECT = _SAY + """\
main() {
  command -v docker >/dev/null 2>&1 || fail no-docker
  platform=$(docker version --format '{{.Server.Os}}/{{.Server.Arch}}') || fail docker-refused
  say "platform=$platform"
  case $dir in *[!A-Za-z0-9._/-]*) fail bad-home ;; esac
  say "dir=$dir"
  docker ps -a --filter "label=epigram.deploy.app=$name" --format 'epigram-deploy: container={{.Names}}|{{.State}}|{{.Status}}' \\
    || fail docker-refused
  for f in current previous switching; do
    if [ -s "$dir/$f" ]; then say "$f=$(head -n 1 "$dir/$f")"; fi
  done
  if [ -f "$dir/env" ]; then sed -n 's/^\\([A-Za-z_][A-Za-z0-9_]*\\)=..*/epigram-deploy: env=\\1/p' "$dir/env"; fi
  for m in "$@"; do
    if [ -f "$dir/models/$m" ]; then say "model=$(($(wc -c < "$dir/models/$m")))|$m"; else say "model=missing|$m"; fi
  done
  say result=ok
}
"""

READINESS = _SAY + _READY + """\
main() {
  p=$(docker inspect -f '{{index .Config.Labels "epigram.deploy.port"}}' "$container") || fail not-ready
  if ready "$container" "$p"; then say result=ready; else fail not-ready; fi
}
"""

# Creates the folder, then starts the new version beside the running one: no port, and storage of its own inside the
# container, because the data folder has room for one server process (its event log has one writer).
TRIAL = _SAY + _LOCK + _READY + """\
main() {
  umask 077
  trap '' HUP PIPE
  mkdir -p "$dir/data" "$dir/models" && chmod 700 "$dir" || fail folder
  lock
  chmod 755 "$dir/models"
  { [ -f "$dir/env" ] || : > "$dir/env"; } && chmod 600 "$dir/env" || { unlock; fail folder; }
  if grep -v -E '^([A-Za-z_][A-Za-z0-9_]*=|#|$)' "$dir/env" >/dev/null; then unlock; fail env-file; fi
  if [ "$(docker image inspect -f '{{.Os}}/{{.Architecture}}' "$image")" != "$platform" ]; then unlock; fail image; fi
  if ! docker run --rm --user 0 --network none --mount "type=bind,src=$dir/data,dst=/data" --entrypoint chown \\
    "$image" 10001:10001 /data </dev/null; then unlock; fail folder; fi
  docker rm -f -v "$trial" >/dev/null 2>&1
  if docker run -d --name "$trial" "$@" "$image" >/dev/null </dev/null && wait_ready "$trial" 0; then
    docker rm -f -v "$trial" >/dev/null
    unlock
    say result=ok
  else
    docker stop "$trial" >/dev/null 2>&1
    unlock
    fail trial
  fi
}
"""

# Runs on the server from start to end: a lost connection does not stop it half way (HUP and PIPE are ignored).
# `$new` is created before the old version stops, so a wrong option costs no downtime.
SWITCH = _SAY + _LOCK + _READY + """\
finish() { rm -f "$dir/switching"; unlock; }
save() { printf '%s\\n' "$2" > "$dir/$1.new" && mv -f "$dir/$1.new" "$dir/$1"; }
main() {
  umask 077
  trap '' HUP PIPE
  [ -d "$dir" ] || fail folder
  lock
  old=$(docker ps --filter "label=epigram.deploy.app=$name" --format '{{.Names}}') || { unlock; fail docker-refused; }
  case $old in *'
'*) unlock; fail two-running ;; esac
  if [ -z "$old" ] && [ -s "$dir/switching" ]; then old=$(head -n 1 "$dir/switching"); fi
  if [ "$old" = "$new" ]; then unlock; fail same; fi
  if [ "$mode" = deploy ]; then
    if ! docker create --name "$new" "$@" "$image" >/dev/null; then
      docker rm -f -v "$new" >/dev/null 2>&1
      unlock
      fail create
    fi
  elif ! docker inspect "$new" >/dev/null 2>&1; then
    unlock
    fail gone
  fi
  if [ -n "$old" ] && ! save switching "$old"; then unlock; fail folder; fi
  restarts=$(docker inspect -f '{{.RestartCount}}' "$new")
  t0=$(date +%s)
  if { [ -z "$old" ] || docker stop -t "$stop_s" "$old" >/dev/null; } && docker start "$new" >/dev/null \\
    && wait_ready "$new" "${restarts:-0}"
  then
    say "gap=$(( $(date +%s) - t0 ))"
    last=$old
    [ -n "$last" ] || last=$(head -n 1 "$dir/current" 2>/dev/null)
    [ "$last" = "$new" ] && last=
    if { [ -z "$last" ] || save previous "$last"; } && save current "$new"; then
      say "previous=$last"
      if [ "$mode" = deploy ]; then prune; fi
    else
      say warning=state
    fi
    finish
    say result=ok
    return 0
  fi
  docker stop -t "$stop_s" "$new" >/dev/null 2>&1 || docker kill "$new" >/dev/null 2>&1
  if [ -z "$old" ]; then finish; fail none; fi
  tries=0
  until docker start "$old" >/dev/null; do
    tries=$((tries + 1))
    if [ "$tries" -ge 5 ]; then unlock; fail down; fi
    sleep 1
  done
  if wait_ready "$old" 1000000; then
    say "gap=$(( $(date +%s) - t0 ))"
    finish
    fail returned
  fi
  finish
  fail returned-not-ready
}
prune() {
  docker ps -a --filter "label=epigram.deploy.app=$name" --format '{{.Names}}' | while read -r c; do
    case $c in "$new"|"$last") ;; *) docker rm -v "$c" >/dev/null 2>&1 </dev/null ;; esac
  done
  docker image ls --filter "reference=$repo" --format '{{.Repository}}:{{.Tag}}' | while read -r i; do
    case epigram-$name-${i##*:} in "$new"|"$last") ;; *) docker image rm "$i" >/dev/null 2>&1 </dev/null ;; esac
  done
}
"""

# Values arrive on standard input as NAME=value lines and end with a marker line, so a broken connection cannot leave
# half a file: the new file replaces the old one only when the marker is there.
SET_ENV = _SAY + """\
main() {
  umask 077
  mkdir -p "$dir" && chmod 700 "$dir" || fail folder
  tmp="$dir/env.$$"
  { if [ -f "$dir/env" ]; then grep -v -E "^($names)=" "$dir/env"; fi; cat; } > "$tmp"
  if [ "$(tail -n 1 "$tmp")" != "$marker" ]; then rm -f "$tmp"; fail incomplete; fi
  if sed '$d' "$tmp" > "$tmp.new" && mv -f "$tmp.new" "$dir/env"; then rm -f "$tmp"; say result=ok
  else rm -f "$tmp" "$tmp.new"; fail folder; fi
}
"""


def script(body: str, values: Mapping[str, str], args: tuple[str, ...] = (), *, dir_: str, stdin: bool = False) -> str:
    """`body` with its variables. `args` become "$@" of `main`; an argument that starts with `$dir` keeps that
    variable, the rest is quoted. `stdin`: main reads the standard input (then the script is sent with `sh -c`)."""
    lines = [f"{k}={shlex.quote(v)}" for k, v in values.items()]
    home = dir_.startswith("~/")
    lines.append('dir="$HOME"/' + shlex.quote(dir_[2:]) if home else "dir=" + shlex.quote(dir_))
    call = "main"
    for i, arg in enumerate(args):  # an option and its value share a line
        is_value = i > 0 and args[i - 1].startswith("--") and not arg.startswith("--")
        call += (" " if is_value else " \\\n  ") + quote_dir(arg)
    return "\n".join([*lines, body.rstrip("\n"), call + ("" if stdin else " </dev/null")]) + "\n"


DIR = "\0dir"  # stands for the folder on the server inside an argument; NUL cannot occur in a value


def quote_dir(arg: str) -> str:
    head, sep, tail = arg.partition(DIR)
    if not sep:
        return shlex.quote(arg)
    return (shlex.quote(head) if head else "") + '"$dir"' + (shlex.quote(tail) if tail else "")
