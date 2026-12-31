# 深信校园网自动认证

为深圳信息职业技术大学（深信）有线校园网编写的非官方工具。通过 Playwright 打开学校门户，按页面流程完成本人账号认证和运营商选择。可以在电脑上手动运行，也可以在 OpenWrt 上用 cron 检查掉线并按需启动 Chromium。

**仅限本人获授权的账号和学校允许的网络环境。** 请遵守校园网规定。项目不提供验证码绕过或多设备限制规避。请勿将密码、Cookie、浏览器会话、路由器备份或未脱敏的日志提交到 GitHub。

## 关联固件与装机工具

如果你也使用 Intel Celeron J1900、4 GB 内存、32 GB SSD、双 Intel I211 千兆网口的小主机，可以参考配套的 [OpenWrt J1900 x86_64 固件仓库](https://github.com/DrZhaonyanya/openwrt-j1900-x86-64)。

其中提供 OpenWrt 25.12.7 固件、镜像校验文件、装机工具及部署说明。固件适用于 Legacy BIOS / MBR；刷写前请核对硬件与磁盘分区，另行备份重要数据。

## 开始前

- 请先在校园有线网络上手动确认学校门户地址及页面。当前入口是 `http://10.10.16.56/`，脚本允许该主机的 HTTP 和 HTTPS 页面。HTTP 不能保证传输保密或服务器身份，地址检查无法消除这一风险。在不可信网络或无法确认页面来源时请勿使用。
- 校园门户如果改版，出现验证码或异常跳转，请停止定时任务并手动登录。脚本只在预期弹窗和页面中填表，单次运行最多提交一次登录。
- 在已联网时预先安装浏览器或构建镜像。Docker 数据目录需要数 GB 空间。
- 此仓库保留实机验证过的 V5 Python 文件。下方定时脚本根据实机版本整理，增加了退出码 20 和 64 的暂停处理。此次发布仅做离线测试，未重新连接学校门户测试。

## 在电脑上试运行

在项目根目录使用 Python 3.12。以下示例适用于 Linux。Windows 可用 PowerShell 的 `Copy-Item credentials.example.json credentials.json` 创建配置，然后用编辑器填写。

```sh
python -m pip install playwright==1.66.0
python -m playwright install chromium
(umask 077; cp -n credentials.example.json credentials.json)
chmod 600 credentials.json
```

在本地修改 `credentials.json`。将 `username`、`password` 填为本人账号和密码，`service` 填为页面显示的运营商选项全名，示例值为“联通”。配置文件为明文，请限制读取权限。

```sh
python shenxin_login_v5.py --config credentials.json --headed
```

已在线时，门户可能直接显示连接成功。若需排查控件匹配，可临时加 `--debug`。提交反馈前请检查并脱敏日志。

## 在 OpenWrt 部署

实机环境为 OpenWrt 25.12 x86_64、Docker 和独立 ext4 数据盘。需要 `curl`、CA 证书、`ifstatus`、`jsonfilter`、`logger` 和运行中的 Docker。先检查 `df -h /opt/docker` 和 `docker info --format '{{.DockerRootDir}}'`。

### 1. 构建运行环境

在项目目录执行。Dockerfile 只安装 Playwright，脚本和账号配置在运行时只读挂载。已有同名且版本一致的运行镜像可直接复用。

```sh
docker build -t shenxin-campus:1.66.0 .
```

如果构建容器无法解析 PyPI，先检查 Docker DNS。也可以在联网的同架构电脑构建，使用 `docker save` 和 `docker load` 离线传输镜像。

### 2. 配置并单次运行

将仓库文件复制到路由器的临时目录，在该目录执行。更新已有部署前请自行备份旧脚本。以下命令保留已有账号文件。

```sh
mkdir -p /etc/shenxin-campus
chmod 700 /etc/shenxin-campus
cp shenxin_login_v5.py reconnect.sh /etc/shenxin-campus/
chmod 700 /etc/shenxin-campus/reconnect.sh
if [ ! -e /etc/shenxin-campus/credentials.json ]; then
    (umask 077; cp credentials.example.json /etc/shenxin-campus/credentials.json)
fi
chmod 600 /etc/shenxin-campus/credentials.json
vi /etc/shenxin-campus/credentials.json
```

```sh
docker run --rm --init --pull=never --network host --shm-size=256m \
  -v /etc/shenxin-campus:/app:ro shenxin-campus:1.66.0 \
  python /app/shenxin_login_v5.py --config /app/credentials.json
```

此示例沿用实机 host 网络模式，容器共享路由器网络。只使用可信镜像和脚本，勿用于浏览任意页面。

### 3. 可选的掉线重连

**先检查 `reconnect.sh` 的设备设置。** 默认逻辑接口为 `wan`，挂载检查要求 `/dev/sda3` 挂在 `/opt/docker`。如果磁盘不同，请按实际挂载记录调整检查条件和路径。无需为此重新分区或格式化。

```sh
/etc/shenxin-campus/reconnect.sh
```

确认正常后，在 LuCI 的「系统 → 计划任务」中追加一次，保留原有其他任务，并在「启动项」中启用、重启 cron。

```cron
*/2 * * * * /etc/shenxin-campus/reconnect.sh >/dev/null 2>&1
```

每两分钟检查一次。任一外网探测站点（PyPI 或 OpenWrt 下载站）返回 HTTPS 200 就跳过认证。两轮探测均失败且门户可达时才尝试登录。探测可能受 DNS 故障或站点可用性影响。使用目录锁避免并发，尝试间隔至少 10 分钟，连续三次未恢复就暂停。外网恢复后，下次检查会重置计数。重启也会清空临时状态。

| Python 退出码 | 含义 | 处理方式 |
| --- | --- | --- |
| 0 | 门户确认上线 | 复查外网 |
| 10 | 暂时未找到登录入口或表单 | 稍后再试 |
| 20 | 需人工处理 | 暂停，检查门户或手动验证 |
| 64 | 配置或运行环境错误 | 暂停，检查权限、镜像和浏览器 |

查看日志可运行 `logread -e shenxin-campus`。要停止自动登录，在 LuCI 删除或注释上述计划任务并重启 cron。排除问题后，手动联网并运行一次检查即可重置计数。升级固件前请单独安全备份配置和脚本。

## 离线检查

```sh
python -m unittest discover -s tests -v
sh -n reconnect.sh
```

测试不访问校园网，也不需要真实账号。

## 许可证

本仓库原创代码和文档采用 [MIT License](LICENSE)，第三方依赖沿用各自许可证。
