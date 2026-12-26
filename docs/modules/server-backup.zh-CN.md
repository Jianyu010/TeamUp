# TeamUp Server 备份与恢复

[English](server-backup.md)

> POSIX 和 Windows 主机均支持快照与恢复。异机接收端、定时异机备份和服务端更新服务仅支持 POSIX。

## Windows 主机（#492）

快照与恢复已实现。仅支持 POSIX 的操作见下文“范围”。权威隐私策略见
[Windows Server 存储隐私](../architecture/windows-server-storage-proposal.md)。
本节只说明备份、恢复和迁移如何遵循该策略。

- **先支持单人安装。** 单个用户在自己的电脑上同时运行 Server 和 Client。
  由登录用户拥有一个全新的私有目录。使用提案中的 `provision` 和 `verify` 操作作为设置路径；
  它们与 Windows 启动拒绝在同一版本发布，绝不晚于后者。以非提升权限运行：
  在全新目录上执行一次 `teamup-server provision --path "%LOCALAPPDATA%\TeamUp-Server"`，
  然后运行 `teamup-server verify --path "%LOCALAPPDATA%\TeamUp-Server"`
  （在 PowerShell 中写作 `"$env:LOCALAPPDATA\TeamUp-Server"`）。
  不要使用 `%LOCALAPPDATA%\TeamUp`：那是 Windows 原生 Client 自己的目录，而 Server 的目录里不能有其他内容。
  `C:\ProgramData\TeamUp` 会被拒绝，因为 Windows 允许所有用户在 `C:\ProgramData` 中添加文件
  （[#662](https://github.com/Jianyu010/TeamUp/issues/662)）。
  其他位置可用的条件是：每一级父目录的所有者都是你自己的账户、
  `SYSTEM`、`Administrators` 或 `TrustedInstaller`，并且没有给其他任何账户修改它的权限。
  盘符根目录也会被检查（[#767](https://github.com/Jianyu010/TeamUp/issues/767)），但规则不同：
  根目录的所有者必须是上述账户之一，并且其他任何账户都不能在根目录上拥有“删除子文件夹及文件”、
  “更改权限”或“取得所有权”。其他账户可以在盘符根目录下新建文件夹，这是 Windows 的默认设置。
  这条规则只适用于指向本地卷的盘符；指向文件夹的 `subst` 盘符、映射的网络驱动器或 `\\server\share` 路径
  按父目录的更严格规则检查。不带盘符的路径（如 `\TeamUp`）和 `\\?\` 形式的路径也是如此，
  因此请写出以盘符开头的完整路径。未在 Windows 装载管理器（Mount Manager）中注册的本地卷
  （某些磁盘驱动程序会创建这样的卷）按更严格的规则检查，或者被拒绝。
  **升级说明：**早期版本从不检查盘符根目录。如果 Server 的目录所在磁盘的根目录不符合这条规则
  （例如根目录归 `NETWORK SERVICE` 所有），Server 现在会拒绝启动并报告 `private_path_acl_unsafe`；
  不会删除或修改任何数据。对 Server 的目录运行 `verify`，查看是哪个目录和哪个账户被拒绝。
  `icacls D:\` 显示盘符根目录的权限条目，其中这三种权限显示为 `DC`、`WDAC` 和 `WO`，
  包含它们的完全控制显示为 `F`。`(Get-Acl D:\).Owner` 显示所有者，只能在 PowerShell 中使用。
  处理办法按安全程度从高到低如下：
  1. **移动 Server 的目录**：按下文“已有部署”的步骤移到符合条件的位置，例如 `%LOCALAPPDATA%\TeamUp-Server`。
     这不影响其他程序。数据库中记录过 `artifact_path` 时暂不能移动。
  2. **更改盘符根目录的所有者**：适用于所有者被拒绝的情况。在提升权限的命令行中运行
     `icacls D:\ /setowner *S-1-5-32-544`，把根目录交给 Administrators。如果被拒绝访问，运行 `takeown /F D:\ /A`。
  3. **删除盘符根目录上的条目**：仅在被拒绝的是某个条目、且无法移动目录时使用。
     删除会去掉该账户在根目录上的全部授权，继承这些授权的现有文件和文件夹也会受影响，
     因此该磁盘上的其他程序可能失去访问权限。如果它是唯一的条目（例如 Everyone 完全控制），
     `icacls` 会拒绝删除它，因为删除后任何人都无法打开该磁盘。所以要先在提升权限的命令行中授予受信任账户访问权限，任何一条命令失败就停止：
     `icacls D:\ /grant "*S-1-5-18:(OI)(CI)F"`（SYSTEM）、
     `icacls D:\ /grant "*S-1-5-32-544:(OI)(CI)F"`（Administrators），以及
     `icacls D:\ /grant "*<Server 账户的 SID>:(OI)(CI)RX"`，因为 Server 以非提升权限运行，必须能读取根目录。
     最后这项授权会被该磁盘上的内容继承；只有当剩余的条目（例如 Users 的读取权限）都不允许该账户读取根目录时才需要它。
     以该账户运行 `whoami /user` 可查看其 SID。然后运行 `icacls D:\ /remove:g "*<被拒绝的 SID>"`。

  第 2、3 步只针对盘符根目录。如果被拒绝的是其他父目录，请移动 Server 的目录，或按下文所述更改该目录的所有者；
  只要该目录仍在继承权限，从上级继承来的条目就无法在该目录上删除。
  这里用 SID 表示账户，因为账户名称在不同语言版本的 Windows 中不同。`icacls` 要求在 SID 前加 `*`，
  `verify` 打印的 SID 也要加。
  如果错误信息说某个根目录未被识别为本地卷，不要修改它的权限，而应使用以该卷盘符开头的路径。

  父目录上直接出现 Domain Admins 或其他具名账户时会被拒绝。用 `icacls <parent>` 查看权限条目，
  用 PowerShell 的 `(Get-Acl <parent>).Owner` 查看所有者；`icacls` 不显示所有者。
  `provision` 或 `verify` 拒绝某个父目录时，错误信息会指出该目录和账户。如果 Server 拒绝启动且只打印
  `private_path_acl_unsafe` 这样的类别，运行 `teamup-server verify --path <root>` 查看原因；
  `<root>` 是 Server 的目录，不是盘符根目录。
  管理员在未提升权限时创建的目录归该管理员的个人账户所有，因此即使之后收紧了权限条目，
  以另一个账户运行的 Server 仍会在那里被拒绝。迁移后仍归旧账户所有的用户配置目录也是如此。
  用 `icacls <parent> /setowner <account>` 把目录交给受信任的所有者。
  把目录交给自己以外的账户需要提升权限的命令行；只为这一条命令提升权限，执行后关闭该窗口。
  Windows 上的独立运维人员
  需同时安装 `teamup_server` 包；POSIX receiver 不需要。
  不要以提升权限运行 `provision`、`verify` 或 Server：它们创建的目录和文件可能归 `Administrators`
  而不是你的账户所有，仅所有者可访问的检查会拒绝它们。服务账户配置在具备
  “提升权限 + 第二账户”实测证据前暂缓，本文不将其列为受支持路径。
- **仅所有者可访问。** 只允许所有者 SID 访问；拒绝 `SYSTEM`、`Administrators`、
  `Users` 及其他任何 trustee，包括继承和仅继承的授权。DACL 缺失、为 null 或不可读、
  重解析点、额外硬链接和不支持的文件系统都按失败关闭处理。Server 在打开 SQLite 前验证，
  且绝不静默修复。
- **私有创建。** 每个私有根、暂存目录和归档都必须以批准的私有描述符创建；SQLite sidecar
  在创建时从已验证目录继承该访问权限。事后 chmod 或重写 ACL 不够。Windows 上 Python 的 `os.mkdir(mode=0o700)` 会授予
  `Administrators` 和 `OWNER RIGHTS`，因此实现必须用显式描述符创建。测试 fixture 同样适用。
- **所有打开数据库的命令。** `teamup-server`、`accounts`、`rotate-sync-generation`、`reconcile-restore`、`repair-ledger` 和
  `maintenance-notice` 在打开 SQLite 前验证目录、数据库、sidecar、维护通知存储和私有归档。拒绝时使用稳定
  错误类别，不打印原始路径。
- **已有部署。** 这是迁移，不是首次安装。顺序为：停止旧 Server 和所有写入方 → 用当前版本运行独立检查器
  （只从目标 release 的 tagged source 复制 `scripts/ops/check_windows_migration.py`，仅用标准库）→ 成功后安装新版本但不要启动
  → 运行 `provision --for-migration` → 逐源复查并只复制数据库文件 → 验证副本 → 启动新 Server。合成通知可读性检查属于验收，不写入生产数据。
  exit 2（不确定）或 exit 3（被阻止）会停止迁移，非空 WAL 或任何 rollback journal 也会停止。检查后留下的 0 字节 `-wal` 和 `-shm`（SHM 不一定为空）原地保留，不复制也不删除。检查器只针对主数据库运行；
  对 `<db>.maintenance-notices.sqlite3`，仅当文件不存在且无 sidecar 时跳过；出现孤立 sidecar、0 字节或不可读文件、
  任何 rollback journal、非空 WAL 或不确定状态即停止。用
  `teamup-server provision --path "%LOCALAPPDATA%\TeamUp-Server" --for-migration` 创建无首次安装 marker 的新根。
  以拥有者账户复制数据库和维护通知数据库，每次复制前检查实际文件及其 sidecar，只复制数据库文件，
  验证两份副本；合成通知可读性在验收中验证，不写入生产数据。再从新目录启动。restore 和迁移
  可以填充无 marker 的根；若存在 marker，必须先持久消费，否则拒绝。只要数据库记录过任何
  `artifact_path` 就暂不能迁移，即使现在已不再配置 `private_archive_dir`：数据库在 `artifact_path`
  中保存每个归档的完整路径，只复制数据库会把归档留在旧位置，移动归档又会破坏这些路径。此类迁移必须以明确的
  错误类别拒绝，并保留原文件；受影响的运维人员应在迁移获得支持前继续使用当前版本，并在安装新版本前检查是否存在
  已记录的路径。新副本可用前保留原文件，之后删除或安全保护旧副本，因为它仍是可读的私有数据。
- **安装 Windows 新版本之前。** 在仍使用当前版本时运行
  `python scripts/ops/check_windows_migration.py --db PATH`。它只读打开数据库，不打印路径，
  返回 `status: ok` 或带已记录归档路径数量的 `status: migration_blocked`。exit 2 表示不确定，停止；exit 3 表示被阻止，继续使用当前版本；exit 4 为 snapshot/restore 的 `published_unconfirmed`，检查目标且不得自动重试；
exit 5 为 serve 的 `shutdown_drain_timeout`，停止新写入并确认进程退出后再复制、恢复或重启。请把该检查写入 release notes。

- **发布。** 在目标目录内暂存私有临时文件，验证后用经过验证句柄的同卷 rename 发布，绝不替换已存在的名称。
  已存在的名称（包括重解析点）视为冲突。重新获取后再次校验身份；若目标无法重新验证，报告“已发布但未确认”。
  发布前检查或捕获失败时保留原文件，不留下部分目标；rename 之后保留目标以便检查。如果数据库已发布但随后清理暂存失败，
  保持 exit 0，stdout 不打印成功文本，只在 stderr 打印一条不含路径的警告，说明私有暂存被保留。若发布未确认，
  保持 exit 4 并打印同一警告。发布前失败保留原始错误。
- **范围。** 快照、恢复和 Native migration 单元使用同一检查。POSIX 的目录 FD 与 `os.link`
  仅保留在 POSIX；Windows 使用上述发布路径。Linux receiver、定时异地备份和更新服务在 v1
  仍仅支持 POSIX。

### 兼容性变化：Windows 启动拒绝

拒绝启动是 Windows 上新增的行为；POSIX 启动行为不变。已有 Windows 部署若目录权限过宽，
请按上面的“已有部署”步骤顺序执行。直接用旧目录启动新 Server 会被拒绝。

**测试。** 仅所有者可访问的单人目录可启动并响应一次 loopback 请求。所有者不匹配、`SYSTEM`、
`Administrators`、继承或仅继承授权、重解析点、额外硬链接和不安全 sidecar 均被拒绝。发布出的文件
通过同一检查，`accounts` 在不安全目录上拒绝且不创建任何文件。新的根和暂存目录在创建时即被检查，而不是 chmod 之后；已有部署的离线复制（含归档拒绝情形）也有测试。Windows 上完成快照/恢复往返；
Native `migration` 单元在 Windows 上运行。POSIX 套件保持不变。

备份是由运维人员按需启用的功能。TeamUp Server、Client 和 MCP 的安装与升级独立于备份任务。在线数据库保留在源主机，应用内由 Collaboration 负责访问。备份任务以数据库所有者的操作系统身份，通过 SQLite 在线备份 API 获取只读快照。

## 获取快照

在数据库主机上以数据库所有者身份运行以下命令。使用仅自己可访问的目录暂存快照。生产环境在内存中暂存。目标文件的父目录必须已存在，归当前操作系统用户所有，并禁止组用户和其他用户访问。

```sh
install -d -m 700 "$HOME/teamup-backup-staging"
python3 scripts/ops/snapshot_sqlite.py \
  /path/to/live/teamup.db \
  "$HOME/teamup-backup-staging/teamup-20261126T081500Z.sqlite3"
```

每次运行都使用新的目标路径。快照包含已提交的写入，包括仍位于 WAL（预写日志）中的写入。Server 的数据库始终使用 WAL 模式，命令复制的是它在开始复制那一刻的内容。因此 Server 繁忙时不会重新开始复制，Server 在复制期间也可以继续写入。如果 Server 的定期检查点恰好在此期间运行，Server 日志中可能出现 `A WAL checkpoint moved X of Y frames`。这没有危害，之后的检查点会处理其余部分。在线数据库保持原有日志模式。命令生成一个权限为 `0600` 的独立 SQLite 文件，完整性和外键检查通过后才发布快照。如果目标文件或关联的 SQLite 辅助文件已经存在，命令报错并保留原文件。无法查看其中某个文件时同样报错：只有系统明确回答“找不到”才算不存在（[#844](https://github.com/Jianyu010/TeamUp/issues/844)）。因此，如果目标文件名过长，加上 `-journal` 后超出文件系统的限制，命令也会拒绝。发布前捕获或验证失败时，命令以非零状态退出，目标路径上不会发布快照。若已发布但目标无法重新验证，命令报告“已发布但未确认”，保留目标并禁止自动重试；检查后再选择新的路径。

按生产数据管理快照。快照包含私聊和认证记录，只允许负责恢复的运维人员访问，并且只能通过已认证的 SSH 连接传输到备份主机。

## 验证恢复结果

1. 将快照复制到隔离恢复环境的私有暂存目录。核对记录的校验和，然后对恢复后的文件运行 `PRAGMA integrity_check` 和 `PRAGMA foreign_key_check`。预期分别返回 `ok` 和零条外键违规记录。
2. 创建一份可丢弃的工作副本，在隔离的运行配置下启动匹配版本的 TeamUp Server，只监听回环地址。使用获得授权的恢复身份，通过 TeamUp API 核对有代表性的房间和任务历史。
3. 记录恢复点和恢复耗时。保留原始备份，以便再次尝试。恢复后的服务重新向 Client 开放前，检查凭证、数据保留策略和待投递状态。

如果恢复操作发布了新的数据库文件，TeamUp 会在启动时检测文件变化并更新房间同步代次。如果在原文件上恢复数据，且文件身份保持不变，请在 Server 停止期间运行 `teamup-server rotate-sync-generation --db /path/to/teamup.sqlite3`，然后再让 Client 重新连接。上一代次的游标和持久化命令随后需要按房间同步契约进行恢复。如果恢复到私有房间分享令牌被兑换之前的时间点，已加入的成员会被移除且该分享会被撤销，但不会通知该成员；提升上线后请检查受影响的成员关系。

异地存储、每小时调度和告警的跟进记录见 [issue #88](https://github.com/Jianyu010/TeamUp/issues/88)。

## WAL 文件头损坏（#554）

SQLite 把最近的提交保存在数据库旁边的 `-wal` 文件里，等检查点（checkpoint）把它们复制进主文件。空闲的 Server 可能让已提交的数据在那里停留很久。如果这个文件的前 32 字节（WAL 文件头）没有通过 SQLite 自身的校验，SQLite 不会报错：它把整个 WAL 当作空文件，只使用主文件提供数据，并在最后一个连接关闭时删除 WAL。从那次关闭起，只存在于 WAL 中的提交就无法恢复了。

因此，拥有数据库的 Collaboration 每次构造时都会在第一次打开 SQLite 之前检查一次 WAL，所有平台都一样。这覆盖 `teamup-server` 以及 `accounts`、`rotate-sync-generation` 和 `reconcile-restore` 命令。`repair-ledger` 在打开数据库之前也会做同样的检查。

**何时拒绝打开。** 同时满足以下条件时，命令以 `database_wal_header_damaged` 类别失败：

- 主数据库文件非空，并且 WAL 中至少有一个完整的帧；
- 文件头没有通过会让 SQLite 丢弃 WAL 的校验：魔数、页大小或文件头校验和。校验和同时覆盖格式版本、检查点序号和两个盐值；
- 没有其他连接正在提供 WAL 中的帧；
- 文件头之后的帧里有主文件缺少的提交。帧从第一帧开始计算，只要后续的帧带有第一帧的盐值并延续它的校验和就算在内，到最后一个提交帧为止。这些帧提交的每一页，只要在已提交的数据库大小之内，都会与主文件中的同一页比较。

没有其他连接在提供 WAL 中的帧时（以 `database_wal_header_damaged` 拒绝的那一次查看就属于这种情况），检查不会向主文件或 WAL 写入任何内容（唯一的例外是主文件在检查期间被清空，见下文“检查期间主文件被替换”）。有活动连接时，它的被动检查点就是一次普通的检查点：可能把 WAL 中已提交的帧复制到主文件（活动连接本来也会这样做），但绝不会截断或删除 WAL。拒绝时不打印路径，命令行以退出码 2 结束。检查可能创建或重写 `-shm` 文件，SQLite 会根据另外两个文件重建它。

**没有主文件的 WAL。** 主文件不存在或为空，而旁边的 `-wal` 文件非空时，无论 WAL 文件头如何，都以 `database_uninitialized_with_wal` 拒绝。否则 SQLite 会删除这个 WAL，TeamUp 会在原处创建一个全新的空部署。两个文件都保持原样。在 Windows 存储守卫下，有两种拒绝发生得更早，无论是否存在 WAL：主文件不存在而本次打开不允许创建时，类别是 `private_path_database_missing`；已存在的零长度主文件，类别是 `private_path_database_uninitialized`。其他所有打开，无论是否启用守卫，得到的都是 `database_uninitialized_with_wal`。主文件在检查过程中消失而 WAL 仍然存在时也是如此。新数据库仍然可以正常启动：主文件不存在或为空，并且没有 WAL 或 WAL 为空时不会被拒绝；SQLite 在创建数据库的过程中也不会留下空主文件加非空 WAL 的状态。

**检查期间主文件被替换。** 为了统计帧数，检查会使用一个 SQLite 连接，而 SQLite 发现主文件为空时会删除它的 WAL。如果另一个进程在检查期间清空、删除或换掉了主文件，检查再次查看时 WAL 就可能已经不在了；此刻任何打开该路径的 SQLite 程序都会这样做。检查看到主文件为空时不会再去询问 SQLite，因此只剩下这次查看与 SQLite 自己查看之间的一瞬间。只有主文件仍是同一个文件并且非空时，消失的 WAL 才被视为活动连接正常关闭的结果。每次查看 WAL 的前后，检查都会各查看一次主文件，因此主文件在这之间发生变化时也按同样的规则处理，即使检查第一次查找 WAL 时它已经不在了。一旦另一个文件在一次完整的查看中出现在非空 WAL 旁边，被记住的文件就会换成它；因此，如果主文件在那次查看之前被换掉，而 WAL 在那之后被删除，启动会继续进行，这与在检查开始之前换掉文件的结果相同。不存在或为空的主文件不会被记住，所以另一个进程此刻正在创建的数据库不会被拒绝。旁边留有 WAL 时也是如此：主文件不存在或为空，而旁边的 WAL 非空（这种情况下启动本来会以 `database_uninitialized_with_wal` 拒绝），如果另一个进程在检查期间在该路径上创建了数据库，那个进程的 SQLite 会删除这个 WAL，启动随后在新数据库上继续进行。检查本身绝不会删除这个 WAL；结果与另一个进程恰好在启动之前运行相同，也无法与正常的创建区分开。“同一个文件”指设备号和 inode 号相同。因此有两种变化无法与正常关闭区分，这时启动会继续进行，而 WAL 中的内容已经丢失：一是主文件在那一瞬间内被原地截断并重写；二是在会重用 inode 号的文件系统（例如 ext4）上，主文件被删除后又以相同的 inode 号重新创建。之所以无法区分，是因为真正的正常关闭同样会重写主文件，所以不能要求它的大小或修改时间保持不变。这两种变化正是不受支持的原地复制。第三种变化的结果相同：主文件被移走，SQLite 自己查看的那一刻路径上是一个空的占位文件，随后原文件又被移回。这时 WAL 已经不在，而主文件就是最初看到的那个文件，所以启动会继续进行，而 WAL 中的内容已经丢失。在不报告文件索引的文件系统上（某些卷上的 Windows），文件身份只剩下“非空”：被清空或不存在的主文件仍然能被发现，被换掉的文件则不能。在其他所有情况下，以 `database_replaced_during_inspection` 拒绝打开：WAL 已经丢失，本次启动不会在原处初始化任何内容，只能从事故发生之前的快照恢复。这次拒绝之后，下一次启动看到的是该路径上当时存在的主文件，并且没有 WAL：可能是空文件，可能不存在，也可能是被换进来的那个文件。在 Windows 存储守卫不适用的情况下，为空或不存在的主文件就是一个新数据库。被换进来的文件则按原样打开：较旧的 TeamUp 数据库会被照常提供服务，好像什么都没有发生；其他 SQLite 数据库则会被加上 TeamUp 的表。因此，再次启动之前，要先停止向该路径写入的程序，并确认路径上是哪个文件。任何时候都不支持把文件原地复制到数据库路径上。要替换数据库，请停止 Server，并用 `restore_backup.py` 恢复到一个新目录（见[从已保存的备份恢复](#从已保存的备份恢复)）。

**检查无法完成时。** 如果文件头没有通过校验，而随后 SQLite 或操作系统在检查过程中出错，就无法得出结论，因此同样拒绝打开。SQLite 报告数据库忙或被锁定时，或者检查点锁被占用约五秒仍未释放时，或者文件在检查过程中连续三次发生变化时，类别是 `database_busy`；其他失败的类别是 `database_unreadable`，例如主文件不是数据库、WAL 无法读取，或者目录中无法创建 `-shm` 文件。在 Windows 存储守卫下，它们沿用原有的名称 `private_path_database_busy` 和 `private_path_database_unreadable`。WAL 文件存在但无法打开时，类别也是 `database_unreadable`。有一种失败不会中止检查：如果 SQLite 认为主文件已损坏（例如检查点被中断之后），就视为没有提供任何帧，由与 WAL 的比较来决定，所以这种情况报告为 `database_wal_header_damaged`。

**何时继续打开。** 文件头损坏本身不等于数据损坏。每次完整的检查点之后重新开始写 WAL 时，SQLite 都会原地重写文件头；如果在写入过程中断电，留下的文件头就通不过校验和。这时文件里的每一帧都已经在主文件中，丢弃 WAL 不会丢失任何数据，拒绝反而会让一个健康的数据库无法启动。以下情况会继续打开：

- WAL 不存在、为空或不足一帧，或者文件头通过校验；
- 文件头未通过校验，但它后面每一个已提交的页都已经在主文件中，例如重新开始写 WAL 时被中断；
- 另一个连接正在提供 WAL 中的帧。这时 SQLite 通过那个连接的共享索引读取 WAL，而不是通过文件头。为了判断这一点，检查会打开数据库并执行一次被动检查点（passive checkpoint），它会报告 SQLite 当前提供多少帧。没有活动连接时，SQLite 的计数为零，检查点不移动任何数据；有活动连接时，这就是一次普通的检查点。只有大于零的计数才被当作存在活动连接。检查点报告“忙”时没有计数，也不能说明任何问题，因为同一时刻运行的另一次检查也会持有同一把锁；这时检查会等待并重新询问。用于检查的连接在关闭时不会执行检查点，也不会删除 WAL；
- 比较结束时文件头已经恢复可读，因为当时有写入方正在重写它。

**局限。** 这项检查只能发现文件头损坏。

- 文件头可读时，其后某一帧的损坏在 SQLite 和这项检查看来，都与写入被中断后留下的未完成尾部一样。该帧及之后的所有帧会被丢弃，不会报错。
- WAL 丢失，或者被换成一个文件头可读的旧 WAL，都无法检测。
- 第一帧的校验和依赖文件头，所以文件头损坏时无法验证第一帧，只能按原样采用。如果损坏还波及第一帧或后面的帧，参与比较的帧就会变少。结果可能是拒绝，也可能是继续打开，两者都不能证明 WAL 里原来有什么。
- 文件头通过了校验，但与后面的帧不匹配（盐值不同）时，SQLite 同样会丢弃这些帧。这也是重新开始写 WAL 之后的正常状态，所以会继续打开。以这种方式被重建或替换的文件头无法检测。
- 有活动连接时继续打开，依赖于那个连接一直保持到本次打开。如果它在检查和打开之间的瞬间没有执行检查点就结束了（崩溃，或者它是只读连接），本次打开就成为第一个连接，SQLite 会使用文件头。
- 活动连接刚刚重新开始写 WAL 时，如果文件头在该连接的第一次提交进入共享索引之前损坏，即使连接仍然存活也会被拒绝。这种拒绝是暂时的：提交进入索引之后就会继续打开。
- 被截断到不足 32 字节的 WAL 已经失去了它的帧，没有内容可供比较，所以会像空 WAL 一样打开。
- 校验和有效但格式版本未知的文件头交给 SQLite 处理，SQLite 会用自己的错误拒绝打开。
- 只有 Collaboration 执行这项检查。`snapshot_sqlite.py`、`sqlite3` 命令行工具和其他 SQLite 程序仍然把文件头损坏的 WAL 当作空文件。快照会漏掉这些提交且不报错；以可写方式打开数据库的程序会在关闭时删除 WAL。
- 正常路径只读 32 字节。文件头不可读时，检查每次从两个文件各读一页，并为 WAL 的每一帧保留一条很小的记录，所以内存占用不随数据库增大。它要为每一帧计算校验和，耗时与 WAL 的大小成正比。在 POSIX 上，它每读过一个不同的主文件，就会让一个描述符保持打开直到进程退出（同一路径上被替换的文件会再算一次），因为关闭它会释放进程内所有 SQLite 连接持有的锁。
- 只有在文件保持不变时，拒绝的结论才成立。如果损坏文件头的存储设备还在改动文件，结果也可能改变。

**恢复。** TeamUp 不会修复 WAL，不会主动删除它（SQLite 在检查期间可能删除它的唯一情形见上文），也不会替你做选择。

1. 保持 Server 停止。不要用 `sqlite3` 命令行工具、快照命令或任何其他工具打开数据库。
2. 把主文件和 `-wal` 文件一起复制到一个新的私有目录，不要复制 `-shm` 文件。保持原文件不变，只在副本上操作。
3. 选择要恢复服务的数据，并在任何 Client 重新连接之前按[验证恢复结果](#验证恢复结果)验证：
   - **事故发生之前最近一份已验证的快照。** 按常规流程恢复。快照之后的写入会丢失。文件头损坏之后才生成的快照不可用：快照命令仍然把这样的 WAL 当作空文件，漏掉其中的提交并报告成功（[#755](https://github.com/Jianyu010/TeamUp/issues/755)）。因此，在这对文件仍有疑问期间不要对它做快照。在接收端用 `systemctl --user stop teamup-backup.timer` 停止定时拉取，直到事故处理完毕，并选择 `manifest.json` 早于第一次拒绝的那一代备份。
   - **只用主文件。** 在这对文件的第二份副本里，把 `-wal` 文件移出目录，但不要删除。主文件打开后不包含只存在于 WAL 中的提交。它还可能不一致：被中断的检查点会留下新旧页面混杂的状态，只有 WAL 才能补全。这份副本必须通过 `PRAGMA integrity_check` 和 `PRAGMA foreign_key_check`。任何一项失败都不要用它提供服务，改用快照恢复。两项都通过后，把这种情况当作恢复到较早的时间点：按该节所述更新同步代次，并在提升上线前[用账本对账](#在提升上线前对账回滚后仍须保留的安全决策316)。
   - **修复文件头。** TeamUp 不提供修复工具。帧数据可能仍然完好，如果丢失的提交很重要，请保留原始的这对文件，交给专业人员处理。
4. 在重新信任这块存储之前，先查明是什么损坏了文件。

## 无法读取的数据库文件（#781）

WAL 检查之后，Collaboration 会打开数据库并把表结构更新到当前版本。这第一次打开过程中 SQLite 报告的失败同样以类别拒绝，所有平台都一样，覆盖的命令也相同：`teamup-server` 以及 `accounts`、`rotate-sync-generation` 和 `reconcile-restore` 命令。拒绝时只输出类别，不输出路径，命令行以退出码 2 结束。类别就是 WAL 检查已经使用的那两个。类别取决于 SQLite 的结果码而不是错误消息，无论失败发生在这次打开的哪一步，包括表结构迁移：损坏的页面通常正是在那里被读到的。迁移中的其他失败，例如 SQL 错误或并非来自 SQLite 的错误，不属于拒绝，保留其原有的错误。

- `database_unreadable`：SQLite 无法打开主文件或它的 `-wal`、`-shm`、`-journal` 文件，在读写其中某个文件时报告 I/O 错误，或者认定主文件不是数据库或已经损坏（SQLite 的“unable to open database file”“file is not a database”和“database disk image is malformed”）。因此这个类别涵盖两种不同的情形。一种是数据库已损坏或根本不是数据库：数据库路径上是一个文本文件、被截断的数据库、全零的文件、启动时读到的损坏页面。另一种是数据库可能完好，只是 SQLite 无法访问它：路径上是一个目录或其他不是普通文件的对象（这种情况在询问 SQLite 之前就被拒绝），Server 的账户无权打开主文件或 `-wal`、`-shm`、`-journal` 文件（例如另一个账户运行 `sqlite3` 命令行工具后留下的 `-shm` 文件），或者遗留的 `-journal` 文件所在的目录该账户无权写入。
- `database_busy`：SQLite 按自身约五秒的锁等待之后仍然报告数据库忙或被锁定，因为另一个进程持有写锁。这种拒绝是暂时的：等那个进程结束后重新启动即可。

在 Windows 存储守卫下，它们沿用原有的名称 `private_path_database_unreadable` 和 `private_path_database_busy`。

TeamUp 不会修复或删除这个文件，它自己的改动也会被回滚：被拒绝的启动不会提交 TeamUp 的任何内容。SQLite 不认可为数据库的主文件不会被写入，它逐字节保持原样，除非旁边有一个含有已提交帧的 `-wal` 文件。这时 SQLite 可能从 WAL 而不是主文件读到数据库文件头，下文所述的检查点同样会作用于这个文件：WAL 中的页面被写到它上面，WAL 被删除。

不过，只要 SQLite 能从主文件或 WAL 读出数据库文件头，它自身的恢复机制仍可能在这次被拒绝的打开过程中运行，任何打开该路径的程序都会触发同样的行为。因此文件可能与启动之前不同：

- 含有已提交帧的 `-wal` 文件可能在被拒绝的连接关闭时被执行检查点。其中的提交随之被复制进主文件，主文件会改变并可能变大，`-wal` 和 `-shm` 文件被删除。检查点不会移除 SQLite 能读到的任何提交：与上文的文件头损坏不同，这种拒绝之后消失的 WAL 是被合并了，而不是被丢弃了。该节的一条局限在这里和任何一次打开时一样成立：文件头可读但其后某一帧损坏时，对 SQLite 来说 WAL 到此为止，这一帧及之后的所有帧都会被丢弃，且不报错。
- 被中断的写入者留下的回滚日志会被回放到主文件中，撤销该写入者未完成的事务，SQLite 在任何一次打开时都会这样做。如果之后无法删除这个日志文件，它会留在原处。
- 曾被切换出 WAL 模式的数据库会在失败之前被切换回来，这会改写文件头中的日志模式和变更计数。
- 任何情况下 `-shm` 文件都可能被创建或改写，主文件不是数据库时也一样。SQLite 会根据其他文件重建它。在 Windows 存储守卫下，只读检查可能在数据库旁边留下一个零字节的 `-wal` 文件和一个 `-shm` 文件。

**局限。**

- 只检查启动时读到的内容。启动时没有读到的页面即使损坏也不会被发现：Server 会正常启动，失败要等到之后某个操作读到那一页时才出现。完整的检查是在副本上运行 `PRAGMA integrity_check`（见[验证恢复结果](#验证恢复结果)）。
- 在不适用 Windows 存储守卫的地方，一个有效但不属于 TeamUp 的 SQLite 数据库不会被拒绝：它会被打开，并被加上 TeamUp 的表，如“检查期间主文件被替换”所述。是否在所有平台上都拒绝它，仍是一个未决的设计问题（[#781](https://github.com/Jianyu010/TeamUp/issues/781)）。
- 其他失败目前还没有类别，命令会以底层错误结束：数据库文件或目录不可写（SQLite 的“attempt to write a readonly database”），以及 `--db` 路径所在的目录不存在。

**从 `database_unreadable` 恢复。** 恢复快照是最后一步，而不是第一步：仅凭这个拒绝并不能说明数据已经损坏。

1. 保持 Server 停止，不要向该路径写入任何内容。
2. 确认 `--db` 指向的就是你要用的文件。路径写错而指向了别的文件是最简单的原因，这时没有任何数据损坏。
3. 检查主文件、它旁边的每个 `-wal`、`-shm`、`-journal` 文件以及所在目录的类型、所有者和权限。主文件必须是普通文件，Server 的账户必须能读写所有这些文件，并且能在该目录中创建文件。如果有问题，在不改动任何文件内容的前提下纠正它，然后重新启动。这种情况下没有任何数据损坏，也不需要恢复。
4. 如果仍然被拒绝，把主文件连同此刻它旁边的每个 `-wal` 和 `-journal` 文件一起复制到一个新的私有目录。被拒绝的启动之前存在的 `-wal` 文件可能已经不在了，因为 SQLite 已按上文所述把它合并进主文件；这是正常的。保持原文件不变，只在副本上操作。
5. 用 `restore_backup.py` 把最近一份已验证的快照恢复到一个新目录（见[从已保存的备份恢复](#从已保存的备份恢复)），并在任何 Client 重新连接之前按[验证恢复结果](#验证恢复结果)验证。快照之后的写入会丢失。不支持在原处把文件复制到数据库路径上。
6. 在重新信任这块存储之前，先查明是什么损坏了文件。

## 定时异地备份

选择配有持久存储的独立 Linux 主机作为接收端。接收端主动通过 SSH 连接运维人员指定的源主机，并把快照保存在接收端的本地备份目录。由运维人员安装并启动接收端定时器后，才会定期拉取。主机地址、数据库路径和 SSH 凭证写入部署本地配置，配置保存在 Git 仓库之外。

为接收端配置专用 SSH 密钥，限制它只能在源服务器上运行分派程序。分派程序只接受配置中精确匹配的源名称，以相应数据库的所有者身份运行采集命令，禁止使用 shell、转发和任意路径。每次采集都在仅该用户可访问的内存目录中生成独立快照。SSH 响应通过标准输出传回快照，通过标准错误输出一行 `TEAMUP_BACKUP_SHA256 <hex>`。如果 Server 使用对账账本，响应还包含[账本副本](#备份对账账本897)：在标准输出中位于快照之后，并在标准错误输出中多一行。若退出状态为非零，整份响应无效。

接收端先核对每个来源的快照摘要，再发布一组带时间戳的备份和相应回执。单次运行失败时，仍可使用先前的备份。通过定时器每小时从已配置的来源拉取备份。最近 7 天内的每组备份都保留，之后到第 30 天为止，每个 UTC 日只保留当天最新的一组。超过 2 小时无新备份时应能检测到。接收端的目录仅限授权人员访问，恢复命令在隔离的恢复环境中运行。接收端以 SQLite 文件保存数据库副本，以 JSON Lines 文件保存账本副本。

### 安装备份源命令

1. 将 `snapshot_sqlite.py`、`capture_backup.py` 和 `dispatch_backup.py` 一起安装到 root 所有的目录，例如 `/usr/local/libexec/teamup-backup`。创建专用 SSH 账号，锁定密码，并为其设置一个空的、归 root 所有的主目录。只为这个账号安装备份接收端的公钥。
2. 将允许访问的备份源写入归 root 所有的 JSON 文件，例如 `/etc/teamup-backup/sources.json`。为每个源名称指定现有数据库所有者和配置中的数据库路径。将示例中的来源名、所有者和路径替换为本地部署的值。`ledger` 是 Server 通过 `--reconciliation-ledger` 使用的文件；如果 Server 不带该选项运行，则填写 `"none"`。`teamup_server` 是已安装版本的命令（[详情](#备份对账账本897)）。

   ```json
   {
     "primary": {
       "owner": "teamup-primary",
       "database": "/srv/example-teamup/primary.sqlite3",
       "ledger": "/srv/example-teamup/primary-reconciliation.jsonl",
       "teamup_server": "/srv/example-teamup/current/.venv/bin/teamup-server"
     },
     "secondary": {
       "owner": "teamup-secondary",
       "database": "/srv/example-teamup/secondary.sqlite3",
       "ledger": "none"
     }
   }
   ```

3. 在 `authorized_keys` 中给接收端公钥加上 `restrict,command="/usr/bin/python3 /usr/local/libexec/teamup-backup/dispatch_backup.py /etc/teamup-backup/sources.json"` 前缀。为专用账号按备份源逐一设置精确匹配的 sudo 规则，安装前用 `visudo -cf` 检查该文件。此账号只需这些 sudo 规则。

   ```sudoers
   teamup-backup ALL=(teamup-primary) NOPASSWD: NOSETENV: /usr/bin/python3 /usr/local/libexec/teamup-backup/capture_backup.py --source /srv/example-teamup/primary.sqlite3 --ledger /srv/example-teamup/primary-reconciliation.jsonl --teamup-server /srv/example-teamup/current/.venv/bin/teamup-server
   teamup-backup ALL=(teamup-secondary) NOPASSWD: NOSETENV: /usr/bin/python3 /usr/local/libexec/teamup-backup/capture_backup.py --source /srv/example-teamup/secondary.sqlite3 --ledger none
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

### 备份对账账本（#897）

数据库副本里没有它之后做出的决策。因此，如果 Server 带 [`--reconciliation-ledger`](#在提升上线前对账回滚后仍须保留的安全决策316) 运行，定时备份会为每份数据库副本同时保存一份账本。对于不带账本运行的 Server，一切不变：文件、清单和 SSH 响应都与以前相同。

**一次备份做什么。** 采集命令先生成数据库快照，之后才复制账本；复制时持有账本的共享锁，并且只取完整的行。两者之间做出的决策会在账本副本里，恢复时会应用它。然后，采集命令在其私有临时目录中，用这两份副本对快照运行 `teamup-server reconcile-restore`。这就是恢复测试：由 Server 自己的版本判断两者是否匹配。对正在使用的数据库和账本只读不写。

接收端把账本副本保存为 `<source>.reconciliation.jsonl`，权限为 `0600`，放在 `<source>.sqlite3` 旁边，并核对其 SHA-256。`manifest.json` 中该来源的 `ledger` 条目记录文件名、摘要和大小，这样的清单 `version` 为 2。两个文件在同一个备份目录里，该目录通过一次重命名发布，也作为整体删除。中断的运行不会发布任何内容。

**采集命令如何得知账本。**

1. `sources.json` 中该来源的 `ledger` 设置：账本的绝对路径，或 `"none"`。
2. 该数据库正在运行的 Server 的参数，从 `/proc` 读取。只考虑属于数据库所有者的进程。

如果两者都有答案，它们必须一致。如果都没有答案，例如 Server 已停止，或者其启动方式无法被采集命令识别，备份源绝不会假定没有账本，而是发送 `unknown`：

- 如果设置了 `teamup_server`，采集命令会用一个空账本对快照运行 `reconcile-restore`。该命令会拒绝已经应用过隐藏房间决策的数据库。此时问题为 `needed`，任务失败。
- 如果这个测试无法运行，问题为 `untested`，任务同样失败。
- 否则任务给出警告并成功，清单中保留 `unknown`。没有设置 `teamup_server` 时，含有这类决策的数据库也只会得到这个结果，因为只有 Server 自己的版本才能判断。其他决策（例如停用账号）不会在数据库中留下这样的标记。
- 如果上一组备份有账本，接收端会改为报告 `not_sent`，任务失败，直到备份源发送账本或设为 `"none"`。

因此，请为每个来源设置 `ledger`。设为 `"none"` 也会消除警告。[示例](#安装备份源命令)中两种写法都有。

`teamup_server` 是已安装版本的命令，用于恢复测试。采集命令不会为此运行其他程序：从 `/proc` 读到的内容只用来得知正在运行的 Server 使用哪个账本。因此，有账本而没有设置 `teamup_server` 时，结果为 `untested`，任务失败。每项设置都会给采集命令增加一个参数，因此该来源的精确 sudo 规则必须以相同的参数、按此顺序结尾：`--timeout-seconds N`、`--ledger PATH`、`--teamup-server PATH`。

**账本失败时。** 数据库副本仍会发布，因为有总比没有好。随后 `pull` 服务会失败，两个检查服务也会失败，直到之后有一组完整的备份。清单和错误信息会指出问题：

| 问题 | 含义 | 处理方法 |
| --- | --- | --- |
| `missing` | 账本文件不存在。 | Server 在第一次决策时才创建它。如果是新账本，请以 Server 的用户身份创建一个权限为 `0600` 的空文件。如果账本里曾有决策，请找回那个文件。 |
| `unreadable` | 数据库所有者无法读取它，它不是普通文件，或者一直被锁住。 | 更正路径或权限。 |
| `incomplete` | 最后一条记录不完整。副本包含它之前的完整行。 | 此时 Server 会拒绝新的决策。按[下文](#在提升上线前对账回滚后仍须保留的安全决策316)恢复账本。 |
| `not_copied` | 复制失败，例如备份源的临时目录或接收端的磁盘已满。只要空间足够存放数据库和很小的清单，接收端就会发布数据库。 | 释放空间。 |
| `differs` | 设置与正在运行的 Server 指向不同的账本，或者两个正在运行的 Server 指向不同的账本。如果正在使用的账本只有一个，副本就是它。 | 更正 `sources.json` 或服务。 |
| `refused` | `reconcile-restore` 已运行，并指出账本已损坏、属于另一个部署，或缺少数据库中的决策。 | 按下文把两者恢复到私有目录，命令会输出原因。 |
| `needed` | 不知道 Server 使用哪个账本，而 `reconcile-restore` 不接受该数据库配空账本。 | 为该来源设置 `ledger`。 |
| `untested` | 恢复测试无法运行或没有得出结论：没有设置 `teamup_server`，命令无法运行或因其他原因失败（例如临时目录已满），或者时间已用完。 | 为该来源设置 `teamup_server`，并确认数据库所有者能运行它。释放临时目录的空间，或同时调高 `timeout_seconds` 和接收端的 SSH 时限。 |
| `not_sent` | 之前的备份有账本，而备份源现在没有发送。 | 为该来源设置 `ledger`：填写路径；如果已去掉该选项，则填写 `"none"`。 |

备份源的时限同时涵盖快照、传输和恢复测试。如果同一天较新的一组备份账本不完整，而较旧的一组完整，保留策略会留下较旧的一组。

**安装。** 先更新接收端，再更新备份源。旧版接收端会拒绝任何提到账本的响应，先前的备份仍会保留。旧版备份源不发送账本，也无法说明这一点。两端都更新后，执行一次拉取，并确认 `manifest.json` 中有 `ledger` 条目。

**用两者恢复。** 使用同一组备份的两个文件和两个摘要：

```sh
python3 "$HOME/.local/lib/teamup-backup/restore_backup.py" \
  --snapshot /path/to/generation/primary.sqlite3 \
  --sha256 "$SNAPSHOT_SHA256" \
  --destination /path/to/private-restore/teamup.db \
  --ledger /path/to/generation/primary.reconciliation.jsonl \
  --ledger-sha256 "$LEDGER_SHA256" \
  --ledger-destination /path/to/private-restore/reconciliation.jsonl
teamup-server reconcile-restore \
  --db /path/to/private-restore/teamup.db \
  --ledger /path/to/private-restore/reconciliation.jsonl
```

`restore_backup.py` 先核对两个摘要，最后才发布数据库，因此恢复出的数据库旁边一定有它的账本。中断的运行可能只留下账本，但绝不会只留下数据库。只有在 `reconcile-restore` 成功后才能启动 Server，并用 `--reconciliation-ledger` 指向恢复出的账本。在 Windows 上，账本与数据库遵守同样的[存储隐私规则](#windows-主机492)：保存的副本和目标目录都必须仅限你的账户访问。

如果正在使用的账本仍然完好，请改用它，因为它更新。只恢复数据库，再用该账本对账。此时命令会提醒你备份中有一份账本。账本副本之后做出的决策会随磁盘丢失，快照之后的数据库写入也是如此。

### 在提升上线前对账回滚后仍须保留的安全决策（#316）

运行 `teamup-server` 时配置 `--reconciliation-ledger /path/to/reconciliation.jsonl`（存放在 SQLite 数据库文件之外），以便在数据库被备份替换后，仍能保留最精简、不含消息正文的决策记录（私有房间关闭及原始 24 小时到期时间、账号停用、成员关系撤销以及邀请核销或撤销）。每条记录绑定数据库的 `deployment_id`，带连续序号、SHA-256 校验和并执行 `fsync`。

请把账本存放在支持可靠文件锁的可信本地文件系统中，并使用普通文件。共享账本的所有进程必须属于同一部署，并遵守相同的加锁协议。升级、恢复、提升上线或替换文件前，请停止所有写入进程。文件打开期间禁止轮换账本。不支持网络共享或绕过文件锁的写入方式。

每次追加都在同一个独占文件锁内验证账本并分配下一个序号。读取进程遵循相同的加锁协议。POSIX 使用 `flock`，每个写入实例首次追加时均要求文件系统支持目录同步，并且直到根目录的各级父目录均可读，升级后沿用现有账本时也一样。目录同步失败会阻止本次追加，下次追加时重新同步。Windows 对读取和写入均使用独占字节范围锁，超时即报错。Windows 会刷新文件，但没有通用的目录刷新接口。

每次追加都要验证此前的全部记录，若账本长度为 n 字节，复杂度为 O(n)。在线写入安全决策时，可能已在 SQLite 写事务中，此时获取账本锁，验证并同步文件。恢复时先读取账本并释放账本锁，再开始 SQLite 写事务。持有账本锁时不得等待 SQLite。两处存储分别提交，如果数据库随后回滚，账本中可能已持久化数据库中尚未生效的安全决策。

追加时须提供支持的决策类型、字符串时间戳和 JSON 对象。各层键名都必须是字符串，所有值经 JSON 编解码后必须保持不变，数字必须为有限值。输入无效时，写入记录前会报验证错误。写入端在追加前会验证实际写入的序列化记录，并返回解析后的快照。

每条记录都必须以换行符结尾。若一次写入的字节数不足，写入进程会在持锁期间继续写完。写入或同步错误（例如磁盘已满）会导致操作失败，写入进程会在释放锁之前把账本截回原来的长度，因此可以重试该决策。如果截回也失败，或者文件末尾不是本次追加写入的内容，错误信息会同时说明两个问题：请停止写入并验证账本，然后再重试。如果中断发生在同步完成之后、正在释放锁时，操作虽然失败，完整的记录仍会保留。这是安全的：此时账本领先于数据库，恢复时会应用该决策。重试该操作会为它再追加一条记录。进程在追加期间被强制终止时，仍可能留下残缺记录。若存在残缺或缺少末尾换行符的记录，系统将阻止继续追加、Server 启动和提升上线。错误信息会给出下面介绍的 `teamup-server repair-ledger` 命令。如果是其他损坏，请使用经验证的完整账本恢复，确保保留所有已有的安全决策。

#### 修复末尾缺少换行符的一行（#904）

Server 在追加期间被强制终止时，账本的最后一行可能缺少换行符。请停止 Server，然后查看这一行：

```sh
teamup-server repair-ledger --db /path/to/teamup.db --ledger /path/to/reconciliation.jsonl
```

这条命令既不更改账本，也不更改数据库。它会验证每一个完整的行，检查账本是否包含数据库已应用的每条隐藏房间决策，并显示缺少换行符的行及其位置、大小和 SHA-256。如果没有这样的行，它会说明无需处理。如果存在其他损坏，或者 Server 或其他程序正打开着数据库，它会拒绝执行。

处理方法取决于这一行的内容，输出会说明属于哪种情况：

- **只有记录的一部分：移除。** 如果是追加期间进程被终止或断电造成的，该决策从未提交。如果文件是后来才损坏的，例如磁盘故障或复制不完整，这一行可能是某条已提交决策的残余，此时请改用完整的账本副本。
- **记录完整，只缺少换行符：补全。** 该决策可能已经提交。多出一条记录只是重复一个已经作出的决策，而丢失一条记录则可能使决策失效。因此 `--remove` 始终拒绝移除这样的行。
- **条目完整，但当前版本不认识：** 它由更新的版本写入。当前版本既不移除也不补全它。请重新安装那个更新的版本，并运行它的 `repair-ledger`。

传入刚才显示的 SHA-256，即可补全或移除这一行：

```sh
teamup-server repair-ledger --db /path/to/teamup.db --ledger /path/to/reconciliation.jsonl --finish <sha256>
teamup-server repair-ledger --db /path/to/teamup.db --ledger /path/to/reconciliation.jsonl --remove <sha256>
```

`--finish` 恰好追加缺少的换行符并同步文件。`--remove` 会先把这一行保存到账本旁边的新文件 `<账本文件名>.removed-<位置>-<SHA-256 的开头>`，只有所有者可以读取，并且绝不覆盖已有文件。然后它恰好截去这些字节。在 Windows 上，新文件沿用账本所在文件夹的访问权限；如果该文件夹不是[仅限你的账户访问](#windows-主机492)，`--remove` 会拒绝执行，且不做任何更改。两者都在账本的锁内进行。如果这一行已经不是刚才显示的那一行，则不做任何更改。完整的行绝不会被移除。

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

如果账本缺失、不可读、损坏、在某个条目中间被截断，或与目标 `deployment_id` 不匹配，对账命令会返回非零退出码并阻止提升。如果[清理已到期私有房间所需](room-archive.md#purge-in-bounded-batches-824)的索引缺失且无法创建，或者不正确（例如是部分索引或建在别的列上），同样会阻止提升；此时命令不会应用任何决定。如果账本恰好在某个条目的结尾处被截短，或者被清空，它仍然能通过校验，丢失的条目不会被重放。命令在两种情况下会发现问题：对它接受的每一份空账本，它都会发出警告；如果账本缺少数据库已经应用的某条[隐藏房间决定](#隐藏房间需要对账账本795)，或者账本为空而数据库里还有未清除的隐藏房间，它会拒绝。其他被截短的账本不会被发现。校验通过后，对账会幂等地重放快照之后的全部决策、保持私有房间原始到期时间、清理已到期私有房间、拒绝已停用账号/已撤销成员关系和邀请、轮换同步代数、失效旧命令回执，并写入持久化对账证明。

如果快照中的房间仍为公开状态，但已校验的账本记录了同一房间转为私有后关闭的事件，恢复时以账本为准。对账会恢复私有状态、原始关闭时间和生产副本到期时间，关闭通知也使用原始到期时间。重复对账不会重新开放房间或延长保留期。 每个私有房间独立记录关闭事件。对允许恢复的房间，账本还会记录关闭时的受信账号 ID。如果旧账本没有这些 ID，而快照中的房间仍处于活动状态，对账后房间将保持关闭，且无法重新激活。

#### 恢复时会重放哪些移除

一条 `membership_revoked` 只终止其 `membership_id` 所指的那一次成员关系。成员重新加入后会得到新的成员关系和新的 ID，旧条目与它无关（#825）。对每条记录，恢复会查看快照中该房间、该成员当前的成员关系：

| 快照中的情况 | 恢复的处理 |
|---|---|
| 没有成员关系 | 不做任何事。备份之后的加入不会恢复。 |
| 正是条目所指的成员关系 | 终止它。账本先于数据库写入，因此事务失败后留下的条目也会这样处理。 |
| 另一次成员关系，且能证明条目更早 | 保留。该成员在备份之前已经重新加入。 |
| 另一次成员关系，且它有自己的条目 | 由它自己的条目决定。 |
| 另一次成员关系，但没有上述证明 | 终止它，并报告该成员。这次移除可能晚于备份。 |

只有账本和快照为同一个行为写下的相同值，才能证明条目更早：

- **移除本身。** 房间日志中的 `member_left` 具有相同的 `membership_id`，且其 `at` 与条目的 `revoked_at` 完全相等。一次移除只读取一次时钟，并把该值写入两处。
- **之后的准入。** 该成员接受了进入此房间的邀请，账本以相同的邀请 ID 和时间记录了这次接受，它在账本中位于移除之后，并且邀请是在移除之后签发的。
- **更早的一次对账。** 快照按摘要记录了它已经与此账本对账到该条目或其后的条目。

除此之外都不算证明。尤其是，快照知道同一成员关系曾经结束，并不能证明什么：如果其间曾用更旧的备份提供服务，条目可能来自那一段历史，此时移除必须生效。移除与接受邀请的先后来自账本，从不来自时钟。只有“邀请是否在移除之后签发”取自时钟。如果在接受邀请与移除之间时钟被调回，之后又未经对账就用接受邀请之前的备份提供服务，该成员可以再次接受同一份邀请。此时邀请看起来晚于移除，成员会被保留且不会被报告。该成员确实是在移除之后重新加入的，但用的是移除之前签发的邀请。

即使时钟精度较低，相等的时间也不会造成误判。一次成员关系在一个数据库中只结束一次。具有相同成员关系 ID 的第二个条目，要么是提交失败后重试的同一决定，要么来自该数据库的另一份备份，而那中间必然经过一次恢复和一次 Server 启动。只有把时钟调回到完全相同的微秒，两者才可能相等。

以下情况缺少证明，该成员会被移除并报告：

- 成员没有通过有记录的邀请重新加入（公开房间和隐藏房间通常如此），并且移除由此规则之前的版本写入：那些版本读取两次时钟，两处时间因此不同。账本格式没有变化，只是房间日志的 `at` 现在采用相同的值。
- 同样的重新加入方式，而房间日志此后已被清理。
- 移除在提交失败后重试过，之后成员不经邀请重新加入。失败的那次在数据库中没有留下痕迹。
- Server 曾有一段时间没有带 `--reconciliation-ledger` 运行，或者曾未经对账就用备份提供服务。

输出会在 `members_to_check` 中列出这些成员：

```json
"members_to_check": [{"room_id": "…", "member_id": "…"}]
```

这些成员已从恢复后的房间中移除。请逐个核对，并重新邀请应当留在房间里的成员；公开房间也可由成员自行加入。该列表只输出一次：再次运行时已没有可移除的成员；无论再次运行，还是从此数据库之后的备份恢复，都不会再次移除重新受邀加入的成员。

停用的账号和已终结的邀请不需要这样的规则。已停用账号的名称和 ID 不会再次使用，新邀请也有新的 ID。

备份和恢复命令在 TeamUp Server 和 Client 之外运行，独立于应用版本部署。

### 恢复会撤销哪些操作（#821）

账本并不记录所有终止访问权限的决定。从较早的备份恢复时，即使账本完整，下列操作也会失效。请在 Server 重新启动前，查明其中哪些发生在备份之后，并重新执行。

| 恢复后失效的操作 | 如何重做 |
|---|---|
| 修改或重置密码。旧密码重新可用；因改密而终止的会话在到期前也重新可用。 | 在 Server 启动前运行 `teamup-server accounts --db PATH reset-password USERNAME`。 |
| 撤销授权：控制台、账号管理、Server 更新、维护、日志或聊天记录。 | 在 Server 启动前运行对应的 `accounts` 命令，例如 `revoke-console USERNAME`。 |
| 释放绑定或接管绑定。先前会话的令牌重新可用。 | 再次释放或接管绑定。 |
| 停用成员身份（retire）。该成员及其令牌重新有效。 | 再次停用该成员身份。 |
| 将房间改为私有。房间恢复为公开，任何人都可以加入。已关闭的私有房间不受影响，因为账本记录了关闭操作。 | 再次将房间改为私有。 |
| 将账号移出房间的受信任账号。该账号重新受信任。将账号移出隐藏房间的列表则有记录。 | 再次移除该账号。 |

后四项需要 Server 处于运行状态。请先完成这些操作，再让其他人恢复使用。

**离线停用账号。** 通过管理控制台停用账号时，账本会留下记录。本地命令只有在指定 Server 所用的账本时才会记录：

```sh
teamup-server accounts --db /path/to/teamup.db --ledger /path/to/reconciliation.jsonl disable USERNAME
```

请以 Server 的运行用户执行。该命令与 Server 一样，先写账本，再写数据库。账本文件必须已经存在。未指定 `--ledger` 时，如果数据库表明该部署使用账本（其中有隐藏房间的决定，或曾在恢复后对账），命令会拒绝执行。其他情况下命令无法判断，因此会停用账号并输出警告。以这种方式停用的账号没有账本记录，从较早的备份恢复后会重新启用。请加上 `--ledger` 再次运行命令来补写记录。以前停用的账号也可以这样补写；已停用且已有记录的账号，命令不会重复写入。其他 `accounts` 命令都不会写入账本，因此会拒绝 `--ledger`。

### 隐藏房间需要对账账本（#795）

[隐藏房间](room-visibility.md)只有 `visible_to` 列表中的账号才能找到。对账账本为每个这类房间的创建保存一条记录（`visible_to_trusted`）；此外，有两种决定只记录在账本里：把账号移出列表（`visible_to_revoked`），以及把成员移出房间时设置的重新加入限制（`visible_to_fenced`）。更早的快照里没有这些决定，不带账本恢复会让这些账号重新进入房间。

- **首次安装请按以下顺序进行。** 隐藏房间之前的版本（0.4.15 及更早）只要账本里有一条关于隐藏房间的条目，就会拒绝整个账本；而创建第一个隐藏房间就会写入这样的条目。

  1. 在账本关闭时（即不带 `--reconciliation-ledger`）安装提供隐藏房间的版本。如果 Server 已经在使用该选项，请保留它，并通知所有人在更新被接受之前不要创建隐藏房间：更新仍在验证时用户已经可以工作，此时创建隐藏房间会使回滚以 `rollback_failed` 结束。
  2. 确认 Server 正常运行，大家可以工作。在第一个隐藏房间出现之前仍然可以退回：把升级前的备份与旧版本一起恢复。
  3. 如果还没有账本，请以 Server 的运行用户创建一个空文件，并把 `server_user` 换成该用户的名称：`sudo -u server_user sh -c 'set -o noclobber; umask 077; : > /path/to/reconciliation.jsonl'`。如果直接以 root 执行而不带 `sudo -u`，文件会属于 root。该文件只有这个用户可以访问（权限 0600）。如果文件已经存在，命令会失败，这是正确的：它绝不会清空已有的账本。Server 本身不需要预先存在的文件，它会在做出第一个决定时创建；但在启用该选项后的第一次更新之前，[更新程序](server-update-worker.md)需要这个文件，因为它不会把缺失的账本当作空账本。然后用 `--reconciliation-ledger /path/to/reconciliation.jsonl` 启动 Server。
  4. 创建第一个隐藏房间。

  **完成第 4 步之后，就无法再退回更早的版本，手工操作也不行。** 请改为升级到更新的版本。删除该房间不会改变这一点；换成空账本也不行，因为旧账本里的所有决定都会丢失。
- **较早的版本拒绝账本时。** 不要编辑、截短或替换账本。目前支持的做法取决于当时的情况：
  - **您手动启动了较早的版本，** 没有未完成的更新，而且数据库仍是较新版本所使用的那个：用写入该账本的版本或更新的版本启动 Server，并使用这个数据库和同一份账本。
  - **更新以 `rollback_failed` 结束，** 例如因为更新期间创建了隐藏房间。[手动恢复](server-update-worker.md#recover-by-hand-after-rollback_failed)只能退回之前的版本，而那个版本会拒绝这份账本。从这种状态向前进入较新的版本，目前还没有受支持的步骤：保护文件 `recovery.pending`（如果存在）、`current` 链接和更新程序的任务仍然属于那次失败的更新。请让 Server 和更新程序保持停止，并原样保留账本、线上文件和整个任务目录。正因如此，在更新被接受之前不能创建隐藏房间。
- **带账本运行 Server。** 只有用 `--reconciliation-ledger /path/to/reconciliation.jsonl` 启动的 Server 才提供隐藏房间。不带该选项时，Server 不声明此功能，也拒绝创建隐藏房间；其他行为不变。
- **有了隐藏房间后保留该选项。** 如果已有隐藏房间的 Server 启动时没有带上账本，这些房间仍然隐藏、仍可读取，但授予、撤销、把成员移出隐藏房间、在隐藏房间下创建房间、恢复已关闭的隐藏房间，以及向隐藏的根房间的信任池添加账号，都会被拒绝，错误为 `conflict`，原因为 `reconciliation_ledger_required`。重新用 `--reconciliation-ledger` 启动 Server 即可。
- **恢复。** `teamup-server reconcile-restore` 始终需要 `--ledger`；对含有隐藏房间的数据库，没有任何办法绕过它。不带账本的对账会被拒绝，并且不会改动恢复出的数据库：

  ```text
  Reconciliation blocked: this database holds a hidden room (visible_to). Accounts removed from its list and rejoin fences set after the backup are recorded only in the reconciliation ledger. Run reconcile-restore again with --ledger and the path of this deployment's ledger file.
  ```

  运行 `teamup-server reconcile-restore --db /path/to/private-restore/teamup.db --ledger /path/to/reconciliation.jsonl`，使用本部署原有的账本，而不是新建的空文件：对于含有隐藏房间的数据库，空账本会被拒绝。如果只在开发版本上试用过隐藏房间，这些房间的创建可能没有条目，任何账本都无法补全这份备份。如果那个 Server 仍在运行，请带账本启动它，关闭这些房间并重新创建，然后生成新的备份；否则请使用第一个隐藏房间出现之前的备份。没有隐藏房间的数据库与以前完全一样地对账。
- **关于空账本的警告。** 对于没有隐藏房间的数据库，空账本会被接受，因为 Server 可能还没有做出过任何决定。此时命令会输出警告：第一个隐藏房间出现之前的备份，或者所有隐藏房间都已清除之后的备份，都无法说明账本是否曾经丢失。如果确实丢失了，备份之后停用的账号、结束的成员资格、撤销的登录、终止的邀请和关闭的私有房间都会重新生效，备份之后创建的隐藏房间也会消失且不留痕迹。如果本部署曾有账本，请停下来找到它。
- **恢复时重放的内容。** 快照之后做出的撤销和重新加入限制会再次生效。快照之后加入列表的账号不在恢复后的列表里，快照之后解除的限制会重新生效；由受信任的人再次授予该账号即可。两个方向都是从严处理。
- **恢复后请检查谁受信任。** 隐藏房间信任池的变更目前还不会写入账本，以后的版本才会记录。恢复后的房间使用快照中的信任池：备份之后被取消信任的人会重新受信任（除非重放的撤销或账号停用已将其移除），备份之后才受信任的人则不再受信任。请在大家重新使用之前，检查每个隐藏房间的信任池。
- **替换账本文件会被拒绝。** 数据库按账本条目的摘要记录每个隐藏房间的创建，以及它已经应用的每一次撤销和重新加入限制，只有在所属房间被清除时才会删除对应的记录。如果数据库里有这样的记录而账本文件里没有对应条目，Server 不会启动，`reconcile-restore` 也会拒绝这份账本并且不做任何改动。两者都会报告：`Reconciliation blocked: this database holds hidden-room decisions (visible_to) that the reconciliation ledger does not contain. The ledger file was replaced or cut back. Use this deployment's original ledger file. A Server started without --reconciliation-ledger keeps hidden rooms readable and closed to changes.` 不要用新的、空的或被截短的账本文件启动持有隐藏房间的 Server；请把原来的文件放回去。
- **先做快照，再复制账本，顺序不能反。** 如果也要备份账本文件，请先生成数据库快照，再复制账本。这样，两者之间做出的决定会保存在账本副本里，恢复时会重放。比快照更早的账本副本可能缺少快照里已经应用的决定，这时它会按上一条被拒绝。恢复时，如果线上的账本文件还在，请使用它；副本只包含复制那一刻之前的内容。
- **账本彻底丢失。** 如果数据库已经应用过隐藏房间的决定，而原账本和包含该决定的副本都已不存在，目前还没有受支持的办法继续使用这个数据库。让账本选项指向新文件时 Server 不会启动，`reconcile-restore` 也会拒绝。不带该选项启动时，Server 会在上文所述的受限状态下运行。不要手工修改数据库或账本。账本不完整时该如何处理，由 [#816](https://github.com/Jianyu010/TeamUp/issues/816) 跟踪。在此之前，请在另一台机器上保留账本副本。
- **回滚。** 隐藏房间之前的 Server 无法读取含有 `visible_to_trusted`、`visible_to_revoked` 或 `visible_to_fenced` 条目的账本：它既不能带着该账本启动，也不能对它运行 `reconcile-restore`。创建第一个隐藏房间之后，本版本就是可以回滚到的最早版本；在此之前，回滚方式与以前的版本相同。

