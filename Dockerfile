FROM python:3.12-slim

# shairport-sync 的 stdout 后端是可选的编译开关，发行版包不一定带。
# BUILD_SHAIRPORT=1 时从源码编译（约 2-3 分钟），确保 AirPlay 可用；
# 同时给源码打一行补丁，让广播的型号（AirPlay TXT 的 am= 和 /info 的 model）
# 改从环境变量 SHAIRPORT_MODEL 取 —— 上游把 config.model 写死成 "ShairportSync"，
# 没有配置项，不打这行补丁控制点里就只能看到 "ShairportSync" 而不是音箱真实型号。
# 同时开 avahi 与 tinysvcmdns 两个 mDNS 后端：容器里 avahi 起不来（宿主已占用
# 5353、dbus 不通）时，shairport 会自动退回内置 mDNS，AirPlay 仍然能广播。
# 注意：新版上游 configure 默认开启 ffmpeg 支持（with_ffmpeg 默认 yes），
# 缺 libavutil/libavcodec 时 configure 直接报错退出 —— 所以三个 ffmpeg dev 包不能省。
ARG BUILD_SHAIRPORT=0

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app/backend \
    TZ=Asia/Shanghai

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        ca-certificates \
        tzdata \
        dbus \
        avahi-daemon \
    && if [ "$BUILD_SHAIRPORT" = "1" ]; then \
        apt-get install -y --no-install-recommends \
            git build-essential autoconf automake libtool pkg-config \
            libssl-dev libavahi-client-dev libsoxr-dev libpopt-dev libconfig-dev \
            libavutil-dev libavcodec-dev libavformat-dev; \
        git clone --depth 1 https://github.com/mikebrady/shairport-sync.git /tmp/sps; \
        sed -i 's|config.model = strdup("ShairportSync");|config.model = strdup(getenv("SHAIRPORT_MODEL") ? getenv("SHAIRPORT_MODEL") : "ShairportSync");|' /tmp/sps/shairport.c; \
        grep -q 'SHAIRPORT_MODEL' /tmp/sps/shairport.c \
          || echo "[build] 警告：型号补丁没打上，AirPlay 型号将显示默认的 ShairportSync"; \
        cd /tmp/sps && autoreconf -fi \
        && ./configure --with-stdout --with-avahi --with-tinysvcmdns --with-ssl=openssl --with-soxr \
        && make -j"$(nproc)" && make install \
        && rm -rf /tmp/sps; \
    else \
        apt-get install -y --no-install-recommends shairport-sync; \
    fi \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY backend ./backend
COPY web ./web
COPY tools ./tools
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

RUN mkdir -p /data

VOLUME ["/data"]
EXPOSE 8090 8091 8200/udp 8200 1900/udp

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s \
    CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8090/api/health', timeout=3).read()" || exit 1

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["python", "-m", "app.main"]
