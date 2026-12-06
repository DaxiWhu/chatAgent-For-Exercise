# REF：本环境下访问 WSL 的实际路径（给接手 Agent 的操作手册）

> 适用环境：Windows 主机 + Git Bash 作为默认 shell + 本仓库 `D:/Python/Source/Agent/chatAgent`。
> 本文所有结论均于 **2026-12-06 实测**得出，不是推测。凡标注「实测」的都附了可复现命令。

---

## 0. 先纠正一个常见误解：这里没有 SSH 通路

**本 Agent 从未通过 SSH 连接过这台机器的 WSL，而且这条路在当前环境不成立。** 三条实证：

| 检验 | 命令 | 结果 |
|---|---|---|
| WSL 里有没有 sshd | `netstat -ano \| grep LISTENING \| grep ':22\b'` | **没有任何进程监听 22** |
| 有没有配过 WSL 主机别名 | `cat ~/.ssh/config` | **文件不存在**（`~/.ssh/` 下只有 `id_ed25519`、`id_ed25519.pub`、`known_hosts`） |
| `known_hosts` 里记过谁 | `cut -d' ' -f1 ~/.ssh/known_hosts` | 只有 `172.17.156.101`，文件最后修改 **2026-01-29**，比本仓库的工作（2026-09 起）早大半年，与 WSL 无关 |

> 结论：没有 sshd ⇒ 无从登录；没有 Host 配置 ⇒ 也没有别名的隐式连接。
> 如果你是接手者，**不要假设 "ssh 进 WSL" 可用**，也不要为了凑通它去装 sshd —— 那不是本项目的既定路径。

---

## 1. 三条通路的实测矩阵

| 通路 | 具体做法 | 实测结果 | 结论 |
|---|---|---|---|
| **A. 直接调 `wsl.exe`** | `wsl.exe -l -v` / `wsl.exe --exec ...` | `Command rejected by command safety deny rule`（沙箱命令安全规则直接拒绝，不是权限不足） | **当前会话不可用**。与本仓库 2026-09-28 记录一致：`WSL`、`sc.exe`、`reg.exe` 同属黑名单 |
| **B. SSH 到 WSL** | `ssh daxi@localhost` | 22 端口无监听；`~/.ssh/config` 为空 | **不可用**（见 §0） |
| **C. UNC 文件系统访问** | `ls //wsl$/Ubuntu-22.04/` | **可用**：列出了 `/etc`、`/home/daxi`，读到 `.bashrc` 正文 | **可用**，但有边界（见 §5.2） |

**一句话**：能「看文件、读文件」，不能「在 WSL 里执行命令」。

---

## 2. 历史上是怎么「摸到」WSL 里的东西的：localhost 端口转发，不是 SSH

本项目此前与 WSL 的全部交互，走的是 **WSL2 的 localhost 端口转发**（Windows 侧 `wslrelay.exe` 注册），形态是普通 TCP 连接，而不是 shell 会话：

- 曾经从 Windows 侧直连 `127.0.0.1:5433`，就连上了 **WSL 里的 PostgreSQL**；
- 判据是 `netstat -ano` 拿到 PID，再 `tasklist //FI "PID eq <pid>"` 看映像名 —— 当时是 `wslrelay.exe`，从而反推「服务在 WSL 内」。

**这条机制的要点**：WSL2 把 WSL 内监听的端口映射到 Windows 的 `127.0.0.1`，所以 Windows 侧**不需要知道 WSL 的 IP**，直接用 `localhost:<port>` 即可。端口在 WSL 内起、在 Windows 侧连，中间没有 SSH。

---

## 3. 操作步骤（接手者按此顺序做）

### Step 1 — 先确认发行版名字（不要猜）

```bash
ls //wsl$/                # Git Bash 里必须写成 //wsl$/（双斜杠）
```

实测输出：`Ubuntu-22.04`。

- Git Bash / MSYS：`//wsl$/Ubuntu-22.04/...`
- cmd / PowerShell：`\\wsl$\Ubuntu-22.04\...`
- **不要用 `//wsl.localhost/`**：本机实测 `ls: cannot access '//wsl.localhost/': No such file or directory`，只有老式的 `//wsl$/` 存在。

### Step 2 — 需要「在 WSL 里跑命令」时

先试着调 `wsl.exe`。若返回 `Command rejected by command safety deny rule`，即判定此会话不可用，**不要换 shell 重试同一条**（`bash`/`PowerShell` 都会被同一条规则拦），改走这两条替代：

1. **文件层面**：用 `//wsl$/Ubuntu-22.04/...` 读写脚本与配置；
2. **让用户代跑**：把命令与预期输出写清楚，交由用户在 WSL 终端执行。本项目用户明确偏好「自己一步一步落地」，这条通常比折腾沙箱更合适。

### Step 3 — 判定「某个端口是 WSL 的，还是 Windows 原生的」

**只看 `netstat` 的端口号会误判**，必须核 PID 的映像名：

```bash
netstat -ano | grep LISTENING | grep -E ':(5432|5433|2375)\b'
tasklist //FI "PID eq <上面拿到的 PID>"
```

| 映像名 / 会话名 | 归属 | 说明 |
|---|---|---|
| `wslrelay.exe` | **WSL 内服务**（经 localhost 转发） | 这是唯一可靠的「来自 WSL」信号 |
| `postgres.exe`，会话名 `Services` | **Windows 原生**，与 WSL 无关 | 实测本机 5432 就是这种 |
| `vmmemWSL` / `wslhost.exe` | WSL 虚拟机本体 / 会话宿主 | 只说明 WSL 在跑，不代表有服务 |

