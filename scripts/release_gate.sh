#!/usr/bin/env bash
#
# Release gate: the checks the normal test run cannot make. Run it before a push that will be
# deployed and before a tag.
#
#   scripts/release_gate.sh all        every stage (default)
#   scripts/release_gate.sh fresh      a brand-new box: empty data dir, real-box flags, one-click order
#   scripts/release_gate.sh upgrade    an existing box (previous release's data) survives this tree
#   scripts/release_gate.sh node       the node-marked tests, run where node exists
#
# What each stage proves, and what it does not, is in CONTRIBUTING.md ("Release gate").
#
# Docker only: nothing is installed on the host. Everything it creates is named gate-<run id>-... and
# removed on exit (containers, volumes, images, the temp directory). It never touches anything else.
# Building the images uses the network (base images, apt, pip); every test step runs offline.
#
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_ID="$(date +%H%M%S)-$$"
PREFIX="gate-${RUN_ID}"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/${PREFIX}.XXXXXX")"
random_hex() { head -c "$1" /dev/urandom | od -An -tx1 | tr -d ' \n'; }
TOKEN="$(random_hex 20)"
PASSWORD="gate-password-$(random_hex 6)"

REGISTRY="${WORK}/created"   # a file, not arrays: stages run in subshells
: >"$REGISTRY"
RESULTS=()
FAILED=0

say()  { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
ok()   { printf '    \033[32mok\033[0m   %s\n' "$*"; }
fail() { printf '    \033[1;31mFAIL\033[0m %s\n' "$*" >&2; return 1; }

cleanup() {
  local status=$?
  set +e
  local kind k name
  # only names this run created (all start with the gate- prefix); containers first, images last
  for kind in container volume image; do
    while read -r k name; do
      [[ "$k" == "$kind" && "$name" == "${PREFIX}-"* ]] || continue
      case "$kind" in
        container) docker rm -f "$name" >/dev/null 2>&1 ;;
        volume) docker volume rm -f "$name" >/dev/null 2>&1 ;;
        image) docker rmi -f "$name" >/dev/null 2>&1 ;;
      esac
    done <"$REGISTRY"
  done
  rm -rf "$WORK"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT TERM


# ---- helpers ---------------------------------------------------------------------------------

# env a real box runs with (admin token generated per run; no override env)
box_env() {
  printf '%s\n' -e "DBBASIC_ADMIN_TOKEN=${TOKEN}" \
    -e DBBASIC_ENABLE_PASSWORD_LOGIN=true \
    -e DBBASIC_ENABLE_PERMISSION_ENFORCEMENT=true \
    -e DBBASIC_ENABLE_PACKAGE_INSTALLS=true "$@"
}

new_volumes() {   # NAME -> sets DATA_VOL OBJ_VOL
  DATA_VOL="${PREFIX}-$1-data"; OBJ_VOL="${PREFIX}-$1-objects"
  docker volume create "$DATA_VOL" >/dev/null; docker volume create "$OBJ_VOL" >/dev/null
  echo "volume $DATA_VOL" >>"$REGISTRY"; echo "volume $OBJ_VOL" >>"$REGISTRY"
}

build_image() {   # TAG CONTEXT_DIR [extra docker build args]
  local tag="$1" ctx="$2"; shift 2
  say "Building image $tag"
  docker build -q -t "$tag" --build-arg "BUILD_COMMIT=$(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || true)" "$@" "$ctx" >/dev/null
  echo "image $tag" >>"$REGISTRY"
}

export_tree() {   # DEST: the working tree as it stands (tracked files, including uncommitted edits)
  mkdir -p "$1"
  ( cd "$ROOT" && git ls-files -z --cached --others --exclude-standard | tar --null -T - -cf - 2>/dev/null ) | tar -xf - -C "$1"
}

start_box() {   # NAME IMAGE [extra env args...] -> sets CID PORT; uses DATA_VOL OBJ_VOL
  local name="${PREFIX}-$1" image="$2"; shift 2
  local args=()
  while IFS= read -r line; do args+=("$line"); done < <(box_env)
  CID="$name"
  echo "container $name" >>"$REGISTRY"
  docker run -d --name "$name" -v "${DATA_VOL}:/data/state" -v "${OBJ_VOL}:/data/objects" \
    -p 127.0.0.1::8001 "${args[@]}" "$@" "$image" >/dev/null
  PORT="$(docker port "$name" 8001/tcp | head -1 | sed 's/.*://')"
  wait_healthy
}

