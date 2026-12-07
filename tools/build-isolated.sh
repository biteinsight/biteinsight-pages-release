#!/usr/bin/env bash
set -euo pipefail

case "${1:-}" in
  --probe) mode=probe ;;
  '') mode=build ;;
  *) exit 2 ;;
esac

test -x /usr/bin/bwrap || { echo "Hosted runner is missing /usr/bin/bwrap"; exit 1; }
# Stage in a private directory below a searchable system parent. The host
# root mapped into the sandbox cannot traverse runner-owned mode-0700 paths.
temp=$(mktemp -d /tmp/biteinsight-build.XXXXXXXX)
trap 'sudo rm -rf -- "$temp"' EXIT
mkdir -m 0755 "$temp/source" "$temp/control"
install -m 0644 tools/{build,data_policy}.py "$temp/control/"
install -m 0755 "$(command -v node)" "$temp/node"
# In the new user namespace bwrap maps its caller (host root via sudo)
# to UID/GID 65534. Only this private output directory is writable.
sudo install -d -m 0755 -o root -g root "$temp/out"

if [[ $mode == build ]]; then
  # Compare immutable objects before materializing any private path.
  python3 -I tools/data_policy.py --repo "$SOURCE_CHECKOUT" --candidate "$SOURCE_SHA" \
    --previous "$PREVIOUS_SOURCE_SHA" --tree "$SOURCE_TREE"
  git -C "$SOURCE_CHECKOUT" archive "$SOURCE_SHA" | tar -x -C "$temp/source"
  chmod -R a+rX "$temp/source"
fi
# Transfer the 0700 directory to bwrap's host identity before it resolves
# bind sources. The sandbox itself sees only the explicit mounts below.
sudo chown root:root "$temp"
sandbox=(sudo /usr/bin/bwrap --unshare-all --unshare-user --new-session --die-with-parent --clearenv
  --ro-bind /usr /usr --symlink usr/bin /bin --symlink usr/lib /lib --symlink usr/lib64 /lib64
  --ro-bind "$temp/node" /runtime/node --setenv PATH /runtime:/usr/bin --setenv LANG C.UTF-8
  --setenv PYTHONDONTWRITEBYTECODE 1 --ro-bind "$temp/source" /source
  --ro-bind "$temp/control" /control --bind "$temp/out" /out --perms 1777 --tmpfs /tmp
  --dir /dev --dev-bind /dev/null /dev/null --dev-bind /dev/urandom /dev/urandom --proc /proc
  --chdir /tmp --uid 65534 --gid 65534 --cap-drop ALL)

if [[ $mode == probe ]]; then
  # No private checkout or credentials. Exercise the actual launch, mounts,
  # output ownership and runtimes, so setup errors are safe to show here.
  "${sandbox[@]}" /usr/bin/python3 -I -c '
import os, subprocess, tempfile
from pathlib import Path
assert os.getuid() == os.getgid() == 65534
assert os.statvfs("/source").f_flag & os.ST_RDONLY
assert os.statvfs("/control").f_flag & os.ST_RDONLY
with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
    Path(tmp, "fixture").write_text("ok")
Path("/out/probe").write_text("ok")
subprocess.run(["node", "--version"], check=True)
'
  test "$(sudo cat "$temp/out/probe")" = ok
  exit
fi

"${sandbox[@]}" /usr/bin/python3 -I /control/build.py --source /source --source-tree "$SOURCE_TREE" \
  --output /out/site --mode "$AD_STAGE" > /dev/null 2>&1 || { echo "Isolated build or validation failed"; exit 1; }
# No private-source programs run after the sandbox exits.
sudo test -d "$temp/out/site"
sudo test ! -L "$temp/out/site"
sudo mv "$temp/out/site" "$RUNNER_TEMP/validated-pages"
