# AGENT_HANDOFF.md — 本机环境接入说明

> 读者：接手这个仓库的另一个 agent（或另一个客户端里的你自己）。
> 核实时间：2026-12-06，Windows 11，实测命令的输出为准，不是推测。

---

## 0. 先纠正一个常见误解：这里没有 WSL，也没有 SSH

> WSL 通路的完整实测矩阵（三条通路的可用性、端口转发机制、符号链接坑）见
> **`REF_wsl_access_for_agents.md`**。本节只给结论，细节以那份为准。

如果你以为"AI 是通过 SSH 连到 WSL 里操作这个项目"，那是不成立的。**不存在连接过程**：

- 工具在**本机直接执行**，没有远程会话、没有 `ssh`、没有 `wsl.exe` 调用；
- shell 是 Windows 上的 **Git Bash**（`MINGW64_NT-10.0-26300 ... Msys`），不是 Linux；
- 项目路径是 `D:\Python\Source\Agent\chatAgent`，**不是** WSL 的 `/mnt/d/...`；
- 解释器是 Windows 原生 `python.exe`，平台自报 `Windows 11`。

三条都可以自己复验：

```bash
uname -s -r -o                 # 期望 MINGW64_NT-... Msys（不是 Linux）
pwd                            # 期望 /d/Python/Source/Agent/chatAgent
"D:/miniConda/envs/langchain1.2/python.exe" -c "import platform;print(platform.system())"
                               # 期望 Windows
```

> ⚠️ 如果你在别的项目（例如 DXShop）里见过 WSL 相关约定，**那是另一套环境，不要套用到这里**。
> 本项目从头到尾在 Windows 本地跑，任何"先 `wsl` 进去"的步骤都是错的。

WSL 在这个项目里的真实角色，一句话说完：**镜像构建宿主，不是开发环境，也不是运行环境**。
`wsl.exe` 在本会话被沙箱策略拒绝（不是命令写错，换 shell 重试无效）；SSH 这条路不成立
（WSL 内无 sshd、`~/.ssh/config` 不存在）；唯一可用的是 UNC 文件访问
`//wsl$/Ubuntu-22.04/...`，但它**读不了符号链接**。判端口归属时必须核 PID 映像名
（`wslrelay.exe` = WSL，`postgres.exe` = Windows 原生），只看端口号会误判。

---

## 1. 环境事实（已核实）

| 项 | 实际值 | 说明 |
|---|---|---|
| 操作系统 | Windows 11（内核 10.0.26300） | 原生，非虚拟化 |
| Shell | Git Bash（MSYS2 / MINGW64） | POSIX 语法可用；`/d/...` 即 `D:\...` |
| 项目根 | `D:\Python\Source\Agent\chatAgent` | 有 `.git`，是独立仓库 |
| 跑测试的 Python | `D:\miniConda\envs\langchain1.2\python.exe` | **3.13.12**，唯一同时具备 pytest 与全部项目依赖的解释器 |
| ruff | `C:\Users\15735\.workbuddy\binaries\python\envs\default\Scripts\ruff.exe` | **0.16.10**，独立二进制，不在项目 env 里 |
| git | 2.55.0.windows.3 | |
| make | **不可用**（不在 PATH） | 文档里出现的 `make lint` 在本机跑不了，用下面的等价命令替代 |
| docker | **不可用** | 客户端与守护进程都没有 ⇒ 一切 compose / e2e / 镜像相关操作本机做不了 |
| Postgres | `127.0.0.1:5432` **可连** | 本机有实例 |
| Redis | `127.0.0.1:6379` **不可连** | 走内存降级路径 |
| Qdrant | `127.0.0.1:6333` **不可连** | 走本地向量存储降级路径 |
| WSL | Ubuntu 22.04.5，**在跑**，但只能读文件 | `wsl.exe` 被策略拒绝；详见 `REF_wsl_access_for_agents.md` |
| `.env` | 存在（约 13KB） | **含密钥，不要读、不要打印、不要提交** |

---

## 2. 三条硬规则（违反会静默出错）

### 2.1 跑测试/回归只用 `D:\miniConda\envs\langchain1.2\python.exe`

```bash
"D:/miniConda/envs/langchain1.2/python.exe" -m pytest tests/ -q -p no:cacheprovider
```

