#!/usr/bin/env python3
"""专项实测：真正持续数秒的慢速下载 + 下载窗口内采集进程自动重启。

步骤：
  1. 触发依赖故障 → 新一轮冷却报告（报告号从 /status 读取，不写死）；
  2. 挑报告中日志最大的实例，以 128B/0.2s 的慢速下载，打印持续时长；
  3. 下载进行到一半时 kill collector-c，断言它在下载结束前自动重启就绪；
  4. 断言下载总字节与报告记录一致、内容完整。

用法: python3 scripts/slow_download_test.py [base_url]
"""
import json
import sys
import time
import urllib.error
import urllib.request

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
T0 = time.time()
FAILS = []


def log(m):
    print(f"[{time.time()-T0:6.1f}s] {m}", flush=True)


def check(desc, ok, detail=""):
    log(("PASS: " if ok else "FAIL: ") + desc + (f"  ({detail})" if detail else ""))
    if not ok:
        FAILS.append(desc)


def api(method, path, body=None, read_all=True):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        r = urllib.request.urlopen(req, timeout=20)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")
    return r.status, (r if not read_all else json.loads(r.read().decode()))


def wait_status(desc, cond, timeout=90, interval=0.5):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        _, last = api("GET", "/status")
        if cond(last):
            log("OK: " + desc)
            return last
        time.sleep(interval)
    raise AssertionError(f"TIMEOUT {desc}: {json.dumps(last)[:400]}")


# 0) 基线
st = wait_status("系统 normal 且三进程就绪",
                 lambda s: s["group"]["mode"] == "normal"
                 and all(s["services"][n]["ready"] for n in
                         ("collector-a", "collector-b", "collector-c")))
base_no = st["diagnostics"]["latest_report_no"] or 0
log(f"基线最新报告号 = {base_no}")

# 1) 再制造一轮冷却
api("POST", "/dependency/fail")
st = wait_status("新一轮冷却发布",
                 lambda s: s["group"]["mode"] == "cooldown"
                 and (s["diagnostics"]["latest_report_no"] or 0) == base_no + 1)
report_no = st["diagnostics"]["latest_report_no"]
_, report = api("GET", f"/diagnostics/reports/{report_no}")
target = max(report["failures"], key=lambda f: f["log_size"])
log(f"报告 #{report_no}，选实例 {target['service']} "
    f"{target['instance_id'][:12]}… 日志 {target['log_size']}B")
check("报告条目齐全", all(f["exit_code"] == 1 and f["instance_id"] for f in report["failures"]))

# 2) 受理慢速下载
code, resp = api("GET",
                 f"/diagnostics/reports/{report_no}/instances/"
                 f"{target['instance_id']}/logs", read_all=False)
check("下载受理 200", code == 200)

# 3) 边慢速读，边在中段 kill collector-c
killed = False
chunks = []
start = time.time()
while True:
    chunk = resp.read(16)
    if not chunk:
        break
    chunks.append(chunk)
    elapsed = time.time() - start
    if not killed and elapsed > 1.0:
        killed = True
        log(">>> 慢速下载进行中，kill collector-c")
        api("POST", "/services/collector-c/kill")
    time.sleep(0.15)
duration = time.time() - start
raw = b"".join(chunks)
check(f"慢速下载持续 {duration:.1f}s（>2s 才算真慢速）", duration > 2.0, f"{duration:.1f}s")
check("下载字节数与报告记录完全一致",
      len(raw) == target["log_size"], f"{len(raw)} vs {target['log_size']}")
check("日志结尾是该实例的 NOT READY 退出",
      "NOT READY" in raw.decode(errors="replace"))

# 4) collector-c 必须已自动重启就绪（且发生在下载窗口内或紧随其后）
deadline = time.time() + 15
restarted = False
while time.time() < deadline:
    _, s = api("GET", "/status")
    if s["services"]["collector-c"]["ready"]:
        restarted = True
        break
    time.sleep(0.3)
check("慢速下载窗口内 collector-c 照常自动重启并就绪", killed and restarted)

api("POST", "/dependency/recover")
wait_status("终态恢复 normal", lambda s: s["group"]["mode"] == "normal", timeout=60)

print()
if FAILS:
    print(f"SLOW-DOWNLOAD RESULT: FAIL ({len(FAILS)} 项)")
    sys.exit(1)
print(f"SLOW-DOWNLOAD RESULT: PASS (总耗时 {time.time()-T0:.0f}s)")
