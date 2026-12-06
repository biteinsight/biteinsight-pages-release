#!/usr/bin/env bash
set -euo pipefail
# Reviewed control code runs on the host. The private renderer has no network,
# credentials, Git metadata, host process access or writable controller files.
# Compare immutable objects before materializing any private path. Only the
# four structured menu/withdrawal data inputs may differ from the pinned tree.
python3 -I tools/data_policy.py --repo "$SOURCE_CHECKOUT" --candidate "$SOURCE_SHA" \
  --previous "$PREVIOUS_SOURCE_SHA" --tree "$SOURCE_TREE"
temp=$(mktemp -d "$RUNNER_TEMP/build.XXXXXXXX")
trap 'sudo rm -rf -- "$temp"' EXIT
mkdir "$temp/source" "$temp/out"
git -C "$SOURCE_CHECKOUT" archive "$SOURCE_SHA" | tar -x -C "$temp/source"
chmod -R a+rX "$temp/source"
sudo chown 65534:65534 "$temp/out"
nodeexe=$(realpath "$(command -v node)")
sudo /usr/bin/bwrap --unshare-all --new-session --die-with-parent --clearenv \
  --ro-bind /usr /usr --symlink usr/bin /bin --symlink usr/lib /lib --symlink usr/lib64 /lib64 \
  --ro-bind "$nodeexe" /runtime/node --setenv PATH /runtime:/usr/bin --setenv LANG C.UTF-8 \
  --setenv PYTHONDONTWRITEBYTECODE 1 --ro-bind "$temp/source" /source \
  --ro-bind "$PWD/tools" /control --bind "$temp/out" /out --tmpfs /tmp --dev /dev --proc /proc \
  --chdir /tmp --uid 65534 --gid 65534 --cap-drop ALL \
  /usr/bin/python3 -I /control/build.py --source /source --source-tree "$SOURCE_TREE" \
  --output /out/site --mode "$AD_STAGE" > /dev/null 2>&1 || { echo "Isolated build or validation failed"; exit 1; }
# No private-source programs run after the sandbox exits.
test -d "$temp/out/site"
test ! -L "$temp/out/site"
sudo mv "$temp/out/site" "$RUNNER_TEMP/validated-pages"