### Step 4 — 读写 WSL 里的文件

```bash
head -3 //wsl$/Ubuntu-22.04/home/daxi/.bashrc      # 普通文本：正常
ls //wsl$/Ubuntu-22.04/home/daxi/                  # 列目录：正常
```

写入同理，但**先征得用户同意**（§7）。

---

## 4. 当前状态快照（2026-12-06 19:20 实测）

| 项目 | 值 |
|---|---|
| 发行版 | `Ubuntu 22.04.5 LTS`（从 `//wsl$/Ubuntu-22.04/usr/lib/os-release` 读出） |
| WSL 用户 | `daxi` |
| WSL 是否在跑 | 在跑（`vmmemWSL` 占用约 1.7 GB，`wslrelay.exe`、`wslhost.exe` 均在） |
| Windows ↔ WSL 路径映射 | WSL 侧 `/mnt/d/Python/Source/Agent/chatAgent` ↔ Windows 侧 `D:\Python\Source\Agent\chatAgent`（已确认存在） |
| 5432 | **Windows 原生 `postgres.exe`**（Session 0），不是 WSL |
| 5433 / 6333 / 6334 / 2375 / 2376 | **均无监听**（此前记录的 WSL PG 5433、Qdrant、Docker API 目前都没起） |
| Windows 侧 docker 客户端 | **没有**（`command -v docker` 无结果） |
| WSL 内 `/home/daxi` 实际内容 | 只有 `build.log`、`rebuild.log` —— 从内容看是 `docker build` 的构建日志（`#1 [internal] load build definition from Dockerfile`） |

> 由此可推断 WSL 在本项目中的角色：**镜像构建宿主**，不是应用运行环境，也不是开发主目录。

---

## 5. 已知坑（每条都有实测现象，别踩第二遍）

### 5.1 `wsl.exe` 的输出是 UTF-16LE

即使某天 `wsl.exe` 可用了，直接管道会得到夹着 `\0` 的乱码。需要：
```bash
wsl.exe -l -v | iconv -f utf-16le -t utf-8
```

### 5.2 UNC 通路读不了符号链接

实测 `head -3 //wsl$/Ubuntu-22.04/etc/os-release` → `Input/output error`，
而同一内容的实体文件 `//wsl$/Ubuntu-22.04/usr/lib/os-release` 读取正常。
原因：Ubuntu 的 `/etc/os-release` 是指向 `../usr/lib/os-release` 的**符号链接**，UNC 层不解析跨目录链接。
⇒ **遇到 `Input/output error` 先 `ls -l` 看是不是链接，再改读实体路径**，不要据此判断「发行版挂了」。

### 5.3 `netstat` 的端口号本身不能证明归属

本机 5432 是 Windows 原生 PostgreSQL。若按「5432 = WSL 里那个库」去连，会连到错误的实例且**不会报错**。必须核 PID 映像名（§3 Step 3）。

### 5.4 `//wsl.localhost/` 不一定存在

新版本 Windows 才有；本机只有 `//wsl$/`。写死前者会得到 `No such file or directory`。

### 5.5 被沙箱拒绝 ≠ 命令写错

`Command rejected by command safety deny rule` 是**策略层**的拒绝，重写参数、换 `bash`/`PowerShell` 都无效。判定后立即换通路，不要反复试。

---

## 6. 判定清单（接手者自检用）

- [ ] 我用的是 `//wsl$/Ubuntu-22.04/...` 而不是 `//wsl.localhost/...`？
- [ ] 我判断「这个端口属于 WSL」时，核过 PID 的映像名是 `wslrelay.exe`？
- [ ] 我把 `wsl.exe` 被拒当成「本会话不可用」，而不是「命令写错了」？
- [ ] 我读文件报 I/O error 时，先查了符号链接？
- [ ] 我没有为了「连上 WSL」去装 sshd / 配 SSH 别名？（§0：那不是既定路径）

---

## 7. 边界：不要做的事

1. **不要向 WSL 内写文件或删文件**，除非用户明确同意。UNC 写入绕过了 Linux 侧的权限语义，风险不可见。
2. **不要假设 WSL 里有本项目需要的运行环境**。实测 `/home/daxi` 只有构建日志；Python 依赖在本机 `D:\miniConda\envs\langchain1.2`。
3. **不要用「能不能 SSH」当作环境是否正常的判据**。这条通路本来就不存在。
4. **不要把端口转发当成「WSL 可用」的证明**。它是一个方向（WSL→Windows）的映射，反向（Windows→WSL shell）仍然没有。

---

## 附：本文结论的来源

| 结论 | 复现命令 |
|---|---|
| 无 sshd | `netstat -ano \| grep LISTENING \| grep ':22\b'` |
| 无 SSH 别名 | `cat ~/.ssh/config` |
| `wsl.exe` 被策略拒绝 | `wsl.exe -l -v` |
| UNC 可用 | `ls //wsl$/Ubuntu-22.04/home/daxi/` |
| 5432 属 Windows | `netstat -ano \| grep ':5432'` → `tasklist //FI "PID eq 7224"` |
| 符号链接读不了 | `head -3 //wsl$/Ubuntu-22.04/etc/os-release` vs `.../usr/lib/os-release` |
| 发行版版本 | `head -2 //wsl$/Ubuntu-22.04/usr/lib/os-release` |
