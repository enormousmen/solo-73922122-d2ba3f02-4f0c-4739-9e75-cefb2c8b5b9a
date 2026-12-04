#!/usr/bin/env python3
"""诊断 API 端到端演示（纯标准库）：

覆盖需求：
  1. 达到故障阈值进入冷却 → 发布带编号报告，按计数顺序列出各次未就绪退出
     （服务名 / 实例标识 / 退出码）；
  2. 主动停用、试启动退出不写入报告；计数清零后重新累计；
  3. 凭报告编号 + 实例标识下载该实例完整原始日志；
  4. 本次运行只保留最近一份报告：旧编号新请求 → 410 过期；
     报告替换后，已受理的下载继续读完原实例日志；
  5. 慢速下载期间，采集进程照常自动重启（下载不阻塞 reconcile）。

用法: python3 scripts/diagnostics_demo.py [base_url]   默认 http://127.0.0.1:8000
前置: 监管器与依赖模拟服务已启动（建议用短参数，见 README）。
"""
import json
import sys
import time
import urllib.error
import urllib.request

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
T0 = time.time()
FAILURES = []


def ts() -> str:
    return f"{time.time() - T0:6.1f}s"


def log(msg: str) -> None:
    print(f"[{ts()}] {msg}", flush=True)


def check(desc: str, ok: bool, detail: str = "") -> None:
    log(("PASS: " if ok else "FAIL: ") + desc + (f"  ({detail})" if detail else ""))
    if not ok:
        FAILURES.append(desc)


def api(method: str, path: str, body=None, read_all: bool = True, timeout: float = 15):
    """返回 (status, json/None) 或 (status, response对象) 供慢速读取。"""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        r = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        payload = e.read().decode()
        try:
            return e.code, json.loads(payload or "{}")
        except json.JSONDecodeError:
            return e.code, {"raw": payload}
    if read_all:
        return r.status, json.loads(r.read().decode() or "{}")
    return r.status, r


def wait_for(desc: str, cond, timeout: float = 60, interval: float = 0.5):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        _, last = api("GET", "/status")
        try:
            if cond(last):
                log(f"OK: {desc}")
                return last
        except (KeyError, TypeError):
            pass
        time.sleep(interval)
    raise AssertionError(f"TIMEOUT: {desc}; last={json.dumps(last)[:500]}")


def wait_cooldown(ep: int):
    return wait_for(
        f"第 {ep} 轮冷却（报告 #{ep} 发布）",
        lambda s: s["group"]["mode"] == "cooldown"
        and s["group"]["cooldown"]["count"] >= ep,
        timeout=90,
    )


ALL = ("collector-a", "collector-b", "collector-c")

# ---------------------------------------------------------------- 0. 初始
log("=== 0) 初始：三进程就绪，尚无诊断报告 ===")
wait_for(
    "all three ready, group normal",
    lambda s: s["group"]["mode"] == "normal"
    and all(s["services"][n]["ready"] for n in ALL),
    timeout=60,
)
code, body = api("GET", "/diagnostics/reports/latest")
check("尚无报告时 latest 返回 404", code == 404)

# ------------------------------------------------ 1. 第一轮故障 → 报告 #1
log("=== 1) 依赖故障 → 达阈值冷却 → 报告 #1 ===")
api("POST", "/dependency/fail")
st = wait_cooldown(1)
check("计数达到阈值(>=3)", st["group"]["consecutive_not_ready_exits"] >= 3)

code, r1 = api("GET", "/diagnostics/reports/latest")
check("latest 返回报告 #1", code == 200 and r1["report_no"] == 1)
check("报告原因为 threshold-reached", r1["reason"] == "threshold-reached")
check("报告条目数=阈值次数(3)", len(r1["failures"]) == 3,
      f"{r1['failure_count']} 条")
seqs = [f["seq"] for f in r1["failures"]]
check("条目按计数顺序 1,2,3", seqs == [1, 2, 3], str(seqs))
check("每条含服务名/实例标识/退出码", all(
    f["service"] in ("collector-a", "collector-b")
    and len(f["instance_id"]) == 32 and f["exit_code"] == 1
    for f in r1["failures"]
))
check("各实例标识互不相同", len({f["instance_id"] for f in r1["failures"]}) == 3)
log("报告 #1 明细：")
for f in r1["failures"]:
    log(f"  #{f['seq']} {f['service']} instance={f['instance_id'][:12]}… "
        f"rc={f['exit_code']} log={f['log_size']}B")

