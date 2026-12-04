# collector-supervisor：共享依赖故障下的采集进程监管

用 FastAPI 监管三个本地 Python 子进程。`collector-a` / `collector-b` 组成
**shared 组**，共用同一个可模拟故障的依赖；`collector-c` 是独立服务。
依赖故障导致组内进程反复重启时，监管器会暂停该组的自动重启（冷却），
冷却后用"试启动"方式探测恢复，避免重启风暴拖慢恢复。

## 目录结构

```
├── docker-compose.yml          # 一键启动（dependency + supervisor）
├── supervisor/                 # 监管器（FastAPI）
│   ├── app/main.py             #   HTTP 接口
│   ├── app/supervisor.py       #   进程监管核心（状态机）
│   ├── requirements.txt
│   └── Dockerfile
├── dependency/                 # 共享依赖模拟服务（可切换健康/故障）
│   ├── app.py
│   ├── requirements.txt
│   └── Dockerfile
├── services/
│   └── collector.py            # 采集进程（三个实例共用，纯标准库）
└── scripts/
    ├── smoke_test.py           # 端到端冒烟测试（故障恢复 + 中途停用）
    ├── diagnostics_demo.py     # 诊断 API 端到端演示（报告/过期/在途下载）
    └── slow_download_test.py   # 慢速下载专项（下载窗口内自动重启不中断）
```

## 实现说明

### 角色

- **监管器**（`supervisor`，端口 8000）：asyncio  reconcile 循环（0.5s
  一拍）负责拉起/停止子进程、收割退出、推进组状态机；所有状态变更都
  在同一把异步锁内完成，接口请求与 reconcile 不会互相踩状态。
- **采集进程**（`services/collector.py`）：启动时初始化 ~1.5s，然后检查
  共享依赖，依赖不可用就"未就绪退出"（exit 1）；可用则携带本次启动的
  **就绪令牌**回调 `/internal/ready`。运行期每 2s 复查依赖，失联即退出
  （模拟依赖故障拖垮采集进程）。`collector-c` 不依赖共享依赖。
- **依赖模拟服务**（`dependency`，端口 9000）：`/health` 按开关返回
  200/503，`/admin/fail`、`/admin/recover` 拨动开关。

### 组状态机（shared 组）

```
                 合计连续3次"未就绪就退出"
   normal  ───────────────────────────────►  cooldown
     ▲                                        │ 冷却到期（15s）
     │ 试启动服务真正就绪（令牌匹配）            ▼
     └──────────────────────────────────   trial（只试启动一个启用的服务）
       放行同组其他服务                         │ 试启动失败/超时/被停用
                    ◄─────────────────────────┘
                          重新冷却
```

- **计数**：组内两服务**合计**连续"未就绪就退出"达到 3 次（
  `FAIL_THRESHOLD`）即进入冷却，冷却期间全组停止、不再自动重启。
  已就绪进程之后的崩溃不计入；任何就绪事件清零计数。
- **试启动**：冷却到期后只拉起组内**一个启用的**服务。它真正上报就绪
  才放行同组其余服务；失败（退出/超时 20s）则重新冷却。
- **中途停用**：值班员在试启动途中停用该服务时，监管器立即作废本次
  就绪令牌、回收进程并重新冷却。**迟到的就绪信号**（旧令牌）会被
  `/internal/ready` 以 409 拒绝，不能放行同组。下次试启动自动改选
  另一个服务（`last_trial_service` 回避机制）。
- **就绪令牌**：每次启动签发新 UUID 令牌，随环境变量传给子进程；回调
  必须携带当前令牌才有效。进程退出或试启动被中止时令牌即作废。
- **独立服务**：`collector-c` 不参与组逻辑，崩溃后照常延迟 1s 重启，
  组冷却期间也不受影响。

### 诊断 API：冷却报告与实例原始日志

