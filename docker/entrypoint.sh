#!/bin/sh
# 容器入口：先把 mDNS 的底座拉起来，再交给应用。
#
# shairport-sync 的 AirPlay 广播走 avahi（通过 D-Bus），而 python:slim 这种
# 精简镜像里两样都没有。没有它们，shairport 会在启动后立刻退出（日志里只剩
# 一行「输出已结束」），手机上也搜不到设备。
#
# 用 host 网络时容器与宿主共用 5353；如果宿主自己已经跑了 avahi，
# 这里的启动会失败 —— 不影响已有广播，所以只记日志，不阻断启动。
# 失败时把真正的原因打出来，别再让人猜。
set -e

if [ "${MIAIR_MDNS:-1}" = "1" ] && command -v avahi-daemon >/dev/null 2>&1; then
    mkdir -p /run/dbus /run/avahi-daemon
    # 精简镜像里常常没有 machine-id，dbus-daemon 会直接拒绝启动（然后 avahi 连不上，
    # shairport 起来就退），补一个随机值即可，容器每次重建都换没关系。
    if [ ! -s /etc/machine-id ] && [ ! -s /var/lib/dbus/machine-id ]; then
        mkdir -p /var/lib/dbus
        dbus-uuidgen > /var/lib/dbus/machine-id 2>/dev/null \
            || echo "[entrypoint] 生成 machine-id 失败，dbus 可能起不来"
    fi
    if [ ! -S /run/dbus/system_bus_socket ]; then
        if ! dbus-daemon --system --fork 2>/tmp/dbus.err; then
            echo "[entrypoint] dbus-daemon 启动失败：$(head -n 2 /tmp/dbus.err 2>/dev/null | tr '\n' ' ')"
        fi
    fi

    if avahi-daemon --check >/dev/null 2>&1; then
        echo "[entrypoint] avahi-daemon 已在运行"
    else
        # 注意：--daemonize 模式下报错进 syslog，stderr 是空的，查不到原因。
        # 这里用前台模式丢后台跑，失败原因会原样落进 /tmp/avahi.log。
        avahi-daemon --no-chroot >/tmp/avahi.log 2>&1 &
        sleep 1
        if avahi-daemon --check >/dev/null 2>&1; then
            echo "[entrypoint] avahi-daemon 已启动"
        else
            echo "[entrypoint] avahi-daemon 启动失败，原因："
            sed 's/^/[entrypoint]   /' /tmp/avahi.log 2>/dev/null | head -n 6
            echo "[entrypoint] 没有它 shairport-sync 会在启动后立刻退出，AirPlay 在手机上搜不到。"
            echo "[entrypoint] 对号入座："
            echo "[entrypoint]   · Address already in use → 宿主已有 avahi 占 5353：挂 /run/dbus 用宿主的，"
            echo "[entrypoint]     或 BUILD_SHAIRPORT=1 重建镜像（内置 mDNS，完全不需要 avahi）"
            echo "[entrypoint]   · 其它报错把上面几行发出来看"
        fi
    fi
fi

exec "$@"
