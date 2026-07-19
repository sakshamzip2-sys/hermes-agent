#!/bin/sh
# Root-installed gateway launcher. Refuse to execute an unverified release tree.
set -eu
PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH
unset PYTHONPATH PYTHONHOME PYTHONSTARTUP PYTHONINSPECT PYTHONWARNINGS PYTHONBREAKPOINT
unset OPENSSL_CONF OPENSSL_MODULES LD_PRELOAD LD_LIBRARY_PATH BASH_ENV ENV CDPATH

release_root=/opt/opencomputer/hermes-releases
current_link=/opt/opencomputer/hermes-current
verifier=/opt/opencomputer/bin/eng_release_manifest.py
launcher=/opt/opencomputer/bin/launch-hermes-release.sh
unit=/etc/systemd/system/hermes-gateway.service.d/50-opencomputer-release.conf
public_key=/root/.hermes/release-manifest/public-key.pem
lazy_root=/var/lib/opencomputer/hermes-lazy-packages

release=$(/usr/bin/readlink -f "$current_link")
case "$release" in
  "$release_root"/*) ;;
  *)
    echo "launch-hermes-release: REFUSE: current release escaped release root" >&2
    exit 77
    ;;
esac

release_name=${release##*/}
case "$release_name" in
  ""|*[!A-Za-z0-9._-]*)
    echo "launch-hermes-release: REFUSE: unsafe release name" >&2
    exit 77
    ;;
esac

/usr/bin/python3 "$verifier" verify \
  --release "$release" \
  --manifest "$release/manifest.json" \
  --signature "$release/manifest.sig" \
  --public-key "$public_key" \
  --launcher "$launcher" \
  --verifier "$verifier" \
  --unit "$unit"

commit=$(
  /usr/bin/python3 - "$release/manifest.json" <<'PY'
import json
import sys
with open(sys.argv[1], "r", encoding="ascii") as handle:
    print(json.load(handle)["git_commit"])
PY
)
echo "launch-hermes-release: VERIFIED commit=$commit release=$release"

cd "$release"
export PYTHONDONTWRITEBYTECODE=1
export PYTHONNOUSERSITE=1
export HERMES_DISABLE_LAZY_INSTALLS=1
HERMES_LAZY_INSTALL_TARGET="$lazy_root/$release_name"
export HERMES_LAZY_INSTALL_TARGET
HERMES_LAZY_INSTALL_UV="$release/control/uv"
export HERMES_LAZY_INSTALL_UV
exec "$release/bin/python" -m hermes_cli.main gateway run
