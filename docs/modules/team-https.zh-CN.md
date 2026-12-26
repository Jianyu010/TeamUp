# TeamUp 可选 HTTPS 直连

[English](team-https.md)

本页是 [可信团队试用](team-pilot.zh-CN.md) 的可选部署路径：服务器上由 Caddy 终止 TLS，成员在内网或 VPN 内通过稳定 DNS 直接访问 TeamUp，不再依赖 SSH 隧道。该路径不改变 [Client–Server v1](client-server-v1.md) 与 [账号登录 v1](account-login-v1.md) 的契约，TeamUp Server 仍只监听回环地址。当前线上试点继续使用 SSH 隧道；本页方案只由回环环境中的自动化验收（`tests/integration/test_https_proxy.py`、`test_https_ingress.py` 与 `test_https_ingress_caddy.py`）验证，配置文件与下文的运维命令由[入口就绪契约](https-ingress-readiness.md)（仅英文）定义；真实部署与第二台设备未验证。

## 前提与边界

- 仅供可信成员在内网或 VPN 内使用，绑定服务器的内网或 VPN 接口，不接入公网或生产网络。
- 需要内网或 VPN 内稳定的 DNS 名称解析到服务器的固定地址。临时主机名或轮换地址会让证书与客户端配置同时失效；更换 DNS 名称必须视为一次重新部署。
- 服务器上的 TeamUp Server 继续只监听 `127.0.0.1`，由同主机的反向代理转发。反向代理不承担业务授权，登录、成员 token 与停用语义仍由 Server 执行。

## 服务器配置

### DNS 与证书

证书与私钥由管理员显式提供，二者必须一一配对：

- 成员必须用同一个 DNS 名称访问，该名称要同时匹配站点与证书：既要与 `TEAMUP_HTTPS_HOST`（站点的 Host 匹配）一致，也要完整写入证书 SAN（例如 `teamup.corp.example`）。只用 IP 访问不会命中站点的 Host 匹配，本路径不支持，也不要求把 IP 写入 SAN。
- 更换 DNS 名称或证书时，证书与私钥必须成对替换并重启 Caddy；只换其一会导致启动失败或握手失败，不允许混用。
- 私钥权限 `0600`，仅运行 Caddy 的用户可读；私钥不离开服务器。

### Caddy

`deploy/Caddyfile` 通过环境变量装配，不写死任何地址。请把这些变量写进同一个只有运维账号可以修改的 env 文件，Caddy 和就绪检查命令都读取这个文件。可以从 [`deploy/https.env.example`](../../deploy/https.env.example) 开始。每行写一个 `NAME=value`，不加引号，不留空格；取值只能包含字母、数字和 `. _ - : / , @ + %`。

| 变量 | 含义 |
| --- | --- |
| `TEAMUP_HTTPS_HOST` | 成员访问的 DNS 名称，用于匹配证书与 Host 校验 |
| `TEAMUP_HTTPS_PORT` | HTTPS 监听端口。可选，默认 443 |
| `TEAMUP_HTTPS_PUBLIC_PORT` | 成员实际连接的端口，仅在服务器前面的端口转发与监听端口不同时填写。可选，默认等于监听端口。只有就绪检查命令读取 |
| `TEAMUP_HTTPS_BIND` | 显式绑定的服务器地址（内网网卡或 VPN 接口 IP）。未设置时只绑定回环 `127.0.0.1`；显式设置为空串时 Caddy 直接拒绝加载配置；两种情况都不会监听全部接口，显式地址按原值绑定 |
| `TEAMUP_TLS_CERT`、`TEAMUP_TLS_KEY` | 证书与私钥文件的绝对路径 |
| `TEAMUP_UPSTREAM_PORT` | 回环上 TeamUp Server 的端口（默认部署为 8765） |
| `TEAMUP_HTTPS_STATE_DIR` | 可选。一个已存在目录的绝对路径，只有运维账号可写。设置后，Caddy 在这里写登录日志，就绪检查命令在这里保存上一次的结果。未设置时，Caddy 不保留登录日志，外部登录也就无法得到验证 |
| `TEAMUP_HTTPS_TRUST` | `private-ca` 或 `public-ca`：成员设备以哪种方式信任证书。只有就绪检查命令读取 |
| `TEAMUP_TLS_CA` | 使用 `private-ca` 时，填写分发给成员作为 `ca_file` 的根 CA 证书文件的绝对路径，请使用根证书而不是中间证书；使用 `public-ca` 时不要填写 |
| `TEAMUP_HTTPS_LOCAL_PEERS` | 可选，用逗号分隔的、属于本服务器的网段，例如容器网桥、WSL 或虚拟机网络、NAT 网关。来自这些网段的登录不算外部登录 |