wait_healthy() {
  local i
  for i in $(seq 1 60); do
    if [[ "$(docker inspect -f '{{.State.Running}}' "$CID")" != true ]]; then
      docker logs "$CID" 2>&1 | tail -25 >&2
      fail "the server container exited instead of starting"; return 1
    fi
    if curl -fsS --max-time 3 "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then return 0; fi
    sleep 1
  done
  docker logs "$CID" 2>&1 | tail -25 >&2
  fail "the server did not answer /health within 60 seconds"; return 1
}

stop_box() { docker rm -f "$CID" >/dev/null; }

# http METHOD PATH [curl args...]  -> HTTP_STATUS, HTTP_BODY (file), HTTP_HEADERS (file)
http() {
  local method="$1" path="$2"; shift 2
  HTTP_BODY="$WORK/body"; HTTP_HEADERS="$WORK/headers"
  HTTP_STATUS="$(curl -sS --max-time 60 -o "$HTTP_BODY" -D "$HTTP_HEADERS" -w '%{http_code}' \
    -X "$method" "http://127.0.0.1:${PORT}${path}" "$@")"
}
admin() { local m="$1" p="$2"; shift 2; http "$m" "$p" -H "Authorization: Token ${TOKEN}" "$@"; }
json()  { printf '%s' "$1"; }

expect() {   # DESCRIPTION WANTED_STATUS_REGEX   (after an http call)
  if [[ "$HTTP_STATUS" =~ ^($2)$ ]]; then ok "$1 ($HTTP_STATUS)"; return 0; fi
  echo "    expected status $2, got $HTTP_STATUS: $(head -c 400 "$HTTP_BODY")" >&2
  fail "$1"
}

py_in() {   # IMAGE PYTHON_CODE [args]: run python as the service user on the current volumes, offline
  local image="$1" code="$2"; shift 2
  docker run --rm --network none --user dbbasic --entrypoint python \
    -v "${DATA_VOL}:/data/state" -v "${OBJ_VOL}:/data/objects" "$image" -c "$code" "$@"
}

starter_policy_and_code() {   # IMAGE: the one-click order, before the first start -> SETUP_CODE
  SETUP_CODE="$(py_in "$1" '
import os, object_setup, object_permission_store as s
base = os.environ["DBBASIC_DATA_DIR"]
code = object_setup.new_code()
path = object_setup.code_path(base)
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(object_setup.code_hash(code) + "\n", encoding="ascii")
s.replace_policy(s.starter_policy_payload(), base_dir=base)
print(code)')"
  [[ -n "$SETUP_CODE" ]]
}

one_click_apps() {   # the list and order scripts/one-click-install.sh installs on a fresh box
  awk '/for app in \(/{on=1} on{print} /\):/{if(on) exit}' "$ROOT/scripts/one-click-install.sh" \
    | grep -o '"app-[a-z0-9-]*"' | tr -d '"'
}

