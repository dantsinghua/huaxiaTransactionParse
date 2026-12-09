#!/bin/sh
set -eu
umask 077
case "$2" in start|stop|status|check-config|check-source) ;; *) exit 2 ;; esac
bundle_dir=$(wslpath -u "$1")
cd "$bundle_dir"
test -r redroid.env || { echo "Configure redroid.env first." >&2; exit 2; }
sha256sum -c --quiet SHA256SUMS
bundle=huaxia-redroid-app.tar.gz
digest=$(sha256sum "$bundle")
digest=${digest%% *}
install_base=${XDG_DATA_HOME:-"$HOME/.local/share"}/huaxia-redroid-reader
mkdir -p "$install_base"
exec 9>"$install_base/install.lock"
flock -x 9
release=$install_base/$digest
app=$release/Huaxia-Qidian-Redroid-x86_64
if [ ! -f "$release/complete" ]; then
    mkdir -p "$release"
    tar -xzf "$bundle" -C "$release"
    (cd "$app" && sha256sum -c --quiet SHA256SUMS)
    : > "$release/complete"
fi
flock -u 9
exec 9>&-
export HUAXIA_ENV_FILE="$bundle_dir/redroid.env"
exec "$app/redroid-collector" "$2"
