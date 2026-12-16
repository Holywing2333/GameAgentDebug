#!/bin/sh
# Runs as mapped root inside a fresh user, network, mount and PID namespace.
set -eu
root=$1
project=$2
engine=$3
driver=$4
spec=$5
fps=$6

mount -t tmpfs -o size=1G,nosuid,nodev tmpfs "$root"
mkdir -p "$root"/usr "$root"/etc "$root"/dev "$root"/proc "$root"/tmp "$root"/candidate
chmod 1777 "$root/tmp"

bind_readonly() {
    mount --bind "$1" "$2"
    mount -o remount,bind,ro,nosuid "$2"
}

# Bind runtime directories individually. WSL locks nested driver and module
# mounts under /usr/lib, which prevents a nonrecursive bind of /usr.
for dir in /usr/bin /usr/lib64 /usr/lib/x86_64-linux-gnu /usr/lib/aarch64-linux-gnu /usr/share/fonts /usr/share/fontconfig; do
    if [ -d "$dir" ]; then
        mkdir -p "$root$dir"
        bind_readonly "$dir" "$root$dir"
    fi
done
for dir in bin sbin lib lib64; do
    if [ -L "/$dir" ]; then
        ln -s "$(readlink "/$dir")" "$root/$dir"
    elif [ -d "/$dir" ]; then
        mkdir "$root/$dir"
        bind_readonly "/$dir" "$root/$dir"
    fi
done
for dir in fonts alternatives; do
    if [ -d "/etc/$dir" ]; then
        mkdir "$root/etc/$dir"
        bind_readonly "/etc/$dir" "$root/etc/$dir"
    fi
done
for dev in null zero random urandom; do
    touch "$root/dev/$dev"
    mount --bind "/dev/$dev" "$root/dev/$dev"
done
mount -t proc -o nosuid,nodev,noexec proc "$root/proc"
bind_readonly "$project" "$root/candidate"
touch "$root/godot" "$root/probe.gd" "$root/spec.json"
bind_readonly "$engine" "$root/godot"
bind_readonly "$driver" "$root/probe.gd"
bind_readonly "$spec" "$root/spec.json"
ulimit -c 0
ulimit -t 120
# All infrastructure and source paths are already mounted. Drop capabilities
# before loading any game code. Only the tmpfs copy receives import output.
exec chroot "$root" /usr/bin/setpriv --no-new-privs --bounding-set=-all --inh-caps=-all --ambient-caps=-all \
    /usr/bin/env -i PATH=/usr/bin:/bin HOME=/tmp LANG=C.UTF-8 /bin/sh -eu -c '
    mkdir /tmp/project
    cp -R /candidate/. /tmp/project/
    chmod -R u+w /tmp/project
    cd /tmp/project
    /godot --headless --path . --import
    exec /godot --headless --fixed-fps "$1" --path . --script /probe.gd -- /spec.json
' replay "$fps"