make_restore_point() {   # one backup, reused by every install (docs/single-vm-deployment.md)
  admin POST /admin/backups
  expect "took one backup for the installs" '200|201' || return 1
  BACKUP="$(grep -o '"id": *"[^"]*"' "$HTTP_BODY" | head -1 | sed 's/.*: *"\(.*\)"/\1/')"
  [[ -n "$BACKUP" ]] || { fail "no backup id in: $(head -c 300 "$HTTP_BODY")"; return 1; }
}

install_one() {   # PKG: 0 when the install answered ok
  admin POST "/packages/$1/install" -H 'Content-Type: application/json' \
    -d "{\"allow_replace\": true, \"restore_point\": \"${BACKUP}\"}"
  [[ "$HTTP_STATUS" =~ ^(200|201)$ ]] && grep -q '"status": "ok"' "$HTTP_BODY"
}

install_all() {   # install each named package, in the order given; assert each succeeds
  local pkg failed=() again=0
  for pkg in "$@"; do
    if install_one "$pkg"; then ok "installed $pkg"; else
      echo "    $pkg: HTTP $HTTP_STATUS $(head -c 300 "$HTTP_BODY")" >&2; failed+=("$pkg"); fi
  done
  (( ${#failed[@]} )) || return 0
  # Informational: would a second pass over the failures have worked? (It says whether the failure is an
  # ordering problem between packages or a package that cannot install at all.)
  for pkg in "${failed[@]}"; do install_one "$pkg" && again=$((again + 1)); done
  echo "    ${#failed[@]} install(s) failed in the first pass: ${failed[*]}" >&2
  echo "    a second pass over just those: ${again} of ${#failed[@]} then succeeded" >&2
  fail "${#failed[@]} of $# package installs failed"
}

make_collection() {   # NAME FIELD: a collection with one text field, made through the admin API
  admin PUT "/schemas/$1" -H 'Content-Type: application/json' \
    -d "{\"schema\": {\"title\": \"$1\", \"fields\": [{\"name\": \"$2\", \"type\": \"text\"}]}}"
  expect "created collection $1" '200|201'
}

# install_pass OUTFILE_OK OUTFILE_BAD PKG...: try each package once; names that installed go to OK, others to BAD
install_pass() {
  local ok_file="$1" bad_file="$2" pkg; shift 2
  : >"$ok_file"; : >"$bad_file"
  for pkg in "$@"; do
    admin POST "/packages/${pkg}/install" -H 'Content-Type: application/json' \
      -d "{\"allow_replace\": true, \"restore_point\": \"${BACKUP}\"}"
    if [[ "$HTTP_STATUS" =~ ^(200|201)$ ]] && grep -q '"status": "ok"' "$HTTP_BODY"; then
      echo "$pkg" >>"$ok_file"
    else
      echo "$pkg	$(head -c 160 "$HTTP_BODY" | tr '\n' ' ')" >>"$bad_file"
    fi
  done
}

# install_everything PKG...: the packages on a fresh box depend on each other, and a box that has only some of
# them installed cannot take the rest in directory order. Repeat the failed ones until a pass adds nothing.
# Sets INSTALLED (file of names) and NOT_INSTALLED (file of "name<TAB>reason").
install_everything() {
  local pending=("$@") before
  INSTALLED="$WORK/installed.list"; NOT_INSTALLED="$WORK/not_installed.list"
  : >"$INSTALLED"
  while :; do
    before=${#pending[@]}
    install_pass "$WORK/pass.ok" "$WORK/pass.bad" "${pending[@]}"
    cat "$WORK/pass.ok" >>"$INSTALLED"
    pending=(); while IFS=$'\t' read -r name _; do [[ -n "$name" ]] && pending+=("$name"); done <"$WORK/pass.bad"
    cp "$WORK/pass.bad" "$NOT_INSTALLED"
    (( ${#pending[@]} == 0 || ${#pending[@]} == before )) && break
  done
}

form_post() {   # PATH key=value...  -> like http, as a form
  local path="$1"; shift
  local args=()
  for kv in "$@"; do args+=(--data-urlencode "$kv"); done
  http POST "$path" "${args[@]}"
}

session_cookie() { grep -i '^set-cookie:' "$HTTP_HEADERS" | head -1 | sed 's/^[^:]*: *//; s/;.*//' | tr -d '\r'; }

# ---- stage: fresh ----------------------------------------------------------------------------

stage_fresh() {
  local tree="$WORK/current" image="${PREFIX}-current"
  export_tree "$tree"
  build_image "$image" "$tree"

  say "fresh A: empty data dir, real-box flags, no override env, admin token only"
  new_volumes freshA
  start_box freshA "$image"
  ok "became healthy on an empty data dir"
  make_collection gate_private title || return 1
  admin POST /collections/gate_private/records -H 'Content-Type: application/json' -d '{"id":"p1","title":"private"}'
  expect "admin token can write a record" '200|201' || return 1
  http GET /collections/gate_private/records
  expect "anonymous read of a private collection is denied" '401|403' || return 1
  http GET /identity/users
  expect "anonymous read of the user list is denied" '401|403' || return 1
  admin GET /collections/gate_private/records
  expect "admin token reads the private collection" 200 || return 1
  make_restore_point || return 1
  local apps; apps="$(one_click_apps)"
  [[ -n "$apps" ]] || { fail "could not read the app list from scripts/one-click-install.sh"; return 1; }
  # shellcheck disable=SC2086
  install_all $apps || return 1
  stop_box

  say "fresh B: the one-click order (starter policy saved first, setup code waiting)"
  new_volumes freshB
  starter_policy_and_code "$image"
  ok "starter policy and setup code written before the first start"
  start_box freshB "$image"
  ok "became healthy waiting for setup"
  http GET /health
  expect "/health answers" 200 || return 1
  grep -q '"waiting"' "$HTTP_BODY" || { fail "/health does not say setup is waiting: $(cat "$HTTP_BODY")"; return 1; }
  ok "/health says setup is waiting"
  http GET /setup -H 'Accept: text/html'
  expect "/setup answers" 200 || return 1
  local path
  for path in /objects/site_home /collections/contacts/records /identity/users /login; do
    http GET "$path"
    expect "before setup, anonymous $path is held back" 503 || return 1
  done
  make_collection contacts name || return 1
  admin POST /collections/contacts/records -H 'Content-Type: application/json' -d '{"id":"1","name":"Alice"}'
  expect "the admin token still works while waiting" '200|201' || return 1
  form_post /setup "code=${SETUP_CODE}" "email=owner@example.org" "password=${PASSWORD}"
  expect "setup completes with the code" '200|303' || return 1
  form_post /login "email=owner@example.org" "password=${PASSWORD}"
  expect "the owner signs in with the password" 303 || return 1
  local cookie; cookie="$(session_cookie)"
  [[ -n "$cookie" ]] || { fail "login set no session cookie"; return 1; }
  http GET /collections/contacts/records -H "Cookie: ${cookie}"
  expect "the signed-in owner reads the private record" 200 || return 1
  http GET /collections/contacts/records
  expect "anonymous still cannot read the private record" '401|403' || return 1
}

# ---- stage: upgrade --------------------------------------------------------------------------

skip() { printf '%s' "$1" >"$WORK/skip"; }

stage_upgrade() {
  local tag
  tag="$(cd "$ROOT" && git tag --sort=-version:refname 2>/dev/null | head -1 || true)"
  if [[ -z "$tag" ]]; then skip "no git tag to use as the previous release"; return 0; fi
  say "upgrade: previous release $tag -> current tree"
  local prev_tree="$WORK/prev" cur_tree="$WORK/current-up"
  mkdir -p "$prev_tree"
  ( cd "$ROOT" && git archive "$tag" ) | tar -xf - -C "$prev_tree"
  export_tree "$cur_tree"
  local prev_image="${PREFIX}-prev" cur_image="${PREFIX}-current-up"
  build_image "$prev_image" "$prev_tree"
  build_image "$cur_image" "$cur_tree"

  new_volumes upgrade
  local envx=(-e DBBASIC_ENABLE_SOURCE_WRITES=true)

  # Bootstrap the previous release. A failure here is the old release's own flow, not this tree.
  local rc=0 install_rc=0
  bootstrap_previous "$prev_image" "$tag" "${envx[@]}" || rc=$?
  if (( rc == 3 )); then
    skip "the previous release ($tag) could not complete the bootstrap flow on its own, so nothing was learned about the current tree (see the output above)"
    return 0
  fi
  (( rc == 0 )) || return 1
  docker rm -f "${PREFIX}-prev-box" >/dev/null 2>&1 || true

  start_box upgraded "$cur_image" "${envx[@]}"
  ok "the current image became healthy on the previous release's data"
  make_restore_point || return 1
  # the deploy procedure: reinstall every package. Each one that installed on the previous release must again.
  local pkgs; pkgs="$(sort "$WORK/prev_installed.list" | tr '\n' ' ')"
  # shellcheck disable=SC2086
  install_all $pkgs || install_rc=1   # keep going: the data checks below are worth having either way
  admin GET /collections/gate_notes/records
  expect "the old records are still there" 200 || return 1
  grep -q 'before-upgrade' "$HTTP_BODY" || { fail "the old record is missing: $(head -c 300 "$HTTP_BODY")"; return 1; }
  ok "the old record reads back"
  admin GET /objects/gate_hello
  expect "the old object still runs" 200 || return 1
  grep -q 'hello-before-upgrade' "$HTTP_BODY" || { fail "object output changed: $(head -c 300 "$HTTP_BODY")"; return 1; }
  ok "the old object returns what it did"
  form_post /login "email=upgrade@example.org" "password=${PASSWORD}"
  expect "the existing user still signs in with the old password" 303 || return 1
  local cookie; cookie="$(session_cookie)"
  http GET /collections/gate_notes/records -H "Cookie: ${cookie}"
  expect "the signed-in user reads the old record" 200 || return 1
  http GET /collections/gate_notes/records
  expect "anonymous is still denied" '401|403' || return 1
  return "$install_rc"
}

bootstrap_previous() {   # PREV_IMAGE TAG [env]: returns 3 when the OLD release itself cannot do the step
  local image="$1" tag="$2"; shift 2
  py_in "$image" '
import os, object_permission_store as s
s.replace_policy(s.starter_policy_payload(), base_dir=os.environ["DBBASIC_DATA_DIR"])' \
    || { echo "    previous release cannot save the starter policy" >&2; return 3; }
  start_box prev-box "$image" "$@" || return 3
  ok "previous release $tag became healthy"
  printf '%s\n' "$PASSWORD" | docker exec -i -u dbbasic "$CID" python object_identity_cli.py create-superuser \
    --user-id gateuser --email upgrade@example.org --password-stdin >/dev/null \
    || { echo "    previous release cannot create a user from the CLI" >&2; return 3; }
  ok "created a user with a password"
  make_restore_point || return 1
  # shellcheck disable=SC2046
  install_everything $(docker run --rm --network none --entrypoint ls "$image" /opt/dbbasic-object-server/packages)
  ok "installed $(wc -l <"$INSTALLED" | tr -d ' ') packages on the previous release"
  if [[ -s "$NOT_INSTALLED" ]]; then
    echo "    these did not install on the previous release either (not counted against the current tree):" >&2
    sed 's/^/      /' "$NOT_INSTALLED" >&2
  fi
  cp "$INSTALLED" "$WORK/prev_installed.list"; cp "$NOT_INSTALLED" "$WORK/prev_not_installed.list"
  make_collection gate_notes title || return 1
  admin POST /collections/gate_notes/records -H 'Content-Type: application/json' -d '{"id":"n1","title":"before-upgrade"}'
  expect "wrote a record" '200|201' || return 1
  admin POST /objects -H 'Content-Type: application/json' \
    -d '{"object_id":"gate_hello","code":"def GET(request):\n    return {\"say\": \"hello-before-upgrade\"}\n","author":"gate","message":"gate"}'
  expect "created an object" '200|201' || return 1
  http GET /objects/gate_hello -H "Authorization: Token ${TOKEN}"
  grep -q 'hello-before-upgrade' "$HTTP_BODY" || { echo "    the object does not run on the previous release" >&2; return 3; }
  ok "the object runs"
}

# ---- stage: node -----------------------------------------------------------------------------

stage_node() {
  local ctx="$WORK/node" image="${PREFIX}-node"
  export_tree "$ctx/src"
  cat >"$ctx/Dockerfile" <<'EOF'
FROM python:3.14-slim
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends nodejs >/dev/null \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip install --no-cache-dir -q "pytest>=7.4.0" "uvicorn>=0.30.0" "websockets>=12.0"
COPY src /src
WORKDIR /src
EOF
  build_image "$image" "$ctx"
  say "node: the node-marked tests, offline, with node $(docker run --rm --network none --entrypoint node "$image" --version)"
  local out="$WORK/node.log" status=0
  echo "container ${PREFIX}-node-run" >>"$REGISTRY"
  docker run --rm --network none --name "${PREFIX}-node-run" "$image" \
    python -m pytest -m "node and not conformance and not bench and not e2e" -rs -q -p no:cacheprovider \
    >"$out" 2>&1 || status=$?
  tail -15 "$out"
  (( status == 0 )) || { fail "the node tests failed (exit $status)"; return 1; }
  if grep -Eq '(^| )[0-9]+ skipped|^SKIPPED' "$out"; then fail "node tests were skipped inside a container that has node"; return 1; fi
  grep -Eq '[0-9]+ passed' "$out" || { fail "no node test ran"; return 1; }
  ok "$(grep -E '[0-9]+ passed' "$out" | tail -1)"
}

# ---- runner ----------------------------------------------------------------------------------

run_stage() {   # NAME
  local name="$1" start end rc=0 reason
  rm -f "$WORK/skip"
  start=$(date +%s)
  echo
  say "stage: $name"
  set +e
  ( set -e; "stage_${name}" )
  rc=$?
  set -e
  end=$(date +%s)
  if (( rc != 0 )); then RESULTS+=("FAIL     $name  ($((end - start))s)"); FAILED=1
  elif [[ -s "$WORK/skip" ]]; then reason="$(cat "$WORK/skip")"; RESULTS+=("skipped  $name: ${reason}  ($((end - start))s)")
  else RESULTS+=("pass     $name  ($((end - start))s)"); fi
}

main() {
  local which="${1:-all}" stages
  case "$which" in
    all) stages=(fresh upgrade node) ;;
    fresh|upgrade|node) stages=("$which") ;;
    -h|--help|help) sed -n 2,12p "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "usage: scripts/release_gate.sh [fresh|upgrade|node|all]" >&2; exit 2 ;;
  esac
  command -v docker >/dev/null || { echo "docker is required" >&2; exit 2; }
  docker info >/dev/null 2>&1 || { echo "the docker daemon is not reachable" >&2; exit 2; }
  local s
  for s in "${stages[@]}"; do
    run_stage "$s"
  done
  echo
  say "release gate summary"
  printf '    %s\n' "${RESULTS[@]}"
  if (( FAILED )); then echo "RELEASE GATE: FAILED" >&2; exit 1; fi
  echo "RELEASE GATE: passed"
}

main "$@"
