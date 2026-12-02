#!/bin/sh
# 容器入口：先把 mDNS 的底座拉起来，再交给应用。
#
# shairport-sync 的 AirPlay 广播走 avahi（通过 D-Bus），而 python:slim 这种
# 精简镜像里两样都没有。没有它们，shairport 能启动但设备不会出现在手机上。
#
# 用 host 网络时容器与宿主共用 5353；如果宿主自己已经跑了 avahi，
# 这里的启动会失败 —— 不影响已有广播，所以只记一行日志，不阻断启动。
set -e

if [ "${MIAIR_MDNS:-1}" = "1" ] && command -v avahi-daemon >/dev/null 2>&1; then
    mkdir -p /run/dbus
    if [ ! -S /run/dbus/system_bus_socket ]; then
        dbus-daemon --system --fork 2>/dev/null || echo "[entrypoint] dbus-daemon 未启动（可能已在运行）"
    fi
    if ! avahi-daemon --no-chroot --daemonize 2>/dev/null; then
        echo "[entrypoint] avahi-daemon 未启动（宿主可能已有 mDNS 服务），继续"
    else
        echo "[entrypoint] avahi-daemon 已启动"
    fi
fi

exec "$@"