行为要点：

- `admin off` 关闭 Caddy 管理端点；`auto_https off` 是 manual-only 开关：自动证书管理与 HTTP 跳转全部关闭，TLS 只来自显式提供的证书与私钥。
- 必需环境变量 fail closed：`TEAMUP_HTTPS_HOST`、`TEAMUP_TLS_CERT`、`TEAMUP_TLS_KEY`、`TEAMUP_UPSTREAM_PORT` 各自镜像进站点内的 `vars` 守卫，未设置或显式空串都会让参数数量不足，`caddy adapt` 报错退出、配置整体被拒绝，不会静默降级（实测 Caddy v2.11.9，见下方已验证）。
- `TEAMUP_HTTPS_PORT` 只有在未设置时才取默认值 443；显式空串同样会被拒绝。`TEAMUP_HTTPS_STATE_DIR` 为空串时也会被拒绝。
- `TEAMUP_HTTPS_BIND` fail closed：Caddyfile 的 `{$TEAMUP_HTTPS_BIND:127.0.0.1}` 默认值只在环境变量未设置时生效；显式空串会展开为空参数，站点内的 `vars teamup_https_bind` 守卫因此参数数量不足，配置同样被拒绝，不会退化为全网卡监听。
- Caddy 将 `/v1/*`、`/console/`、`/dashboard/` 和控制台的指定静态资源路径转发到回环地址 `127.0.0.1:$TEAMUP_UPSTREAM_PORT`。其他路径返回 404。Caddy 与 Server 之间的连接空闲 2 秒后就不再复用（`keepalive 2s`，Caddy 的默认值是 2 分钟），这远早于 Server 在正常运行时关闭该连接的时间，是[空闲连接规则](client-server-v1.md#idle-connections-724)的要求，Server 停止或重启的情况不在这条规则之内；`tests/integration/test_https_proxy_idle.py` 在没有 Caddy 时检查这个取值，在有 Caddy 时检查实际行为。
- `Authorization` 头原样透传，认证与授权完全由后端按契约执行。
- 设置了 `TEAMUP_HTTPS_STATE_DIR` 后，每有一次 `POST /v1/auth/login`，Caddy 就在状态目录的 `sign-ins.log` 中写一行，其他请求一律不记录。日志会记录成员的地址和登录时间，所以这个目录只应由运维账号访问。这需要 Caddy v2.9.0 或更高版本：`log_skip` 自 v2.8.0 起提供（此前名为 `skip_log`），日志文件的 `mode` 选项自 v2.9.0 起提供。不设置该变量时，Caddyfile 只用到片段（snippet）和环境变量默认值，没有更新的语法。目前只测试过 v2.11.9。这一行包含时间、连接的来源地址、主机名、路径和状态码，不包含请求头和请求体。文件达到 1 MiB 时滚动，Caddy 保留两个旧文件，就绪检查命令也会读取它们。
- SSE（`/v1/events`）由 Caddy 默认即时下发，不配置缓冲或跳转；SSE 只作提示，丢帧后仍由持久收件箱恢复，重连语义不变。

由 systemd 等进程管理器守护 Caddy，使用与就绪检查命令相同的账号运行，并把 env 文件交给它。进程管理器自己设置的同名变量会优先于文件，所以这些变量只写在文件里。

```sh
caddy run --config /opt/teamup-pilot/Caddyfile --adapter caddyfile --envfile /etc/teamup/https.env
```

升级已有部署时，新的 Caddyfile 用你现有的变量就能启动，提供的内容与升级前完全相同，并且不写登录日志。这一点在 Caddy v2.11.9 上验证过；如果你的 Caddy 更旧，请在重启前先用你的 env 文件运行 `caddy adapt`。要使用就绪检查命令，请加入 `TEAMUP_HTTPS_TRUST`，私有 CA 还要加 `TEAMUP_TLS_CA`。要让命令能够验证外部登录，请创建状态目录、加入 `TEAMUP_HTTPS_STATE_DIR`，然后重启 Caddy。

### 检查就绪状态并获得要分享的地址

在服务器上从经过审查的检出目录运行就绪检查命令，需要 Python 3.11 或更高版本，支持 Linux 和 macOS。

```sh
python -m scripts.ops.https_ingress check --env-file /etc/teamup/https.env
```

命令会输出要发给成员的地址、信任方式、私有 CA 时 CA 文件的 SHA-256，以及每项检查各一行：

| 检查 | 说明 |
| --- | --- |
| `config` | env 文件有效；设置了状态目录时，状态目录也有效。 |
| `certificate` | 磁盘上的证书与私钥配对、在有效期内、包含主机名，并能链接到所声明的信任来源。 |
| `backend` | TeamUp Server 在回环端口上有响应。 |
| `listener` | Caddy 在绑定地址上有响应，并且使用的是配置的证书。 |
| `route` | 经过 Caddy 的请求到达了这个 TeamUp Server。 |

检查失败时会输出一个代码和处理办法。`port_conflict` 表示端口被其他程序占用。`listener_unreachable` 表示没有程序在监听，请查看 Caddy 自己的日志。`listener_certificate_differs` 表示 Caddy 仍在使用旧证书，需要重启。`upstream_unreachable` 和 `wrong_upstream` 表示 Caddy 转发到了错误的位置。`ca_not_root` 表示 `TEAMUP_TLS_CA` 是中间证书：使用 Python 3.12 的 Client 会拒绝它，请改为把根 CA 证书发给成员。检查按受支持的 Client 中最严格的方式校验证书。`route` 无法区分同一版本的另一个 TeamUp Server 和正确的那一个。全部检查通过时命令以 0 退出，有检查失败时以 1 退出，配置无效时以 2 退出。命令不会输出私钥内容、令牌或成员的地址。

最后一行报告外部登录的状态：

- `PENDING` 表示自第一次检查成功以来，还没有成员从服务器之外登录。你自己在服务器上的登录不算。请让一位成员在另一台设备上运行 `login`，随后尽快再运行一次 `check`。
- `VERIFIED` 表示有一次针对你所分享地址的登录经过 Caddy 到达，来源地址不属于这台服务器。只有新的 `login` 才算；已经登录的 Client 不会留下记录。`TEAMUP_HTTPS_PUBLIC_PORT` 与监听端口不同时，`VERIFIED` 只表示有一次以所分享地址为目标的登录从服务器之外到达：从公开端口到监听端口的转发本身没有被检查，命令的输出也会说明这一点。Caddy 绑定回环地址的服务器永远不会是 `VERIFIED`。
- `PENDING` 并提示 `TEAMUP_HTTPS_STATE_DIR` 时，表示没有设置这个变量，因此没有登录日志可读。

每次检查都会重新检验已保存的 `VERIFIED`。当你更改了地址、端口、信任方式或 CA 文件，或者当时登录的来源地址现在属于服务器自己（例如你把它所在的网段加入了 `TEAMUP_HTTPS_LOCAL_PEERS`），状态会回到 `PENDING`。如果你确定某次 `VERIFIED` 是错的，请运行 `reset` 清除它。日志中已有的登录不会再次计入，请让一位成员重新登录一次。

```sh
python -m scripts.ops.https_ingress reset --env-file /etc/teamup/https.env
```

更换证书并重启 Caddy 后，请立即运行 `check`。在这次检查之前到达的登录会被报告为早于当前证书。

本机检查通过并不能说明其他设备可以连到服务器。防火墙仍可能拦截端口，只有外部登录才能证明端口可达。加上 `--require-external` 后，外部登录处于 pending 时命令以 3 退出。`status` 不建立任何连接，只输出上一次检查保存的结果，第一行会说明这份结果是多久以前的；无论结果多旧都会照常显示，要了解当前状态请运行 `check`。`--json` 以 JSON 输出，供脚本使用。

## 源码分发

客户端源码必须与 SSH 路径同源。在仓库根对固定修订执行 `git archive`，记录 SHA256 摘要，经团队批准的独立私密渠道分发；请使用团队批准的独立渠道分发源码。成员校验摘要一致后再解压安装，不接受来源不明的压缩包。

```sh
revision='<pinned-revision>'
stage=$(mktemp -d)
python3 -m scripts.ci.version --local --sha "$revision" > "$stage/TEAMUP-VERSION" &&
  git archive --format=tar.gz --prefix=teamup-account-pilot/ \
    --add-file="$stage/TEAMUP-VERSION" -o teamup-client-src.tar.gz "$revision" &&
  sha256sum teamup-client-src.tar.gz
```

## 成员连接

启用本路径后，成员不再需要服务器 SSH 账号或隧道，TeamUp 账号登录即为唯一访问入口；服务器 SSH 账号仍属服务器管理员的信任边界。Client 配置与 [可信团队试用](team-pilot.zh-CN.md) 相比只有两点区别：

- `server_url` 写就绪检查命令输出的地址：`https://<DNS>`，端口不是 443 时写 `https://<DNS>:<port>`；如果这个配置里已有同一台 Server 在旧地址下的 agent，请先停止 Client，再用 `teamup-client server-moved` [迁移它们](mcp-client-v1.md#owner-commands)；否则 Client 不会把它们的凭据发给新地址；
- 使用私有 CA 时，增加 `ca_file` 指向管理员分发的 CA 证书，Client 据此校验服务器证书。请把这个文件的 SHA-256 与管理员的就绪检查命令输出的值对照。

随后的 `login`、`serve` 与本机 MCP 装载步骤不变。

## 连接失败时

桌面应用会说明是哪一项检查没有通过，并一直显示它尝试连接的 HTTPS 地址。完整的提示显示在 Live 状态下方；设置和登录表单会用更短的一行说明同一项检查。

| 应用的提示 | 含义 | 处理方法 |
| --- | --- | --- |
| TeamUp 无法访问该地址 | TeamUp 未能完成连接：域名无法解析，连接被拒绝、超时或中断，或者该端口不是 TLS 服务。 | 检查网络或 VPN 后重试。如果一直失败，请向管理员确认地址和端口是否仍然正确。 |
| TeamUp 无法确认该地址是你团队的服务器 | 服务器证书未通过验证，TeamUp 没有发送任何内容。原因可能是团队使用私有 CA 而该连接没有填写 CA 文件或填错了文件、证书已过期或签发给了别的域名，也可能是你在访客网络中、网络要求先在网页上登录，或者有安全代理拦截了 TLS。 | 换一个网络再试。仍然失败时请联系管理员。只使用管理员发给你的 CA 证书文件，并填在该连接的 **Custom CA certificate path** 中。不要安装或信任网络或网页让你接受的证书。 |
| 该地址没有给出 TeamUp 可用的应答 | 连接已建立且证书已验证，但 TeamUp 无法使用收到的应答：服务器已停止、正在重启或出现故障，或者这个地址属于别的服务。 | 稍后重试，或联系管理员。 |
| Wrong username or password | 已连接到 TeamUp 服务器，服务器拒绝了这次登录。 | 检查 TeamUp 用户名和密码。这不是网络问题。 |

### 切换到已保存的 SSH 连接

如果这台电脑上的 TeamUp 已经保存过 SSH 连接，例如团队改用 HTTPS 之前留下的连接，应用会在失败提示旁边提供 **Switch this window to "{name}" (SSH)**。应用不会自行切换。

- 只切换当前窗口。通过 HTTPS 连接接入的 Agent 仍留在该连接上，HTTPS 恢复后会重新连上。
- SSH 连接照常校验服务器的主机密钥，并使用它自己的 TeamUp 登录。除非你为该连接保存过登录信息，否则它会要求输入用户名和密码。为 HTTPS 连接保存的密码绝不会用于它。
- TeamUp 无法检查该 SSH 连接是否通向同一个 TeamUp 服务器。如果你保存了多个团队的连接，切换前请先确认名称。
- HTTPS 连接、它的登录状态和已保存的数据都保持不变。要切换回去，请打开 **Settings**，选中 HTTPS 连接后点击 **Connect**。

没有已保存的 SSH 连接时，应用只显示失败提示和 **Open Settings**。这些提示对应的错误码见 [Local Client Console 契约](client-console.md#direct-connection-failures-and-the-saved-ssh-connection-572)。

## 已验证与未验证

自动化验收在回环环境用临时私有 CA 与 `localhost` 证书运行真实 Caddy（经 `TEAMUP_CADDY_BIN` 或 `PATH` 提供 caddy 后执行 `uv run --no-sync pytest tests/integration/test_https_proxy.py`），覆盖：经代理的账号登录与 Agent 登记；独立实时 SSE 证据——一条独立鉴权的代理 SSE 流先等到真实的 `: ready` 帧，另一句柄发出 @mention 后，同一条流在限时内读到完整的 `inbox_changed` 帧；运行中成员的桌面通知与离线成员重连补收（与 SSE 证据分开断言）；错误 CA 信任失败、错误口令失败，以及控制台和 API 以外的路径返回 404。同一套件还用真实 `caddy adapt` 验证 `TEAMUP_HTTPS_BIND` 的三种取值：未设置时仅回环监听、显式空串时配置被拒绝、显式地址原样保留；并验证每个必需环境变量未设置或为空串时配置一律被拒绝（实测 Caddy v2.11.9）。CI 中没有任务提供 Caddy 二进制文件，所以需要 Caddy 的测试只在装有 Caddy 的机器上运行。就绪检查命令在 Windows 上拒绝运行；CI 会在 Windows 上检查这一拒绝行为，并在 Windows 上运行命令各项规则的测试，但需要状态目录或 POSIX 文件权限位的测试除外。

`tests/integration/test_https_ingress.py` 不需要 Caddy，在回环监听器上运行就绪检查命令，覆盖：后端健康而入口无响应、端口被其他程序占用、证书过期、主机名不符、不受信任和已被替换、私钥不可用、代理的上游不可达或指向错误，以及外部登录状态。`tests/integration/test_https_ingress_caddy.py` 需要 Caddy 二进制文件：它针对真实的 Caddyfile 运行命令，用真实的 Client 经过 Caddy 登录，检查登录日志行的确切内容，并检查已有部署的变量仍然生成不含日志的配置。

这些测试都在一台机器上运行，所有连接都来自本机地址。因此，经过 Caddy 的真实 Client 登录被证明会保持 `PENDING`；变为 `VERIFIED` 的过程由测试写入一行带外部地址的日志来验证。没有自动化测试覆盖第二台设备的登录。

未验证：真实内网或 VPN 部署、跨网段链路、第二台设备与生产网络。在完成这些验证并取得 owner 同意前，线上试点保持 SSH 隧道，本页路径不作为默认接入方式。