共享组恢复后，值班员需要查清"是哪几次启动失败触发了冷却"。监管器在
**每次因达到故障阈值进入冷却时发布一份带编号的诊断报告**：

- **编号与累计规则**：报告编号在监管器本次运行内从 1 递增。报告按计数
  顺序列出触发本次冷却的各次"未就绪退出"，每条记录**服务名、实例标识
  （该次启动的就绪令牌）、pid、退出码、启停时间和日志位置/字节数**。
  故障计数清零（试启动放行或正常态收到就绪）后重新累计，缓冲同步清空。
- **只记录阈值型冷却**：主动停用（`stop_requested`）和**试启动退出/超时/
  中止**导致的重新冷却都**不写报告、不计数**；只有 normal 态下组内合计
  连续未就绪退出达到 `FAIL_THRESHOLD` 才发布。
- **只保留最近一份**：新报告发布后旧报告即被替换。旧编号的新请求返回
  **410 Gone** 并提示当前编号；大于当前编号或尚无报告返回 404。
- **实例完整原始日志**：每次启动除追加写入合并日志 `<name>.log` 外，还
  写一份实例独立日志 `logs/instances/<服务名>.<实例标识>.log`（沿用现有
  `./logs` 挂载）。凭**报告编号 + 实例标识**即可下载该实例的完整原始日志。
- **慢速下载不影响监管**：下载路径只在监管锁内解析，文件由 `FileResponse`
  在锁外分块流式发送——慢速下载不阻塞 reconcile，采集进程照常自动重启；
  报告随后被替换时，**已受理的下载持有独立文件句柄，仍能读完原实例日志**，
  只有替换之后才发起的新请求会收到 410。

| 接口 | 说明 |
|---|---|
| `GET /diagnostics/reports/latest` | 最近一份报告；尚无报告 404 |
| `GET /diagnostics/reports/{no}` | 按编号取报告；旧编号 410、未知编号 404 |
| `GET /diagnostics/reports/{no}/instances/{instance_id}/logs` | 下载该实例完整原始日志（410/404 语义同上，实例不在报告中 404） |

`/status` 的 `diagnostics` 字段给出当前最新报告编号与计数缓冲大小。

### 停止/崩溃的双通道

正常环境用 SIGTERM（3s 宽限后 SIGKILL）停止子进程；同时为每个运行
实例写一份按令牌寻址的**控制文件**（`<name>.stop.<token>` /
`<name>.die.<token>`），子进程每 0.25s 轮询、发现即自行退出。这样在
信号受限的环境（seccomp 拦截 kill 的沙箱、容器内 UID 不一致）也能
可靠回收；`/services/{name}/kill` 的崩溃模拟同理（die 文件 → exit 1）。
令牌寻址保证旧文件不会影响下一次启动（启动前清理本服务旧文件）。

### 主要参数（环境变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| `COOLDOWN_SECONDS` | 15 | 冷却时长 |
| `FAIL_THRESHOLD` | 3 | 触发冷却的合计连续未就绪退出次数 |
| `TRIAL_TIMEOUT_SECONDS` | 20 | 试启动就绪超时 |
| `RESTART_DELAY_SECONDS` | 1 | 重启退避 |
| `DEPENDENCY_URL` | `http://dependency:9000` | 共享依赖地址 |

## 快速开始

```bash
docker compose up --build
```

- 监管器 API：http://localhost:8000 （交互文档 `/docs`）
- 子进程日志：容器内 `/app/logs/<服务名>.log`（已挂载到 `./logs`）

无 Docker 的本地跑法（需 Python≥3.11 与 fastapi/uvicorn/httpx）：

```bash
cd dependency && uvicorn app:app --port 9000 &
cd supervisor && DEPENDENCY_URL=http://127.0.0.1:9000 \
  SUPERVISOR_SELF_URL=http://127.0.0.1:8000 \
  COLLECTOR_PATH=$PWD/../services/collector.py LOG_DIR=/tmp/suplogs \
  uvicorn app.main:app --port 8000 &
```