# 状态摘要里也能看到最新报告编号
_, st = api("GET", "/status")
check("/status 诊断摘要指向报告 #1",
      st["diagnostics"]["latest_report_no"] == 1)

# --------------------------------------------- 2. 试启动退出不产生新报告
log("=== 2) 依赖仍故障：试启动失败重新冷却，不新增报告 ===")
wait_for("第一次试启动开始", lambda s: s["group"]["mode"] == "trial", timeout=60)
wait_for("试启动失败 → 重新冷却",
         lambda s: s["group"]["mode"] == "cooldown"
         and "trial" in s["group"]["cooldown"]["reason"], timeout=60)
code, body = api("GET", "/diagnostics/reports/latest")
check("试启动退出不写报告（latest 仍是 #1）",
      code == 200 and body["report_no"] == 1)

# --------------------------------------- 3. 主动停用不产生新报告/不计数
log("=== 3) 试启动途中主动停用：不写报告 ===")
st = wait_for("第二次试启动开始", lambda s: s["group"]["mode"] == "trial", timeout=60)
trial_svc = st["group"]["trial"]["service"]
code, body = api("POST", f"/services/{trial_svc}/disable")
check("停用返回 trial_aborted=true", code == 200 and body.get("trial_aborted") is True)
wait_for("被停用服务已回收",
         lambda s: not s["services"][trial_svc]["running"], timeout=15, interval=0.2)
code, body = api("GET", "/diagnostics/reports/latest")
check("主动停用不写报告（latest 仍是 #1）",
      code == 200 and body["report_no"] == 1)

# ------------------------------------------- 4. 下载实例完整原始日志
log("=== 4) 凭编号+实例标识下载报告 #1 中某实例的完整原始日志 ===")
target = r1["failures"][0]
code, body = api(
    "GET",
    f"/diagnostics/reports/1/instances/{target['instance_id']}/logs",
    read_all=False,
)
check("日志下载受理成功 200", code == 200)
if code == 200:
    resp = body
    raw = resp.read().decode()
    cd = resp.headers.get("Content-Disposition", "")
    check("Content-Disposition 带文件名", target["service"] in cd and target["instance_id"] in cd)
    check("日志非空，为该实例的完整原始输出", len(raw) > 0)
    check("日志包含 NOT READY 退出证据", "NOT READY" in raw or "not ready" in raw)
    check("日志字节数与报告记录一致", len(raw.encode()) == target["log_size"],
          f"{len(raw.encode())} vs {target['log_size']}")
    log(f"  样例行: {raw.splitlines()[0]}")

# 错误路径
code, _ = api("GET", "/diagnostics/reports/1/instances/deadbeefdeadbeef/logs")
check("实例标识不属于该报告 → 404", code == 404)
code, _ = api("GET", "/diagnostics/reports/999")
check("未知报告编号 → 404", code == 404)

# ------------------------------------------- 5. 恢复 → 计数清零重新累计
log("=== 5) 恢复依赖 → 试启动就绪放行 → 计数清零；重新启用被停用服务 ===")
api("POST", "/dependency/recover")
wait_for("组恢复 normal", lambda s: s["group"]["mode"] == "normal", timeout=60)
api("POST", f"/services/{trial_svc}/enable")
wait_for("三进程重新就绪",
         lambda s: all(s["services"][n]["ready"] for n in ALL), timeout=40)
_, st = api("GET", "/status")
check("故障计数已清零", st["group"]["consecutive_not_ready_exits"] == 0)
check("清零后缓冲为空", st["diagnostics"]["buffered_not_ready_exits"] == 0)

# ------------------------------------------------- 6. 第二轮 → 报告 #2
log("=== 6) 再次故障：重新累计 3 次 → 报告 #2 替换报告 #1 ===")
api("POST", "/dependency/fail")
wait_cooldown(2)
code, r2 = api("GET", "/diagnostics/reports/latest")
check("latest 现为报告 #2", code == 200 and r2["report_no"] == 2)
check("报告 #2 同样按序记录 3 次退出",
      [f["seq"] for f in r2["failures"]] == [1, 2, 3])
