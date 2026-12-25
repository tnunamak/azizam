#!/usr/bin/env bash

# Run pytest from an exact Git tree with no operator filesystem, environment,
# network, processes, IPC, terminal, or service manager access.
set -euo pipefail
[[ -n ${AZIZAM_PRIORITY_SET:-} ]] || exec "${BASH_SOURCE[0]%/*}/low-priority" "${BASH_SOURCE[0]}" "$@"

repo_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
source "$repo_root/scripts/lib/scratch.sh"
state_root="$HOME/.tmp"
lock_file="$repo_root/tests/requirements-hermetic.lock"
python_store="$state_root/azizam-hermetic-python"
python_abi=cpython-312
python_minor=3.12
python_version=3.12.13
platform=linux-x86_64
python_root="$python_store/cpython-$python_version-linux-x86_64-gnu"
created_cache_mount_dir=0
# uv's package cache. AZIZAM_HERMETIC_UV_CACHE names another one (an empty one proves the warm-up below).
uv_cache=${AZIZAM_HERMETIC_UV_CACHE:-$state_root/hermetic-uv-cache}
# uv with no operator environment or configuration: the same cache, home and PATH for every call.
uv_hermetic() {
  env -i HOME="$state_root/hermetic-uv-home" PATH="$(dirname "$(command -v uv)"):/usr/bin:/bin" UV_CACHE_DIR="$uv_cache" UV_NO_CONFIG=1 uv "$@"
}

