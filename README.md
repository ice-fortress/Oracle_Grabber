# Oracle Grabber · 个人 fork

这个 Python 脚本在 OCI 主区域的一个既有子网中申请一台 `VM.Standard.A1.Flex`。只有明确容量不足才轮换同一可用域（AD）中的故障域（FD）。**默认禁止提交，预检通过也可能产生费用。**

## 先核对费用

[Oracle Always Free](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm) 列出主区域 A1 每月 1,500 OCPU 时、9,000 GB 时，启动卷和块卷合计 200 GB。脚本采用这些数作为保守规划上限。按 31 天连续运行估算，1 核 6 GB 需要 744 OCPU 时和 4,464 GB 时。规则可能变化，以实际合同、订阅和控制台为准。

- 每次申请前查询目标 AD 的 [A1 服务限额](https://docs.oracle.com/en-us/iaas/Content/General/service-limits/default.htm)，并分页统计目标区间内可见的 A1 实例（含停机）、块卷及所有 AD 的启动卷（含未挂载）。加入本次申请后超出规划上限、读取失败或发现同名实例都会停止。服务限额只说明可申请量，不保证免费或有机器。
- 这份快照无法覆盖其他区间、当月已删除资源、容器、权限不可见的用量、并行申请、卷性能、镜像许可和流量费用。请在控制台核对全租户历史用量、剩余额度和试用到期影响，必要时设置区间配额。PAYG 超额可扣费。只有接受这些风险后才将 `oci.accept_billing_risk` 设为布尔值 `true`。此设置持续有效。
- 申请会附带启动卷、主 VNIC 和私网 IP，可选公网 IP。脚本不会新建 VCN、子网、网关或修改路由和安全规则。预先检查空闲地址、路由、SSH 来源及私网访问方式。RUNNING 只表示实例在运行，SSH 和 cloud-init 可能尚未就绪。

## 从旧版升级前

**先停用旧单元，再替换文件。** `Restart=no` 只控制退出后的重启，不会取消旧单元已有的开机启动设置。以下以 `oci-grabber.service` 为例，若曾改名，请使用实际单元名。

1. 用 `systemctl cat oci-grabber.service` 和 `systemctl show oci-grabber.service -p FragmentPath -p User -p WorkingDirectory -p ExecStart` 定位旧单元及覆盖配置，记下实际工作目录。
2. 执行 `sudo systemctl disable --now oci-grabber.service`，用 `systemctl is-active oci-grabber.service` 和 `systemctl is-enabled oci-grabber.service` 确认已停止且不再开机启动。也要停止手动运行的旧进程。
3. 在旧 WorkingDirectory 核对并保留 `instance_details.json`、已有的 `grabber-state.json` 及任务日志。在 OCI 控制台核对实例、遗留卷和审计记录。若已经创建，停止再次申请。即使本地没有记录，也须先确认没有未决请求，结果不明时不要启动新任务。

锁和记录检查只保护同一工作目录。例如旧版使用 `/home/opc`，新版样例使用 `/home/opc/Oracle_Grabber`，子目录运行时看不到父目录中的成功记录。脚本不会搜索用户目录或自动删除旧记录。已有未完成任务应在原目录按下文对账，切勿通过切换目录绕过保护。

## 配置与只读检查

使用 Linux、Python 3.9+ 和独立普通用户。一个可信本地工作目录只放一个任务。升级用户先完成上面的旧任务核查。

```bash
git clone https://github.com/ice-fortress/Oracle_Grabber.git
cd Oracle_Grabber
umask 077
chmod 700 .
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
# 仅首次安装时创建，保留已有配置
test -e config.json || cp config.example.json config.json
chmod 600 config.json
```

编辑 config.json，参考 [完整样例](config.example.json)。配置、[OCI profile](https://docs.oracle.com/en-us/iaas/Content/API/Concepts/sdkconfig.htm)、API 签名私钥及可选启动文件须为当前用户拥有的普通文件，权限 600，不能使用符号链接。秘密和 cloud-init 文件放在仓库外，避免提交。仅授予所需的读取区域、AD、镜像、规格、子网、实例、卷、服务限额以及实际申请时启动实例和使用对应网络与卷的权限。

| 字段 | 填写方式 |
| --- | --- |
| `oci.config_file_path`、`config_profile` | 例如 `~/.oci/config` 和 `DEFAULT`，profile 的 region 须为主区域，key_file 指向 API 签名私钥 |
| `compartment_id`、`availability_domain` | 目标区间 OCID，可用域全名或精确短名如 `AD-1`，不再回退到首个 AD |
| `subnet_id`、`assign_public_ip` | 已有区域子网或同 AD 的专属子网。默认 false。需要公网时显式设 true，并确保子网允许 |
| `image_id`、`shape` | 当前区域 ARM 镜像 OCID，仅支持 A1 Flex，按 OCI 镜像和 AD 对兼容规格的筛选结果校验 |
| `ocpus`、`memory_in_gbs`、`boot_volume_size_in_gbs` | 默认 1、6、50。用正整数，启动卷至少 50 GB 且能容纳镜像 |
| `instance_display_name`、`ssh_public_key` | 唯一名称和一行 OpenSSH 公钥（.pub），禁止填写 SSH 私钥。公钥注释会移除 |
| `user_data_file`、`user_data` | 可选，文件优先。Base64 可逆，禁止放密码、令牌或私钥 |
| `telegram` | 仅当 `enabled` 为 true 时使用 `bot_token`、`chat_id`。只发送中文运行成功通知，不发名称或 OCID |
| `retry` | 容量等待 min_interval_seconds 至 max_interval_seconds（默认 90–120 秒）。同一进程内连续的创建请求收到 429 时，使用 rate_limit_initial_backoff_seconds 到 rate_limit_max_backoff_seconds（默认 60 到 600 秒）的指数退避，另加最多 10% 抖动，并遵守更长的 Retry-After。max_duration_hours 默认每次进程 96 小时 |

旧配置的字段仍可用。缺少费用确认会阻止提交，缺少公网和通知开关均按关闭处理。当前工作目录存在旧版 `instance_details.json` 时停止。

```bash
# 访问真实 OCI 只读 API，不写任务状态、不发通知、不建资源
.venv/bin/python -IB oci_instance_grabber_v3.py --dry-run
# 仅限直接运行，使用 systemd 时跳过下一行。核对并接受费用风险后才能申请，可能收费
.venv/bin/python -IB oci_instance_grabber_v3.py
```

## 重启、对账与监控

工作目录用 flock 互斥，锁只覆盖同一本地目录，无法协调其他目录或主机。提交前将任务标签、范围和请求摘要、阶段及 FD 原子写入权限 600 的 `grabber-state.json`。状态还可能包含重试时间和实例 OCID。保留此文件，不要通过删除它来重试。请求体、凭据和幂等令牌不落盘。

- 单线程脚本仅在调用创建接口期间，将计算客户端当前会话的 `max_redirects` 和进程环境变量 `OCI_HEADER_PARSING_ERROR_MAX_RETRIES` 设为 0，调用结束后恢复。307、308 重定向或 SDK 抛出的响应头解析异常均按结果不明处理，不跟随重定向或换 FD 重发。
- `pending` 表示可能已提交。超时、未知错误或崩溃后按实例自由格式标签 `grabber_task` 匹配状态中的 task，仅认领唯一匹配。零个或多个匹配时停下，在控制台检查实例、审计记录、卷和可见权限，等待同步后在原目录重新运行。确认未创建前不可另开任务。
- `retry` 表示已明确返回容量不足或 429。重启保留已排定的剩余等待，下一次创建遇到 429 时从初始退避重新起算。只读查询遇到 429 会停止。仅同一进程内、同一请求被限流且令牌年龄小于 23 小时才复用。OCI [重试令牌](https://docs.oracle.com/en-us/iaas/tools/python/latest/api/core/client/oci.core.ComputeClient.html#oci.core.ComputeClient.launch_instance) 通常 24 小时过期，也可提前失效。未知结果不会自动重放。`rejected` 表示明确拒绝，修复后手动再运行。
- `accepted` 只按实例 ID 查询。每 15 秒检查一次，进入 RUNNING 后先保存 `done` 再尝试通知。通知配置异常或发送失败不会改变已保存的成功状态和退出码，也不会补发或重建。`done` 在后续正常运行时直接退出。只读预检不会推进状态。
- 退出码 0 表示成功或只读检查通过，2 表示校验、权限或明确拒绝，3 表示达到总时限，4 表示需要人工核对，5 表示目录已锁，130 表示键盘中断。查询出错会停止，已有任务时保留状态。超时包括请求和等待时间，重启后重新计时。

## 安装或替换 systemd 单元

[样例单元](oci-grabber.service) 使用 opc 和 /home/opc/Oracle_Grabber。按实际情况调整 User、WorkingDirectory、ExecStart，确保手动运行和服务使用相同目录及解释器。完成旧任务核查后，将调整好的单元安装到 /etc/systemd/system/oci-grabber.service，再执行以下检查。

```bash
sudo systemctl daemon-reload
systemctl show oci-grabber.service -p FragmentPath -p User -p WorkingDirectory -p ExecStart -p Restart
systemctl is-enabled oci-grabber.service
```

核实生效路径、用户和启动命令，确认 Restart=no 且 is-enabled 显示 disabled（此时该检查返回非零）。若仍启用或路径不符，先停用并检查旧单元和覆盖配置。仅在确认没有未决任务、只读检查通过且接受费用风险后，执行 `sudo systemctl start oci-grabber.service` 手动启动，勿与命令行任务并行申请。

已移除无认证 HTTP /status。使用 `journalctl -u oci-grabber -f` 查中文日志。异常需人工处理，若自行 enable，开机会再次进入任务检查。

## 断网回归

Python 3.11+ 下在仓库根目录执行。测试使用临时目录、假凭据、SDK 和 HTTP 桩及 socket 审计拦截，不需要安装依赖。未覆盖真实签名、云端权限、计费、密钥解析库、网络和 systemd 行为。

```bash
d=$(mktemp -d)
env -i PATH="$PATH" HOME="$d" TMPDIR="$d" python3 -ISB test_grabber.py -v
rmdir "$d"
```

另有独立的真实 SDK 断网检查。用 Python 3.11 在不同虚拟环境中分别安装 `oci==2.120.0`、`oci==2.195.0` 及各自依赖和 `requests`，在每个环境中断网后运行以下命令。

```bash
d=$(mktemp -d)
env -i PATH="$PATH" HOME="$d" TMPDIR="$d" python -IB sdk_transport_check.py -v
rmdir "$d"
```

此检查使用合成密钥、真实签名及序列化，替换预检和 HTTP 传输，拦截 socket。分别在响应头重试变量未设置和设为 3 时，模拟 307、308 及注入 `HeaderParsingError`，核对创建 POST 次数、任务恢复和后续查询设置，并验证 429 与明确容量不足的处理。注入异常只能验证 SDK 收到该异常时的行为，不能证明真实畸形响应头一定触发异常，也未验证真实服务端受理、计费或其他 SDK 版本。

项目采用 [MIT 许可](LICENSE)。
