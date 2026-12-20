# TeamUp Server 备份与恢复

[English](server-backup.md)

> 在 #492 解决之前仅支持 POSIX 主机：运维工具（备份、恢复、服务端更新）使用仅 POSIX 可用的 `os.geteuid()` 检查所有权，因此无法在 Windows 上运行。

## Windows 主机（#492）

状态：契约提案；代码、Windows 启动拒绝和 Windows migration 单元会在同一次变更中落地。在此之前，上面的提示仍然准确。

Windows 主机以拥有数据目录的服务账户运行 `teamup-server` 和快照/恢复工具。POSIX 的所有者与权限位检查保持原样；Windows 使用等价的 ACL 规则：

- **所有者。** 数据目录和数据库文件必须归运行 Server 的服务账户所有。
- **DACL。** 只允许该账户和 `LocalSystem` 持有允许 ACE。对 `Administrators`、`Users`、`Authenticated Users`、`Everyone` 或其他任何账户/组的普通允许授权都会被拒绝；管理员可以取得所有权，但“特权接管”与“已存在的读取授权”不是一回事。
- **继承。** 不安全继承来的允许 ACE 会被拒绝，包括会传给后续新建文件的继承。创建目录时应关闭继承，只授权服务账户和 `LocalSystem`。
- **失败即拒绝。** DACL 缺失、为 null、不可读、包含不支持的权限或 API 调用失败，都按拒绝处理。工具不得跳过检查。
- **链接与 sidecar。** 数据目录或数据库是重解析点（junction 或符号链接）时拒绝。SQLite sidecar 与数据库同样检查。
- **检查位置。** Server 打开 SQLite 前、发布快照前、恢复发布新文件前、打开维护通知存储前，都执行同一检查。

运维人员应创建一个全新的空目录，并替换账户；任何命令失败都必须停止。请在写入任何 TeamUp 数据之前完成，不要复用已有数据的目录。参见
[`icacls` 参考](https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/icacls)。

```powershell
$ErrorActionPreference = "Stop"
$account = "CONTOSO\teamup"
$dir = "C:\ProgramData\TeamUp"
New-Item -ItemType Directory $dir
# 先授予两项，此时运维人员仍有修改 ACL 的权限；再移除继承并转移所有权。
icacls $dir /grant:r "${account}:(OI)(CI)F" "NT AUTHORITY\SYSTEM:(OI)(CI)F"
if ($LASTEXITCODE -ne 0) { throw "icacls grant failed" }
icacls $dir /inheritance:r
if ($LASTEXITCODE -ne 0) { throw "icacls inheritance failed" }
icacls $dir /setowner $account
if ($LASTEXITCODE -ne 0) { throw "icacls setowner failed" }
```

然后以服务账户身份打开新会话，在新会话中重新设置 `$dir` 和
`$ErrorActionPreference = "Stop"`，并在不使用 `-Force` 的全新随机子项上验证：

```powershell
$ErrorActionPreference = "Stop"
$dir = "C:\ProgramData\TeamUp"
$child = Join-Path $dir ("probe-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType File $child
(Get-Acl $dir).Owner
(Get-Acl $child).Owner
icacls $child
if ($LASTEXITCODE -ne 0) { throw "icacls check failed" }
Remove-Item $child
```

两个所有者都必须是服务账户。子项的允许项只能有服务账户和 `LocalSystem`；出现继承的 `Users` 或 `Administrators` 项即为配置失败。`icacls` 输出本身不显示子项所有者，因此还要检查 `(Get-Acl $child).Owner`。该命令序列已在 Windows 上用普通账户做过语法验证；请在目标主机上以服务账户运行并验证 probe 后再写入数据。服务账户相关步骤需要运维人员具备相应权限。

### 兼容性变化：Windows 启动拒绝

数据目录不私有时，Server 拒绝启动。这是 Windows 上新增的拒绝，也是需要记录的兼容性变化：已有 Windows 部署必须先修正 ACL 再升级。POSIX 启动行为不变。错误会指出路径和失败的规则。