想缩短实测时长可给监管器加短参数：
`COOLDOWN_SECONDS=3 TRIAL_TIMEOUT_SECONDS=8 RESTART_DELAY_SECONDS=0.5`。

诊断 API 演示与专项测试（纯标准库，直接驱动 HTTP）：

```bash
python3 scripts/diagnostics_demo.py            # 报告/410/计数清零/在途下载
python3 scripts/slow_download_test.py          # 真慢速下载 + 窗口内自动重启
python3 scripts/smoke_test.py                  # 原有状态机回归
```

## API 示例

```bash
# 总览：进程状态 + 冷却/试启动情况 + 依赖健康
curl -s localhost:8000/status | jq

# 模拟共享依赖故障 / 恢复
curl -s -X POST localhost:8000/dependency/fail
curl -s -X POST localhost:8000/dependency/recover

# 值班员停用 / 启用某个服务
curl -s -X POST localhost:8000/services/collector-b/disable
curl -s -X POST localhost:8000/services/collector-b/enable

# 模拟进程崩溃（测试辅助）
curl -s -X POST localhost:8000/services/collector-c/kill

# 诊断：最近一份冷却报告（含各次未就绪退出的服务名/实例标识/退出码）
curl -s localhost:8000/diagnostics/reports/latest | jq

# 凭报告编号 + 实例标识下载该实例的完整原始日志
curl -sOJ "localhost:8000/diagnostics/reports/1/instances/<实例标识>/logs"

# 旧报告编号在报告替换后返回 410 Gone
curl -i localhost:8000/diagnostics/reports/1
```

冷却期间 `/status` 节选（实测）：

```json
"group": {
  "mode": "cooldown",
  "consecutive_not_ready_exits": 3,
  "cooldown": {"active": true, "remaining_seconds": 14.6, "reason": "threshold-reached"},
  "trial": {"active": false, "service": null}
},
"services": {
  "collector-a": {"running": false, "ready": false, "last_exit_code": 1},
  "collector-b": {"running": false, "ready": false, "last_exit_code": 1},
  "collector-c": {"running": true,  "ready": true}
}
```

试启动期间：

```json
"trial": {"active": true, "service": "collector-b", "elapsed_seconds": 1}
```

恢复后：`"group": {"mode": "normal", "note": "released by collector-b"}`。

## 实测结果

本仓库在交付前做了两轮端到端实测（`scripts/smoke_test.py`，直接驱动
监管器 API 断言状态机）。第一轮发现并修复了一个真实缺陷：试启动途中
停用时，令牌先于停止指令被作废，导致按令牌寻址的停止文件写不出去，
进程只能靠自身依赖检查超时退出（信号受限环境下回收延迟 ~5s）。修复
后（先送达回收指令再作废令牌）重测，**17 项断言全部通过，总耗时 72s**：

```
[  0.2s] 依赖故障注入
[ 16.3s] 组进入冷却：合计未就绪退出=3，组内两服务停止
[ 19.4s] 冷却期间组内零新增启动（自动重启确实暂停）
[ 22.0s] 独立服务 collector-c 被 kill 后照常重启（不受组冷却影响）
[ 31.6s] 冷却到期 → 试启动 collector-a
[ 37.1s] 依赖仍故障 → 试启动失败 → 重新冷却（原因 trial-exit）
[ 52.7s] 第二次试启动 collector-b → 立即停用 → trial_aborted=true
[ 53.1s] 0.4s 内回收完毕，组回到冷却
[ 53.1s] 用旧令牌补发"迟到就绪" → 409 拒绝，同组未被放行
[ 68.7s] 第三次试启动自动改选 collector-a（未选已停用的 b）
[ 70.1s] 恢复依赖 → 试启动就绪 → 组放行，故障计数清零
[ 71.9s] 重新启用 collector-b → 拉起就绪；终态三进程全部 ready
```

