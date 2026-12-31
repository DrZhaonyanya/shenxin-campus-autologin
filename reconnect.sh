#!/bin/sh
# For OpenWrt root's crontab. Run at most one local container per check.
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 077
APP=/etc/shenxin-campus
IMAGE=shenxin-campus:1.66.0
LOCK=/tmp/shenxin-reconnect.lock
STATE=/tmp/shenxin-reconnect.state

log() {
    logger -t shenxin-campus "$*"
    echo "$*"
}

mkdir "$LOCK" 2>/dev/null || exit 0
trap 'rmdir "$LOCK"' 0
trap 'exit 1' INT TERM HUP

status_code() {
    curl -4 --noproxy '*' -s --connect-timeout 5 --max-time 10 \
        -o /dev/null -w '%{http_code}' "$1"
}

probe() {
    code=$(status_code "$1") || return 1
    [ "$code" = "200" ]
}

online() {
    probe https://pypi.org/ || probe https://downloads.openwrt.org/
}

[ "$(ifstatus wan | jsonfilter -e '@.up')" = "true" ] || exit 0
if online || { sleep 5 && online; }; then
    rm -f "$STATE"
    echo "网络正常，无需认证"
    exit 0
fi
code=$(status_code http://10.10.16.56/) || exit 0
case "$code" in
    2??|3??) ;;
    *) exit 0 ;;
esac

grep -q '^/dev/sda3 /opt/docker ' /proc/mounts || {
    echo "Docker 数据分区未按预期挂载，跳过认证"
    exit 1
}
docker image inspect "$IMAGE" >/dev/null 2>&1 || {
    echo "Docker 不可用或没有本地镜像"
    exit 1
}
attempts=0
last=0
if [ -s "$STATE" ]; then
    read -r attempts last < "$STATE" || exit 1
fi
now=$(cut -d. -f1 /proc/uptime)
[ "$attempts" -lt 3 ] || exit 0
[ "$attempts" -eq 0 ] || [ "$((now-last))" -ge 600 ] || exit 0
attempts=$((attempts+1))
printf '%s %s\n' "$attempts" "$now" > "$STATE" || exit 1

log "检测到网络异常，开始第 $attempts 次认证"
docker run --rm --init --pull=never --name shenxin-campus-login \
    --network host --shm-size=256m -v "$APP:/app:ro" \
    "$IMAGE" python /app/shenxin_login_v5.py \
    --config /app/credentials.json >/dev/null 2>&1
rc=$?
case "$rc" in
    20|64)
        printf '3 %s\n' "$now" > "$STATE"
        log "需要人工检查，自动认证暂停（退出码 $rc）"
        exit "$rc"
        ;;
esac
sleep 5
if online; then
    rm -f "$STATE"
    log "校园网连接成功"
else
    log "网络仍未恢复（退出码 $rc，累计尝试 $attempts/3）"
fi