**快照、恢复与迁移。** `snapshot_sqlite.py`、`restore_backup.py` 和 Native migration 单元使用同一检查。Windows 发布路径先在目标目录中暂存私有临时文件，验证后再以不覆盖、不跟随重解析点的原子操作发布；POSIX 的目录 FD 与 link 路径保持不变。目标已存在、并发创建、sidecar 冲突或写入中断都会失败，原文件保持不变，不留下部分目标。Linux receiver、定时异地备份和服务端更新服务在 v1 仍仅支持 POSIX；Windows 主机不运行它们。

其余 POSIX 依赖是明确的，未单独决定前在 Windows 上保持不支持：`snapshot_sqlite.py` 的目录 FD 与 `os.link`，`pull_backup.py` 的 `fcntl` 锁与 `O_NOFOLLOW`，以及 `admin_updates/runner.py` 与 `scripts/ops/server_update/worker.py` 的 AF_UNIX 传输。`pull_backup.py`、`dispatch_backup.py` 和 receiver timer 不安装到 Windows。

**测试。** 私有目录可启动并响应一次 loopback 请求；存在继承的 `Users` 或 `Administrators` ACE 时以类型化错误拒绝启动。helper 覆盖所有者匹配/不匹配、继承 ACE、显式 `Administrators` 授权、`LocalSystem`、DACL 缺失或不可读、重解析点和 sidecar。Windows 上完成快照/恢复往返，检查失败时不留下目标文件。Native `migration` parity 单元在 Windows 上运行。现有 POSIX 套件保持不变。

备份是由运维人员按需启用的功能。TeamUp Server、Client 和 MCP 的安装与升级独立于备份任务。在线数据库保留在源主机，应用内由 Collaboration 负责访问。备份任务以数据库所有者的操作系统身份，通过 SQLite 在线备份 API 获取只读快照。

## 获取快照

在数据库主机上以数据库所有者身份运行以下命令。使用仅自己可访问的目录暂存快照。生产环境在内存中暂存。目标文件的父目录必须已存在，归当前操作系统用户所有，并禁止组用户和其他用户访问。

```sh
install -d -m 700 "$HOME/teamup-backup-staging"
python3 scripts/ops/snapshot_sqlite.py \
  /path/to/live/teamup.db \
  "$HOME/teamup-backup-staging/teamup-20261126T081500Z.sqlite3"
```

每次运行都使用新的目标路径。快照包含已提交的写入，包括仍位于 WAL（预写日志）中的写入。在线数据库保持原有日志模式。命令生成一个权限为 `0600` 的独立 SQLite 文件，完整性和外键检查通过后才发布快照。如果目标文件或关联的 SQLite 辅助文件已经存在，命令报错并保留原文件。获取或验证失败时，命令以非零状态退出，目标路径上不会发布快照。重试时使用新的路径。

按生产数据管理快照。快照包含私聊和认证记录，只允许负责恢复的运维人员访问，并且只能通过已认证的 SSH 连接传输到备份主机。

## 验证恢复结果

1. 将快照复制到隔离恢复环境的私有暂存目录。核对记录的校验和，然后对恢复后的文件运行 `PRAGMA integrity_check` 和 `PRAGMA foreign_key_check`。预期分别返回 `ok` 和零条外键违规记录。
2. 创建一份可丢弃的工作副本，在隔离的运行配置下启动匹配版本的 TeamUp Server，只监听回环地址。使用获得授权的恢复身份，通过 TeamUp API 核对有代表性的房间和任务历史。
3. 记录恢复点和恢复耗时。保留原始备份，以便再次尝试。恢复后的服务重新向 Client 开放前，检查凭证、数据保留策略和待投递状态。

如果恢复操作发布了新的数据库文件，TeamUp 会在启动时检测文件变化并更新房间同步代次。如果在原文件上恢复数据，且文件身份保持不变，请在 Server 停止期间运行 `teamup-server rotate-sync-generation --db /path/to/teamup.sqlite3`，然后再让 Client 重新连接。上一代次的游标和持久化命令随后需要按房间同步契约进行恢复。如果恢复到私有房间分享令牌被兑换之前的时间点，已加入的成员会被移除且该分享会被撤销，但不会通知该成员；提升上线后请检查受影响的成员关系。