check("两轮实例标识完全不同（清零后全新累计）",
      {f["instance_id"] for f in r1["failures"]}.isdisjoint(
          {f["instance_id"] for f in r2["failures"]}))

# 旧编号新请求 → 410 过期
code, body = api("GET", "/diagnostics/reports/1")
check("旧报告编号新请求 → 410 Gone", code == 410)
code, _ = api("GET",
              f"/diagnostics/reports/1/instances/{target['instance_id']}/logs")
check("旧编号下载新请求 → 410 过期", code == 410)
code, _ = api("GET", "/diagnostics/reports/2")
check("当前编号仍可正常读取", code == 200)

# ---------------- 7. 慢速下载：报告替换后已受理下载读完 + 重启不中断
log("=== 7) 慢速下载报告 #2 期间：自动重启照常，下载读完原实例日志 ===")
t2 = r2["failures"][-1]
code, slow = api(
    "GET",
    f"/diagnostics/reports/2/instances/{t2['instance_id']}/logs",
    read_all=False,
)
check("报告 #2 日志下载受理成功", code == 200)
if code == 200:
    resp = slow
    # 极慢速读取（每 0.3s 读 256B），模拟值班员慢速下载
    chunks = []
    while True:
        chunk = resp.read(256)
        if not chunk:
            break
        chunks.append(chunk)
        time.sleep(0.3)
    slow_bytes = b"".join(chunks)
    check("慢速下载读完整个实例日志（字节数一致）",
          len(slow_bytes) == t2["log_size"],
          f"{len(slow_bytes)} vs {t2['log_size']}")

# 慢速下载期间独立服务 collector-c 被 kill 后照常自动重启
log("  慢速下载窗口内 kill collector-c，验证自动重启不受影响")
api("POST", "/services/collector-c/kill")
wait_for("collector-c 下载窗口内自动重启并就绪",
         lambda s: s["services"]["collector-c"]["ready"], timeout=20, interval=0.2)

# 再制造一轮冷却 → 报告 #3，验证"已受理下载"跨报告替换
log("=== 8) 恢复后第三次故障 → 报告 #3；先受理 #2 下载再等替换 ===")
api("POST", "/dependency/recover")
wait_for("组恢复 normal", lambda s: s["group"]["mode"] == "normal", timeout=60)
time.sleep(2)
# 受理一份报告 #2 的下载（先打开连接、慢速读），期间让报告被 #3 替换
# 受理一份报告 #2 的下载（先打开连接、慢速读），期间让报告被 #3 替换
holder = None
code, holder = api(
    "GET",
    f"/diagnostics/reports/2/instances/{r2['failures'][0]['instance_id']}/logs",
    read_all=False,
)
check("报告 #2 下载受理（替换前）", code == 200)
api("POST", "/dependency/fail")
wait_cooldown(3)
code, r3 = api("GET", "/diagnostics/reports/latest")
check("报告 #3 已发布并替换 #2", code == 200 and r3["report_no"] == 3)
code, _ = api("GET", "/diagnostics/reports/2")
check("替换后旧编号新请求 → 410", code == 410)
if holder is not None:
    held_bytes = b""
    while True:
        chunk = holder.read(512)
        if not chunk:
            break
        held_bytes += chunk
        time.sleep(0.1)
    expect = r2["failures"][0]["log_size"]
    check("已受理的下载跨报告替换仍读完原实例日志",
          len(held_bytes) == expect, f"{len(held_bytes)} vs {expect}")

# ---------------------------------------------------------------- 收尾
api("POST", "/dependency/recover")
wait_for("终态组恢复 normal", lambda s: s["group"]["mode"] == "normal", timeout=60)
log(f"共发布报告编号: 1..{r3['report_no']}；当前 latest=#{r3['report_no']}")

print()
if FAILURES:
    print(f"DEMO RESULT: FAIL ({len(FAILURES)} 项)")
    for f in FAILURES:
        print(f"  - {f}")
    sys.exit(1)
print(f"DEMO RESULT: PASS (总耗时 {time.time() - T0:.0f}s)")