不要用 `python` / `python3`（可能解析到别的 env），也不要用 workbuddy 自带的那个 env ——
它只有 ruff 之类的工具，没有项目依赖。

### 2.2 `--basetemp` 每次必须新建目录

```bash
BT="tmp_probe/bt_$(date +%s)"
"D:/miniConda/envs/langchain1.2/python.exe" -m pytest tests/ -q --basetemp="$BT"
```

**复用同一个目录会炸**：沙箱对"批量删除"有阈值（50），pytest 清理上一次的临时目录时会触发
`SystemExit: 1`，表现为**每个用 `tmp_path` 的用例都失败**，看起来像代码全崩，其实是环境问题。

### 2.3 启动服务必须 `python -m app.serve`

```bash
"D:/miniConda/envs/langchain1.2/python.exe" -m app.serve
```

**不要用裸 `uvicorn app.main:app`** —— 会漏掉 event loop 工厂，流式与信号处理行为不对。
另外：`app.main` 在导入期就校验 `LLM_API_KEY`，没有就抛 `missing_api_key` 拒绝启动；
所以只做"导入自检"时要给一个明显的假值：

```bash
LLM_API_KEY=sk-build-time-placeholder python -c "import app.main"
```

---

## 3. 常用命令（复制即用）

```bash
PY="D:/miniConda/envs/langchain1.2/python.exe"
RUFF="C:/Users/15735/.workbuddy/binaries/python/envs/default/Scripts/ruff.exe"

# 静态检查
# ⚠️ 2026-12-06 实测有 27 个存量问题（2026-11 全绿，12-05 新增代码引入），见 §7
"$RUFF" check .

# 只收集不执行（确认环境没坏，约 20 秒）
# 2026-12-06 实测：3015 tests collected
"$PY" -m pytest tests/ -q --collect-only | tail -3

# 全量回归（约 6 分钟）
# 2026-12-06 实测：2993 passed / 22 skipped / 0 failed（344 秒）
"$PY" -m pytest tests/ -q -p no:cacheprovider --basetemp="tmp_probe/bt_$(date +%s)"

# 覆盖率（约 5 分钟）
# 2026-11-07 测得 83%；此后新增了 agent 相关模块，需重测后以新值为准
"$PY" -m pytest tests/ -q --cov=app --cov=src --cov-report=term \
      --basetemp="tmp_probe/bt_cov_$(date +%s)"

# 任务入口（26 个子命令；替代不可用的 make）
"$PY" scripts/tasks.py help
"$PY" scripts/tasks.py lint      # = ruff check .
"$PY" scripts/tasks.py test      # = 全量 pytest
"$PY" scripts/tasks.py check     # = 与 CI 的 test job 等价
```

任务入口全部子命令：
`setup / test / test-fast / check / lint / bench / eval / version / sync-version / openapi /
lock / backup-pg / backup-qdrant / drill / canary / kb-prune / up / up-observability / down /
ps / logs / release / rollback / secrets-encrypt / secrets-decrypt / clean`

---

## 4. Windows 特有的坑（都踩过）

**① 代理环境变量会伪装成"服务没起来"**
本机 `http_proxy` / `https_proxy` 指向本地代理，**端口每次开工具都会变**，不要写死。
用它探 `127.0.0.1` 会报连接失败，看起来像服务挂了。要稳就用：

```bash
curl --noproxy '*' http://127.0.0.1:8000/health/live
```

或 Python 侧 `ProxyHandler({})`。另外 `bash` 的 `/dev/tcp` 不走这套 ——
「端口在听」与「探针连不上」可能给出相反结论，别只信一个。

**② 无扩展名的 shim 可以被 shell 调用**
在 Windows 的 Git Bash 里，自己写一个无扩展名的 `docker` / `curl` / `python` 脚本放进
`PATH` 前面，是**可以被调用**的（实测三种方式都行）。所以脚本类工具可以做**行为级**测试，
不必只读文本断言。

**③ 行尾与编码**
仓库用 LF。用 Python 写文件时显式 `newline="\n"`；PowerShell 写文件要 `-Encoding utf8`，
否则别的工具读出来是乱码。