异地存储、每小时调度和告警的跟进记录见 [issue #88](https://github.com/Jianyu010/TeamUp/issues/88)。

## 定时异地备份

选择配有持久存储的独立 Linux 主机作为接收端。接收端主动通过 SSH 连接运维人员指定的源主机，并把快照保存在接收端的本地备份目录。由运维人员安装并启动接收端定时器后，才会定期拉取。主机地址、数据库路径和 SSH 凭证写入部署本地配置，配置保存在 Git 仓库之外。

为接收端配置专用 SSH 密钥，限制它只能在源服务器上运行分派程序。分派程序只接受配置中精确匹配的源名称，以相应数据库的所有者身份运行采集命令，禁止使用 shell、转发和任意路径。每次采集都在仅该用户可访问的内存目录中生成独立快照。SSH 响应通过标准输出传回快照，通过标准错误输出一行 `TEAMUP_BACKUP_SHA256 <hex>`。若退出状态为非零，整份响应无效。

接收端先核对每个来源的快照摘要，再发布一组带时间戳的备份和相应回执。单次运行失败时，仍可使用先前的备份。通过定时器每小时从已配置的来源拉取备份。最近 7 天内的每组备份都保留，之后到第 30 天为止，每个 UTC 日只保留当天最新的一组。超过 2 小时无新备份时应能检测到。接收端的目录仅限授权人员访问，恢复命令在隔离的恢复环境中运行。接收端以 SQLite 文件保存备份。

### 安装备份源命令

1. 将 `snapshot_sqlite.py`、`capture_backup.py` 和 `dispatch_backup.py` 一起安装到 root 所有的目录，例如 `/usr/local/libexec/teamup-backup`。创建专用 SSH 账号，锁定密码，并为其设置一个空的、归 root 所有的主目录。只为这个账号安装备份接收端的公钥。
2. 将允许访问的备份源写入归 root 所有的 JSON 文件，例如 `/etc/teamup-backup/sources.json`。为每个源名称指定现有数据库所有者和配置中的数据库路径。将示例中的来源名、所有者和路径替换为本地部署的值。

   ```json
   {
     "primary": {"owner": "teamup-primary", "database": "/srv/example-teamup/primary.sqlite3"},
     "secondary": {"owner": "teamup-secondary", "database": "/srv/example-teamup/secondary.sqlite3"}
   }
   ```

3. 在 `authorized_keys` 中给接收端公钥加上 `restrict,command="/usr/bin/python3 /usr/local/libexec/teamup-backup/dispatch_backup.py /etc/teamup-backup/sources.json"` 前缀。为专用账号按备份源逐一设置精确匹配的 sudo 规则，安装前用 `visudo -cf` 检查该文件。此账号只需这些 sudo 规则。

   ```sudoers
   teamup-backup ALL=(teamup-primary) NOPASSWD: NOSETENV: /usr/bin/python3 /usr/local/libexec/teamup-backup/capture_backup.py --source /srv/example-teamup/primary.sqlite3
   teamup-backup ALL=(teamup-secondary) NOPASSWD: NOSETENV: /usr/bin/python3 /usr/local/libexec/teamup-backup/capture_backup.py --source /srv/example-teamup/secondary.sqlite3
   ```

### 安装备份接收端

将 `pull_backup.py`、`restore_backup.py` 和 `snapshot_sqlite.py` 安装到 `~/.local/lib/teamup-backup`，并将 `deploy/backup/` 下的单元文件安装到 `~/.config/systemd/user/`。在接收端的私有 SSH 配置中固定已核验的源主机密钥，使用专用身份，并设置 `IdentitiesOnly yes`、`RequestTTY no` 和 `LogLevel ERROR`。将配置和快照放在应用和 CI 的工作目录以外。条件允许时，为接收端使用专用账号。如果接收端与构建工具共用主机或操作系统账号，确认构建进程在独立的文件系统命名空间内运行，无法访问接收端实际的主目录或生产备份。以接收端账号运行且未受沙箱限制的进程可以读取这些文件。

在接收端的私有 `ssh_config` 中配置源主机的 SSH 别名。将 `teamup-source.example.invalid` 替换为实际源主机名，并在 `known_hosts` 中以该别名固定已核验的源主机密钥。

```sshconfig
Host teamup-backup-source
    HostName teamup-source.example.invalid
    User teamup-backup
    HostKeyAlias teamup-backup-source
    UserKnownHostsFile /home/receiver/.config/teamup-backup/known_hosts
    IdentityFile /home/receiver/.config/teamup-backup/source_ed25519
    StrictHostKeyChecking yes
    IdentitiesOnly yes
    RequestTTY no
    LogLevel ERROR
```

创建权限为 `0700` 的本地备份目录和权限为 `0600` 的 `~/.config/teamup-backup/receiver.env`。`TEAMUP_BACKUP_HOST` 使用 `ssh_config` 中定义的别名。下列路径和来源名对应本页的示例部署。

```ini
TEAMUP_BACKUP_ROOT=/home/receiver/teamup-backups
TEAMUP_BACKUP_SSH_CONFIG=/home/receiver/.config/teamup-backup/ssh_config
TEAMUP_BACKUP_HOST=teamup-backup-source
TEAMUP_BACKUP_SOURCES="--source primary --source secondary"
```

由管理员为接收端账号启用 linger，使定时器在开机时启动，并在该账号退出登录后继续运行。

```sh
sudo loginctl enable-linger receiver
```

启用服务前，用 `ssh -G -F ~/.config/teamup-backup/ssh_config teamup-backup-source` 查看生效的 SSH 配置，确认源主机和备份目录符合本地部署。然后以接收端账号运行以下命令。第一条命令必须输出 `yes`。

```sh
loginctl show-user "$USER" --property=Linger --value
systemctl --user daemon-reload
systemctl --user start teamup-backup.service
systemctl --user start teamup-backup-check.service teamup-backup-verify.service
systemctl --user enable --now teamup-backup.timer teamup-backup-check.timer teamup-backup-verify.timer
systemctl --user list-timers 'teamup-backup*'
```

每 15 分钟检查一次最新备份的清单、生成时间和快照大小。每日校验会重新计算最新一组备份的哈希值。查看接收端的 systemd 日志，排查传输失败、保留策略执行出错、备份过久未更新和校验和不匹配。

源端为每个数据库的在线复制和 SQLite 验证预留 120 秒。需要延长时间时，在 `sources.json` 中将该来源的 `timeout_seconds` 设为所需的整数，并将对应的 `--timeout-seconds N` 加入该来源的精确 sudo 规则。接收端为每个来源设定 180 秒的 SSH 时限。在 `receiver.env` 中设置 `TEAMUP_BACKUP_SSH_TIMEOUT_SECONDS` 时，要为采集和传输都留足时间。调整拉取服务的 `TimeoutStartSec`，使其能够涵盖所有来源以及本地发布所需的时间。独立的快照命令和恢复命令都接受 `--timeout-seconds`，用于设置 SQLite 复制和验证的时限。

### 从已保存的备份恢复

根据选定备份中的 `manifest.json` 确定要恢复的源文件和校验和。将文件恢复到新的私有目录，再按上文所述在隔离环境中验证应用。

```sh
python3 "$HOME/.local/lib/teamup-backup/restore_backup.py" \
  --snapshot /path/to/generation/primary.sqlite3 \
  --sha256 "$SNAPSHOT_SHA256" \
  --destination /path/to/private-restore/teamup.db
```

### 在提升上线前对账回滚后仍须保留的安全决策（#316）

运行 `teamup-server` 时配置 `--reconciliation-ledger /path/to/reconciliation.jsonl`（存放在 SQLite 数据库文件之外），以便在数据库被备份替换后，仍能保留最精简、不含消息正文的决策记录（私有房间关闭及原始 24 小时到期时间、账号停用、成员关系撤销、邀请核销或撤销以及凭证吊销）。每条记录绑定数据库的 `deployment_id`，带连续序号、SHA-256 校验和并执行 `fsync`。

请把账本存放在支持可靠文件锁的可信本地文件系统中，并使用普通文件。共享账本的所有进程必须属于同一部署，并遵守相同的加锁协议。升级、恢复、提升上线或替换文件前，请停止所有写入进程。文件打开期间禁止轮换账本。不支持网络共享或绕过文件锁的写入方式。

每次追加都在同一个独占文件锁内验证账本并分配下一个序号。读取进程遵循相同的加锁协议。POSIX 使用 `flock`，每个写入实例首次追加时均要求文件系统支持目录同步，并且直到根目录的各级父目录均可读，升级后沿用现有账本时也一样。目录同步失败会阻止本次追加，下次追加时重新同步。Windows 对读取和写入均使用独占字节范围锁，超时即报错。Windows 会刷新文件，但没有通用的目录刷新接口。

每次追加都要验证此前的全部记录，若账本长度为 n 字节，复杂度为 O(n)。在线写入安全决策时，可能已在 SQLite 写事务中，此时获取账本锁，验证并同步文件。恢复时先读取账本并释放账本锁，再开始 SQLite 写事务。持有账本锁时不得等待 SQLite。两处存储分别提交，如果数据库随后回滚，账本中可能已持久化数据库中尚未生效的安全决策。

追加时须提供支持的决策类型、字符串时间戳和 JSON 对象。各层键名都必须是字符串，所有值经 JSON 编解码后必须保持不变，数字必须为有限值。输入无效时，写入记录前会报验证错误。写入端在追加前会验证实际写入的序列化记录，并返回解析后的快照。

每条记录都必须以换行符结尾。若一次写入的字节数不足，写入进程会在持锁期间继续写完。写入或同步错误会导致操作失败。同步失败时，完整记录仍可能保留，因此重试前请停止写入并验证账本。若存在残缺或缺少末尾换行符的记录，系统将阻止继续追加和提升上线。请使用经验证的完整账本恢复，确保保留所有已有的安全决策。

在 macOS arm64 和 Python 3.13.13 环境中，#401 回归测试已通过，覆盖并发写入、读取等待、部分写入、同步失败和残缺记录的恢复处理。尚未在原生 Windows 环境中验证。在已同步依赖的仓库中运行以下命令可复现测试。

```sh
uv run --no-sync pytest -q tests/client/shared/core tests/server/src/teamup_server/test_restore_reconciliation.py tests/test_boundaries.py
```

在将任意恢复的快照提升为线上数据库之前，先在隔离工作副本上执行对账：

```sh
teamup-server reconcile-restore \
  --db /path/to/private-restore/teamup.db \
  --ledger /path/to/reconciliation.jsonl
```

如果账本缺失、不可读、截断、损坏或与目标 `deployment_id` 不匹配，对账命令会返回非零退出码并阻止提升。校验通过后，对账会幂等地重放快照之后的全部决策、保持私有房间原始到期时间、清理已到期私有房间、拒绝已停用账号/已撤销成员关系和邀请、轮换同步代数、失效旧命令回执，并写入持久化对账证明。

如果快照中的房间仍为公开状态，但已校验的账本记录了同一房间转为私有后关闭的事件，恢复时以账本为准。对账会恢复私有状态、原始关闭时间和生产副本到期时间，关闭通知也使用原始到期时间。重复对账不会重新开放房间或延长保留期。 每个私有房间独立记录关闭事件。对允许恢复的房间，账本还会记录关闭时的受信账号 ID。如果旧账本没有这些 ID，而快照中的房间仍处于活动状态，对账后房间将保持关闭，且无法重新激活。

备份和恢复命令在 TeamUp Server 和 Client 之外运行，独立于应用版本部署。