# --junit-xml-out PATH: pytest writes JUnit XML inside the sandbox, which
# cannot write to the host; the runner copies it to PATH afterwards, also
# when tests fail. An existing PATH is refused, so a second run cannot
# replace the first run's report.
junit_out=
if [[ ${1:-} == "--junit-xml-out" ]]; then
  (($# >= 2)) || { echo "error: --junit-xml-out requires a path" >&2; exit 2; }
  junit_out=$2; shift 2
  [[ ! -e $junit_out ]] || { echo "error: --junit-xml-out $junit_out already exists" >&2; exit 2; }
fi
# --test-map-out DIR [-n N] [FILE...]: record which repository functions and files each test file uses
# (scripts/ci/testmap_record.py) and copy one shard per test file to the new directory DIR afterwards.
test_map_out=
if [[ ${1:-} == "--test-map-out" ]]; then
  (($# >= 2)) || { echo "error: --test-map-out requires a directory" >&2; exit 2; }
  test_map_out=$2; shift 2
  [[ ! -e $test_map_out ]] || { echo "error: --test-map-out $test_map_out already exists" >&2; exit 2; }
fi

for command in bwrap git ip sha256sum tar uv; do
  command -v "$command" >/dev/null 2>&1 || { echo "error: $command is required for hermetic pytest" >&2; exit 127; }
done
for file in "$lock_file" "$repo_root/tests/requirements-hermetic.in" "$repo_root/requirements.txt" "$repo_root/tests/fixtures/config_homes/deployment_startup.yml"; do
  [[ -f $file ]] || { echo "error: required hermetic test input is missing: $file" >&2; exit 127; }
done
"$repo_root/scripts/hermetic_source_preflight.sh" "$repo_root" "$lock_file" "$repo_root/requirements.txt" "$repo_root/tests/requirements-hermetic.in"

if [[ ! -x $python_root/bin/python3.12 ]]; then
  echo "hermetic pytest: reinstalling Python $python_version in $python_store" >&2
  uv_hermetic python install "$python_version" --install-dir "$python_store"
fi
if [[ $("$python_root/bin/python3.12" --version) != "Python $python_version" ]]; then
  echo "error: hermetic pytest requires Python $python_version at $python_root/bin/python3.12" >&2
  exit 1
fi
# tmp-reaper (and the low-disk guard, which runs it with a 1-day age) deletes any ~/.tmp folder whose newest
# file is old. An installed Python keeps its archive dates, so a run marks both stores as used before it starts.
touch "$python_store/.last-used"
[[ ! -d $uv_cache ]] || touch "$uv_cache/.last-used"

lock_sha256=$(sha256sum "$lock_file" | awk '{print $1}')
manifest_sha256=$(sha256sum "$repo_root/requirements.txt" | awk '{print $1}')
input_sha256=$(sha256sum "$repo_root/tests/requirements-hermetic.in" | awk '{print $1}')
checkout_head=$(git -C "$repo_root" rev-parse HEAD)

mkdir -p -- "$state_root"
# Name each allocation after this runner (pid + start time) so a later run can
# sweep what a SIGKILLed one left: an EXIT trap does not run on SIGKILL.
read -r -a own_stat < <(sed 's/^.*) //' "/proc/$$/stat")  # start time is field 20 after "(comm)"
owner_tag="$$-${own_stat[19]}"
"$repo_root/scripts/sweep-stale-pytest-tmpfs.sh" "$state_root" 2>/dev/null || true
state_dir=$(mktemp -d "$state_root/azizam-pytest.$owner_tag.XXXXXXXX")
scratch_reap_on_death "$state_dir"
tmpfs_tmp=
tmpfs_fallback=
venv_build=
bwrap_pid=
cleanup() {
  trap '' HUP INT TERM
  # bwrap runs in the background (below), so a signal reaches this trap at once and not after the tests end.
  if [[ -n $bwrap_pid ]]; then
    kill -TERM -- "$bwrap_pid" 2>/dev/null || true
    for _ in $(seq 1 50); do kill -0 -- "$bwrap_pid" 2>/dev/null || break; sleep 0.1; done
    kill -KILL -- "$bwrap_pid" 2>/dev/null || true
    wait "$bwrap_pid" 2>/dev/null || true
  fi
  rm -rf -- "$state_dir" ${tmpfs_tmp:+"$tmpfs_tmp"} ${venv_build:+"$venv_build"}
  if ((created_cache_mount_dir)); then rmdir -- "$repo_root/cache"; fi
}
trap cleanup EXIT
scratch_on_signal
checkout_root="$state_dir/checkout"
mkdir -p -- "$checkout_root"
git -C "$repo_root" archive --format=tar HEAD | tar -x -C "$checkout_root"
mkdir -- "$checkout_root/venv" "$checkout_root/cache"
# The startup file of the run: the startup keys of a deployment (the suite seeds its sections into the run's admin.db).
cp -- "$checkout_root/tests/fixtures/config_homes/deployment_startup.yml" "$state_dir/proxy_config.yml"
# The test venv is built once per key and shared: it is bound read-only at /venv, so no run can change it, and the lock
# installs with --require-hashes, so one key always holds the same files. The key is the lock, the interpreter and uv.
# A run builds into a private directory next to the cache and publishes it with one rename, the marker written last; an
# entry without the marker is never used. A run that loses the publish race discards its copy.
venv_store="$state_root/azizam-hermetic-venvs"
venv_marker=.azizam-venv-complete
venv_key=$(printf '%s\n' "$lock_sha256" "$python_root/bin/python3.12" "$python_version" "$(uv_hermetic --version)" | sha256sum | cut -c1-32)
test_env="$venv_store/$venv_key"
venv_build=
if [[ ! -f $test_env/$venv_marker ]]; then
  mkdir -p -- "$venv_store"
  "$repo_root/scripts/sweep-stale-pytest-tmpfs.sh" "$venv_store" 2>/dev/null || true
  venv_build=$(mktemp -d "$venv_store/azizam-pytest.$owner_tag.XXXXXXXX")
  scratch_reap_on_death "$venv_build"
  build_env="$venv_build/venv"
  uv_hermetic venv --no-project --no-managed-python --no-python-downloads --python "$python_root/bin/python3.12" "$build_env" >/dev/null
  sync_offline() {
    uv_hermetic pip sync --offline --no-build --strict --require-hashes --link-mode copy --python "$build_env/bin/python" "$lock_file" >/dev/null 2>"$state_dir/uv-sync.err"
  }
  sync_status=0
  sync_offline || sync_status=$?
  if ((sync_status)); then
    # Each uv version reads its own cache layout, so a uv upgrade leaves a full cache cold. Fill the
    # cache once online from the same lock: --require-hashes accepts only the pinned files and
    # --no-build only wheels. The throwaway env is discarded; the test env still installs offline.
    if ! grep -q 'in the cache' "$state_dir/uv-sync.err"; then cat "$state_dir/uv-sync.err" >&2; exit "$sync_status"; fi
    echo "hermetic pytest: warming the uv cache online: $(uv_hermetic --version) has no cached copy of the lock" >&2
    uv_hermetic venv --no-project --no-managed-python --no-python-downloads --python "$python_root/bin/python3.12" "$state_dir/warm-venv" >/dev/null
    uv_hermetic pip sync --no-build --strict --require-hashes --link-mode copy --python "$state_dir/warm-venv/bin/python" "$lock_file" >/dev/null
    sync_offline || { sync_status=$?; cat "$state_dir/uv-sync.err" >&2; exit "$sync_status"; }
  fi
  find "$build_env" -type f -name '*.pth' -delete
  : > "$build_env/$venv_marker"
  if [[ -e $test_env && ! -f $test_env/$venv_marker ]]; then
    # A half-removed entry (no marker) is set aside and rebuilt; a concurrent run may have set it aside first.
    mv -T -- "$test_env" "$venv_build/stale" 2>/dev/null || true
  fi
  if mv -T -- "$build_env" "$test_env" 2>/dev/null; then
    echo "hermetic pytest: built the test venv $venv_key" >&2
    # Another key's entry that no run has used for 2 days belongs to an old lock, interpreter or uv: remove it.
    for old_env in "$venv_store"/*/; do
      old_env=${old_env%/}
      [[ ${old_env##*/} =~ ^[0-9a-f]{32}$ && ${old_env##*/} != "$venv_key" && -O $old_env && ! -L $old_env ]] || continue
      age_file=$old_env/.last-used; [[ -e $age_file ]] || age_file=$old_env
      [[ -n $(find "$age_file" -maxdepth 0 -mmin +2880 2>/dev/null) ]] && rm -rf -- "$old_env"
    done
  elif [[ ! -f $test_env/$venv_marker ]]; then
    echo "error: could not publish the test venv at $test_env" >&2; exit 1
  fi  # else a concurrent run published the same key first; this copy goes with $venv_build
  rm -rf -- "$venv_build"; venv_build=
fi
# tmp-reaper judges a folder by its newest file, and installed files keep their archive dates.
touch "$test_env/.last-used"
mkdir -p -- "$state_dir"/{tmp,cache,pycache,home,disk}

# pytest's TMPDIR (tmp_path, fixture databases) is RAM: a SQLite commit on the
# host disk costs ~71 ms of fsync, which made the tier 7x slower. Tests that need
# real-disk semantics take the host_disk_dir fixture, bound from $state_dir/disk.
# If tmpfs is missing or too small the run keeps TMPDIR on disk and says so.
tmpfs_root=${AZIZAM_PYTEST_TMPFS_ROOT:-/dev/shm}
tmpfs_min_kib=${AZIZAM_PYTEST_TMPFS_MIN_KIB:-4194304}
# A SIGKILLed runner leaves its allocation behind (no trap runs), so sweep dead owners first, before measuring free space.
"$repo_root/scripts/sweep-stale-pytest-tmpfs.sh" "$tmpfs_root" 2>/dev/null || true
tmpfs_free_kib=$(df --output=avail -k -- "$tmpfs_root" 2>/dev/null | tail -n 1 | tr -d ' ' || true)
if [[ $(stat -f -c %T -- "$tmpfs_root" 2>/dev/null || true) == tmpfs && ${tmpfs_free_kib:-0} -ge $tmpfs_min_kib ]] \
   && tmpfs_tmp=$(mktemp -d "$tmpfs_root/azizam-pytest.$owner_tag.XXXXXXXX" 2>/dev/null); then
  scratch_reap_on_death "$tmpfs_tmp"
  tmpfs_source=$tmpfs_tmp
  echo "pytest TMPDIR: tmpfs ($tmpfs_source)" >&2
else
  tmpfs_tmp=
  tmpfs_fallback=1
  tmpfs_source=$state_dir/tmp
  echo "pytest TMPDIR: host disk (no tmpfs with ${tmpfs_min_kib} KiB free at $tmpfs_root); the tier will be slow" >&2
fi

host_runner_pid=$$
host_pid_namespace=$(readlink /proc/self/ns/pid)
host_ipc_namespace=$(readlink /proc/self/ns/ipc)
forbidden_production_path="$(dirname -- "$repo_root")/azizam"
python_bin="/venv/bin/python"

declare -a bwrap_args=(
  --die-with-parent --new-session --unshare-user --uid 0 --gid 0
  --disable-userns --assert-userns-disabled --unshare-net --unshare-pid --unshare-ipc
  --clearenv --tmpfs / --proc /proc --dev /dev
  --dir /usr --dir /etc --dir /home --dir /var --dir /run --dir /run/user --dir /run/user/0
  --symlink usr/bin /bin --symlink usr/sbin /sbin --symlink usr/lib /lib --symlink usr/lib64 /lib64 --symlink /run /var/run
  --setenv HOME /home/test --setenv PATH /usr/bin:/bin --setenv LANG C.UTF-8
  --setenv TMPDIR "$state_dir/tmp" --setenv TMP "$state_dir/tmp" --setenv TEMP "$state_dir/tmp"
  --setenv XDG_CACHE_HOME "$state_dir/cache" --setenv XDG_CONFIG_HOME "$state_dir/home/.config" --setenv XDG_RUNTIME_DIR /run/user/0
  --setenv PYTHONNOUSERSITE 1 --setenv PYTHONDONTWRITEBYTECODE 1 --setenv PYTHONPYCACHEPREFIX "$state_dir/pycache" --setenv PYTEST_DISABLE_PLUGIN_AUTOLOAD 1
  --setenv HERMETIC_TEST_STATE_DIR "$state_dir" --setenv HERMETIC_HOST_DISK_DIR "$state_dir/disk" --setenv HERMETIC_TMPDIR_ON_DISK "$tmpfs_fallback" --setenv AZIZAM_CONFIG_PATH "$state_dir/proxy_config.yml"
  --setenv HERMETIC_ADMIN_DB "$state_dir/admin.db"
  --setenv HYPOTHESIS_PROFILE "${HYPOTHESIS_PROFILE:-gate}"
  --setenv HERMETIC_TEST_NAMESPACE 1 --setenv HERMETIC_STATE_DIR "$state_dir"
  --setenv HERMETIC_FORBIDDEN_PRODUCTION_PATH "$forbidden_production_path"
  --setenv HERMETIC_HOST_RUNNER_PID "$host_runner_pid"
  --setenv HERMETIC_HOST_PID_NAMESPACE "$host_pid_namespace" --setenv HERMETIC_HOST_IPC_NAMESPACE "$host_ipc_namespace"
  --setenv HERMETIC_TEST_ENV_ROOT /venv --setenv HERMETIC_REPO_ROOT "$checkout_root"
  --setenv HERMETIC_PYTHON_ROOT "$python_root"
)

declare -A sandbox_dirs=(['/usr']=1 ['/etc']=1 ['/home']=1 ['/var']=1 ['/run']=1 ['/run/user']=1 ['/run/user/0']=1)
add_parent_dirs() {
  local target=$1 parent= parents=()
  parent=$(dirname -- "$target")
  while [[ $parent != / ]]; do parents+=("$parent"); parent=$(dirname -- "$parent"); done
  for ((index=${#parents[@]} - 1; index >= 0; index--)); do
    parent=${parents[index]}
    if [[ ! ${sandbox_dirs[$parent]+present} ]]; then bwrap_args+=(--dir "$parent"); sandbox_dirs[$parent]=1; fi
  done
}
add_read_only_bind() {
  local source=$1 target=$2
  [[ -e $source ]] || return 0
  add_parent_dirs "$target"
  bwrap_args+=(--ro-bind "$source" "$target")
}
for system_path in /usr/bin /usr/sbin /usr/lib /usr/lib64 /usr/libexec /usr/share/terminfo /usr/share/zoneinfo; do add_read_only_bind "$system_path" "$system_path"; done
for config_path in /etc/ld.so.cache /etc/ld.so.conf /etc/ld.so.conf.d /etc/passwd /etc/group /etc/nsswitch.conf /etc/hosts /etc/localtime /etc/mime.types /etc/os-release /etc/debian_version /etc/ssl /etc/ca-certificates /etc/ca-certificates.conf; do add_read_only_bind "$config_path" "$config_path"; done
add_read_only_bind "$python_root" "$python_root"
add_parent_dirs "$state_dir"
for writable in cache pycache home disk; do
  bwrap_args+=(--bind "$state_dir/$writable" "$state_dir/$writable")
done
bwrap_args+=(--bind "$tmpfs_source" "$state_dir/tmp")
bwrap_args+=(--ro-bind "$state_dir/proxy_config.yml" "$state_dir/proxy_config.yml")
add_read_only_bind "$checkout_root" "$checkout_root"
if [[ -n $test_map_out ]]; then
  # A hard-linked copy of the venv in which every Python process loads the recorder; the shared venv stays as it is.
  cp -al -- "$test_env" "$state_dir/recording-venv"
  mkdir -- "$tmpfs_source/test-map-records"
  { printf 'ROOT, OUT = "%s", "%s"\n' "$checkout_root" "$state_dir/tmp/test-map-records"; cat -- "$checkout_root/scripts/ci/testmap_hook.py"; } \
    > "$state_dir/recording-venv/lib/python$python_minor/site-packages/sitecustomize.py"
  test_env="$state_dir/recording-venv"
fi
add_read_only_bind "$test_env" /venv
bwrap_args+=(--bind "$state_dir/cache" "$checkout_root/cache")

namespace_command='if ! ip -o link show dev lo | grep -q "UP"; then echo "error: namespace has no loopback" >&2; exit 1; fi
if [[ $(ip -o link show | wc -l) -ne 1 ]] || tail -n +2 /proc/net/route | grep -q .; then echo "error: namespace exposes host interfaces or routes" >&2; exit 1; fi
read -r _ _ _ _ _ _ tty_number _ < /proc/self/stat
if [[ $tty_number != 0 ]] || ( : </dev/tty ) 2>/dev/null; then echo "error: sandbox retained a controlling terminal" >&2; exit 1; fi
if [[ -e "/proc/$HERMETIC_HOST_RUNNER_PID" ]] || [[ $(readlink /proc/1/ns/pid) == "$HERMETIC_HOST_PID_NAMESPACE" ]] || [[ $(readlink /proc/1/ns/ipc) == "$HERMETIC_HOST_IPC_NAMESPACE" ]]; then echo "error: sandbox exposes host process or IPC state" >&2; exit 1; fi
if [[ -e "$HERMETIC_FORBIDDEN_PRODUCTION_PATH" ]] || [[ -e /run/docker.sock ]] || [[ -e /var/run/docker.sock ]]; then echo "error: sandbox exposes forbidden production or Unix-socket path" >&2; exit 1; fi
exec "$@"'

if [[ -n $junit_out ]]; then set -- --junitxml="$state_dir/tmp/junit.xml" "$@"; fi
if [[ -n $test_map_out ]]; then
  # Every test file runs in a process of its own: the arguments are `[-n N] [FILE...]`, not pytest's.
  bwrap_args+=(--setenv TEST_MAP_DIR "$state_dir/tmp/test-map" --setenv TEST_MAP_RECORDS "$state_dir/tmp/test-map-records")
  test_command=(/bin/bash -c '"$0" scripts/hermetic_prewarm.py 4; exec "$0" scripts/ci/testmap_record.py run "$@"' "$python_bin" "$@")
elif [[ ${1:-} == "--python-script" ]]; then
  # Test tooling that drives pytest itself (scripts/mutate) runs as one
  # repo-relative Python file inside the same namespace.
  (($# >= 2)) && [[ $2 == scripts/*.py && -f $checkout_root/$2 ]] || { echo "error: --python-script needs a scripts/*.py file" >&2; exit 2; }
  shift
  test_command=("$python_bin" "$@")
elif [[ ${1:-} == "--check" ]]; then
  shift; (($# == 0)) || { echo "error: --check does not accept pytest arguments" >&2; exit 2; }
  test_command=("$python_bin" -S -c 'import os, sys; assert sys.executable; assert not os.environ.get("OPENAI_API_KEY"); assert not os.environ.get("AZIZAM_ADMIN_DB")')
else
  # Host protection (2026-10-21, load 66 on 24 cores): cap xdist workers at min(8, nproc/3), halved when
  # the 1-minute load exceeds nproc, and allow one full-suite run at a time across every checkout.
  requested=; expect_n=0
  for argument in "$@"; do
    if ((expect_n)); then requested=$argument; expect_n=0; continue; fi
    case $argument in -n|--numprocesses) expect_n=1 ;; -n[0-9]*) requested=${argument#-n} ;; --numprocesses=*) requested=${argument#--numprocesses=} ;; esac
  done
  # A test that hangs prints where every thread waits. The slowest honest test takes 2 minutes. With workers, its worker
  # also ends, so the run names the test and goes on; one lock-up held a whole run until its 25-minute limit and named
  # nothing. Without workers that exit would end pytest itself, before its report, so there it only prints.
  hang_limit=(-o faulthandler_timeout=420)
  [[ $requested =~ ^[1-9][0-9]*$ ]] && hang_limit+=(-o faulthandler_exit_on_timeout=true)
  # Plugin autoload is off, so load pytest-xdist explicitly; `-n N` opts in.
  test_command=("$python_bin" -m pytest -p no:cacheprovider -p xdist "${hang_limit[@]}" "$@")
  # A full xdist run (`-n N`, no path argument) first compiles the suite once in N parallel
  # slices (scripts/hermetic_prewarm.py) so the workers do not each rewrite every test module.
  # AZIZAM_PYTEST_PREWARM=0 turns it off.
  workers=
  for argument in "$@"; do
    if [[ $workers == next ]]; then workers=$argument; continue; fi
    case $argument in
      -n|--numprocesses) workers=next ;;
      -n[0-9]*) workers=${argument#-n} ;;
      --numprocesses=*) workers=${argument#--numprocesses=} ;;
      -*) ;;
      *) [[ -e $checkout_root/${argument%%::*} ]] && workers=skip ;;
    esac
  done
  if [[ $requested =~ ^[0-9]+$ ]]; then
    cores=$(nproc); cap=$(( cores / 3 )); ((cap > 8)) && cap=8; ((cap < 1)) && cap=1
    load1=$(cut -d' ' -f1 /proc/loadavg); load1=${load1%%.*}
    ((load1 > cores)) && cap=$(( cap / 2 > 1 ? cap / 2 : 1 ))
    [[ ${GITHUB_ACTIONS:-} != true ]] || cap=$cores  # a machine of its own: nobody to protect
    if ((requested > cap)); then
      echo "run-hermetic-pytest: capping xdist workers $requested -> $cap (nproc $cores, load1 $load1)" >&2
      capped=(); expect_value=0
      for argument in "$@"; do
        if ((expect_value)); then capped+=("$cap"); expect_value=0; continue; fi
        case $argument in
          -n|--numprocesses) capped+=("$argument"); expect_value=1 ;;
          -n[0-9]*) capped+=("-n$cap") ;;
          --numprocesses=*) capped+=("--numprocesses=$cap") ;;
          *) capped+=("$argument") ;;
        esac
      done
      set -- "${capped[@]}"; [[ $workers =~ ^[0-9]+$ ]] && workers=$cap
      test_command=("$python_bin" -m pytest -p no:cacheprovider -p xdist "${hang_limit[@]}" "$@")
    fi
  fi
  full_run=1
  for argument in "$@"; do
    case $argument in --collect-only|--co) full_run=0 ;; -*) ;; *) [[ -e $checkout_root/${argument%%::*} ]] && full_run=0 ;; esac
  done
  if ((full_run)); then
    exec {full_lock_fd}>"$state_root/azizam-hermetic-full-suite.lock"
    if ! flock -n "$full_lock_fd"; then
      echo "run-hermetic-pytest: another full-suite run is in progress; waiting for it to finish" >&2
      flock "$full_lock_fd"
    fi
  fi
  if [[ ${AZIZAM_PYTEST_PREWARM:-1} != 0 && $workers =~ ^[0-9]+$ ]] && ((workers >= 1)); then
    bwrap_args+=(--setenv HERMETIC_PREWARM_SLICES "$workers")
    test_command=(/bin/bash -c '"$0" scripts/hermetic_prewarm.py "$HERMETIC_PREWARM_SLICES"; exec "$@"' "$python_bin" "${test_command[@]}")
  fi
fi
rc=0
bwrap "${bwrap_args[@]}" --chdir "$checkout_root" -- /bin/bash -ceu "$namespace_command" bash "${test_command[@]}" <&0 &
bwrap_pid=$!
wait "$bwrap_pid" || rc=$?
bwrap_pid=
if [[ -n $junit_out ]]; then
  if [[ -e $junit_out ]]; then
    echo "error: $junit_out appeared during the run; not replacing it" >&2; ((rc)) || rc=1
  elif ! cp -- "${tmpfs_tmp:-$state_dir/tmp}/junit.xml" "$junit_out"; then
    echo "error: no JUnit XML copied to $junit_out" >&2; ((rc)) || rc=1
  fi
fi
if [[ -n $test_map_out ]]; then
  if ! mkdir -- "$test_map_out" || ! cp -- "${tmpfs_tmp:-$state_dir/tmp}"/test-map/shard-*.json "$test_map_out"/; then
    echo "error: no test map shards copied to $test_map_out" >&2; ((rc)) || rc=1
  fi
fi
exit "$rc"