**④ 路径分隔符**
跨平台正则要写 `[/\\]`。`.gitignore` 里的 `.env.*` 会**静默吃掉**以 `.env.` 开头的文件名 ——
密钥文件名必须以 `.env` 结尾。

---

## 5. 接手后的自检清单

按顺序跑，任一步不符就先停下来查环境，不要往下走：

1. `uname -s` → `MINGW64_NT-...`（确认在 Windows Git Bash，不是 WSL）
2. `git status --short` → 应为空（工作区干净）
3. `"$RUFF" check .` → 会报 **27 个**存量问题（见 §7），不是全绿；只要不是新增的就不用慌
4. `"$PY" -m pytest tests/ -q --collect-only | tail -1` → `3015 tests collected`
5. `"$PY" -m pytest tests/ -q --basetemp="tmp_probe/bt_$(date +%s)"` → `0 failed`（基线 2993 passed / 22 skipped）
6. `git log -1 --format="%h %s"` → 记下当前 HEAD，后续改动都以它为基准

---

## 6. 本机做不了的事（不要尝试，会浪费时间）

| 操作 | 原因 | 替代 |
|---|---|---|
| `docker compose up` / `build` | 本机无 docker | 交给 CI 的 `e2e` / `image` job |
| 起 Redis / Qdrant | 端口不可连 | 代码会自动降级；测试已覆盖降级路径 |
| 真跑灰度 / 回滚脚本 | 依赖 compose | 用 shim 做行为级测试（`tests/test_release_tooling.py` 已是范例） |
| 真实告警触发 | 需要 webhook 凭据 | 等 `.env` 配好后走 `alert_sink.py --notify` |
| `make <target>` | make 不在 PATH | `python scripts/tasks.py <target>` |

---

## 7. 当前存量债务（2026-12-06 实测，别当成你弄坏的）

`ruff check .` 报 **27 条**，全部由 2026-12-05 新增的 agent 模块引入（2026-11 时是全绿的）。

| 类别 | 条数 | 性质 | 处理方式 |
|---|---|---|---|
| `I001` 导入未排序 | 7 | 纯格式 | `--fix` |
| `B905` `zip` 缺 `strict=` | 5 | 需判断语义 | 手工：看"长度不等该炸还是该截断" |
| `UP035` `typing` 导入位置 | 4 | 迁移 | `--fix` |
| `F401` 未使用导入 | 4 | 冗余 | `--fix` |
| `SIM102` 嵌套 `if` | 2 | 风格 | 手工 |
| **`F821` 未定义 `Any`** | 1 | **漏导入** | 手工，唯一要紧的一条 |
| `C420` / `F541` | 2 | 风格 | `--fix` |
| `F841` / `SIM108` | 2 | 冗余 / 风格 | 手工 |

其中 17 条可 `--fix` 自动修。

**`F821` 值得单独说**：`src/agents/plan.py:421` 的 `def restore(payload: Any)` 用了 `Any` 却没有任何
`typing` 导入。当前不会炸，是因为该文件有 `from __future__ import annotations`（注解不求值）；
但任何运行时求值注解的调用（`typing.get_type_hints`）都会在这里 `NameError`，而且 CI 的 `lint`
job 一定会红。修法是补一行 `from typing import Any`。

---

## 8. 改代码时的纪律（本仓库既有约定，不是建议）

1. **改完立刻跑语法检查**：`python -m py_compile <改动的文件>`，再跑定向测试；
2. **绿了才提交**，一条提交一件事，说明写清「改了什么 / 为什么 / 怎么验证」；
3. **不要提交** `var/`、`tmp_probe/` 产物、`.env` 或任何密钥；
4. **新增守卫必须过变异验证**：把实现故意改坏，确认守卫真的会红 ——
   从没红过的绿断言不是证据；
5. **读路径用 `owner_of`，不要用 `claim`**：后者有副作用，会让"读一次"变成抢占。

---

## 9. 一句话总结

这个项目**没有远程接入层**。另一个 agent 需要的不是"怎么连"，而是：
**用 Git Bash、用 `D:\miniConda\envs\langchain1.2\python.exe`、`--basetemp` 每次新建、
docker 相关的别碰**。其余按 `python scripts/tasks.py help` 走即可。