监管器日志佐证（中途停用 + 迟到就绪）：

```
shared group -> cooldown (trial-aborted:collector-b-disabled) for 15.0s
stopping collector-b (state-change)
[collector-b] control: STOP -> graceful exit
STALE ready from collector-b ignored        # 旧令牌就绪被拒
```

### 诊断 API 实测结果

在本地相同拓扑下做了三轮实测（短参数演示 + 默认参数回归）：

- `scripts/diagnostics_demo.py`：**27 项断言全部通过（78s）**。覆盖报告
  编号/条目顺序（seq 1,2,3）、服务名+实例标识+退出码完整、试启动退出与
  主动停用均不产报、计数清零后缓冲为空且下一轮实例标识全新、旧编号报告与
  下载均 410、未知编号/错误实例标识 404、下载字节数与报告记录一致、跨报告
  替换的在途下载逐字节读完。
- `scripts/slow_download_test.py`：**6 项断言全部通过（20s）**。以
  16B/0.15s 限速形成 **3.9s 真实慢速窗口**，窗口中段 kill `collector-c`，
  其在下载结束前自动重启就绪；下载完整（415B 逐字节一致），证明流式下载
  不持监管锁、不阻塞 reconcile。
- 默认参数（冷却 15s）下手工核对：5 次进入冷却中仅 3 次 `threshold-reached`
  发布了报告；`curl` 下载的实例日志与磁盘文件 `cmp` 完全一致，响应带
  `Content-Disposition: attachment; filename="…"`。
- 原有 `scripts/smoke_test.py` 回归 **17 项断言全部通过（73s）**，状态机
  行为与改动前一致。

报告 JSON 示例：

```json
{
  "report_no": 1,
  "reason": "threshold-reached",
  "fail_threshold": 3,
  "failure_count": 3,
  "failures": [
    {"seq": 1, "service": "collector-a", "instance_id": "2f271c0a…",
     "pid": 353, "exit_code": 1, "log_size": 415, "log_path": "…/instances/collector-a.2f271c0a….log"},
    {"seq": 2, "service": "collector-b", "instance_id": "58c13fd2…", "exit_code": 1},
    {"seq": 3, "service": "collector-a", "instance_id": "c1e3e89f…", "exit_code": 1}
  ]
}
```

> 注：本交付环境无 Docker 守护进程，运行验证在本地以相同拓扑
> （dependency + supervisor + 3 个子进程）完成；compose 配置经 YAML
> 校验，Dockerfile 未实际构建。另外本环境 seccomp 拦截 kill 系统调用，
> 恰好实测了"信号受限 → 控制文件兜底"的回收路径。

## 余项 / 限制

- 冷却时长固定，未做指数退避；冷却/试启动历史只保留最近一次原因。
- 诊断报告与状态全在内存，监管器重启后报告编号重新从 1 开始、旧报告不可
  查询；实例日志文件仍留在挂载目录但不再有报告索引指向它们。
- 实例独立日志按"每次启动一个文件"永久累积在 `logs/instances/`，当前不做
  轮转/清理（磁盘占用需要外部策略兜底）；合并日志 `<name>.log` 同理。
- 报告只保留最近一份（需求约束）：过期编号只返回 410 提示，不返回旧内容。
- 状态全在内存，未接外部监控指标（可再加 Prometheus 端点）。
- 就绪为一次性上报，无运行期心跳/健康检查（进程退出靠 reap 发现）。
- 就绪令牌出现在 `/status` 输出中（便于演示"迟到就绪"），生产应隐藏；
  接口未做认证鉴权，仅适合内网/演示。
- 三个服务定义目前硬编码在 `supervisor.py`，可改为配置文件声明。
- Docker 镜像与 compose 未在本环境实际构建（无 Docker 守护进程）；compose
  配置经 YAML 校验，实例日志默认目录 `/app/logs/instances` 位于现有
  `./logs:/app/logs` 挂载内，无需新增卷。
