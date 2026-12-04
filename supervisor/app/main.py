"""FastAPI 监管器入口：进程状态/冷却/试启动查询，服务启停，依赖故障模拟，诊断报告。"""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from .supervisor import DEPENDENCY_URL, Supervisor

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

sup = Supervisor()


@asynccontextmanager
async def lifespan(app: FastAPI):
    sup.start()
    yield
    await sup.shutdown()


app = FastAPI(title="collector-supervisor", lifespan=lifespan)


class ReadyReport(BaseModel):
    service: str
    token: str


@app.get("/")
async def index():
    return {
        "service": "collector-supervisor",
        "endpoints": [
            "GET  /status",
            "POST /services/{name}/enable",
            "POST /services/{name}/disable",
            "POST /services/{name}/kill   (测试辅助：模拟崩溃)",
            "POST /dependency/fail",
            "POST /dependency/recover",
            "POST /internal/ready         (子进程就绪回调)",
            "GET  /diagnostics/reports/latest                 (最近一份冷却诊断报告)",
            "GET  /diagnostics/reports/{report_no}            (按编号取报告；旧编号 410)",
            "GET  /diagnostics/reports/{report_no}/instances/{instance_id}/logs"
            "  (下载该实例完整原始日志)",
        ],
    }


@app.get("/status")
async def status():
    snap = sup.snapshot()
    snap["dependency"] = await _dependency_state()
    return snap


@app.post("/internal/ready")
async def internal_ready(rep: ReadyReport):
    code, body = await sup.report_ready(rep.service, rep.token)
    return JSONResponse(body, status_code=code)


@app.post("/services/{name}/enable")
async def enable_service(name: str):
    try:
        return await sup.set_enabled(name, True)
    except KeyError:
        raise HTTPException(404, f"unknown service: {name}")


@app.post("/services/{name}/disable")
async def disable_service(name: str):
    try:
        return await sup.set_enabled(name, False)
    except KeyError:
        raise HTTPException(404, f"unknown service: {name}")


@app.post("/services/{name}/kill")
async def kill_service(name: str):
    try:
        killed = await sup.kill(name)
    except KeyError:
        raise HTTPException(404, f"unknown service: {name}")
    if not killed:
        raise HTTPException(409, f"service not running: {name}")
    return {"service": name, "killed": True}


@app.post("/dependency/fail")
async def dependency_fail():
    return await _dependency_admin("fail")


@app.post("/dependency/recover")
async def dependency_recover():
    return await _dependency_admin("recover")


# ---------- 诊断 API：冷却报告 + 实例原始日志下载 ----------
@app.get("/diagnostics/reports/latest")
async def latest_report():
    """本次运行中最近一份冷却报告；尚无报告时 404。"""
    report = await sup.get_latest_report()
    if report is None:
        raise HTTPException(404, "no cooldown report has been published in this run")
    return sup.report_to_dict(report)


@app.get("/diagnostics/reports/{report_no}")
async def get_report(report_no: int):
    status, report = await sup.get_report(report_no)
    if status == "found":
        return sup.report_to_dict(report)
    if status == "expired":
        # 报告已被更新的一份替换：旧编号一律提示过期
        raise HTTPException(
            410,
            f"report {report_no} has been superseded by report {report.report_no}",
        )
    raise HTTPException(404, f"unknown report number: {report_no}")


@app.get("/diagnostics/reports/{report_no}/instances/{instance_id}/logs")
async def download_instance_log(report_no: int, instance_id: str):
    """凭报告编号 + 实例标识下载该实例的完整原始日志。

    路径在监管锁内解析，实际文件传输在锁外流式进行：慢速下载不会阻塞
    reconcile，采集进程照常自动重启；报告随后被替换，已受理的下载仍能
    读完原实例日志（FileResponse 持有独立文件句柄）。
    """
    status, path, filename = await sup.resolve_instance_log(report_no, instance_id)
    if status == "expired":
        _, latest = await sup.get_report(report_no)
        raise HTTPException(
            410,
            f"report {report_no} has been superseded by report {latest.report_no}",
        )
    if status == "unknown":
        raise HTTPException(404, f"unknown report number: {report_no}")
    if status == "unknown-instance":
        raise HTTPException(
            404,
            f"instance {instance_id} is not recorded in report {report_no}",
        )
    if status == "missing":
        raise HTTPException(
            410,
            f"raw log for instance {instance_id} is no longer available",
        )
    # FileResponse 在后台线程分块发送，不占用事件循环/监管锁
    return FileResponse(
        path,
        media_type="text/plain; charset=utf-8",
        filename=filename,
    )


@app.post("/admin/shutdown")
async def admin_shutdown():
    """演示便利：停止全部子进程后退出监管器进程。"""
    await sup.shutdown()
    asyncio.get_running_loop().call_later(0.3, os._exit, 0)
    return {"shutting_down": True}


async def _dependency_admin(action: str):
    try:
        async with httpx.AsyncClient(timeout=3) as client:
            r = await client.post(f"{DEPENDENCY_URL}/admin/{action}")
            return {"ok": r.status_code == 200, "dependency": r.json()}
    except Exception as exc:
        raise HTTPException(502, f"dependency admin unreachable: {exc}")


async def _dependency_state():
    try:
        async with httpx.AsyncClient(timeout=1.5) as client:
            r = await client.get(f"{DEPENDENCY_URL}/health")
            return {
                "url": DEPENDENCY_URL,
                "healthy": r.status_code == 200,
                "status_code": r.status_code,
            }
    except Exception as exc:
        return {"url": DEPENDENCY_URL, "healthy": False, "error": str(exc)}
