"""FastAPI 接口层：园区 IPv6 双上联切换演练（单网段）。

时间为可推进的虚拟时钟，全部状态保存在进程内存中。
启动后访问 /docs 可交互演示。
"""

from __future__ import annotations

from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from .state import DrillError, LinkName, state

app = FastAPI(
    title="园区 IPv6 双上联切换演练（单网段）",
    version="1.1.0",
    description=(
        "录入旧线/新线两条上联的 /64 前缀、租约截止与链路状态，"
        "从旧线正常通告开始；支持推进虚拟时间、续租、改链路状态、执行切换，"
        "并查询当前 RA 通告前缀/寿命与指定源地址的出口选路。"
        "另支持静态 IPv6 地址申请：地址须属于仍在通告的前缀，"
        "经 2 个虚拟秒撞址探测（同址探测重叠即双判冲突）、无冲突且前缀未到期才启用，"
        "启用地址随前缀到期失效，可按申请编号查询，快进跨越启用/失效也能还原各自时刻。"
    ),
)


class SetupRequest(BaseModel):
    old_prefix: str = Field(..., description="旧线上联的 /64 IPv6 前缀", examples=["2001:db8:1::/64"])
    old_lease_seconds: int = Field(..., gt=0, description="旧前缀租约有效时长（虚拟秒，从 0 时刻起）", examples=[3600])
    new_prefix: str = Field(..., description="新线上联的 /64 IPv6 前缀", examples=["2001:db8:2::/64"])
    new_lease_seconds: int = Field(..., gt=0, description="新前缀租约有效时长（虚拟秒，从 0 时刻起）", examples=[7200])


class AdvanceRequest(BaseModel):
    seconds: int = Field(..., ge=0, description="推进的虚拟秒数")


class RenewRequest(BaseModel):
    seconds: int = Field(..., gt=0, description="续租秒数，只延长有效期（首选寿命按规则处理）")


class LinkStateRequest(BaseModel):
    online: bool = Field(..., description="true=在线，false=离线")


class AddressRequest(BaseModel):
    host: str = Field(
        ...,
        min_length=1,
        description="提交申请的主机标识，例如 host-a",
        examples=["host-a"],
    )
    address: str = Field(
        ...,
        description="待启用的静态 IPv6 地址，必须属于仍在通告的 /64 前缀",
        examples=["2001:db8:1::1234"],
    )


@app.exception_handler(DrillError)
async def drill_error_handler(_request, exc: DrillError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"error": exc.reason, "message": exc.message},
    )


def _snapshot_dict(name: LinkName) -> dict:
    return state.link_snapshots()[name].__dict__.copy()


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.post("/setup", tags=["初始化"], summary="录入两条上联（重置演练，从旧线正常通告开始）")
def setup(req: SetupRequest) -> dict:
    state.setup(
        old_prefix=req.old_prefix,
        old_lease_seconds=req.old_lease_seconds,
        new_prefix=req.new_prefix,
        new_lease_seconds=req.new_lease_seconds,
    )
    return status(None)


@app.post("/time/advance", tags=["虚拟时钟"], summary="推进虚拟时间")
def advance_time(req: AdvanceRequest) -> dict:
    now = state.advance(req.seconds)
    return {"now": now, "advanced_seconds": req.seconds, **status(None)}


@app.post("/links/{name}/renew", tags=["上联管理"], summary="续租：到期前延长有效期")
def renew_link(name: LinkName, req: RenewRequest) -> dict:
    snap = state.renew(name, req.seconds)
    return {"renewed": name, "renew_seconds": req.seconds, "link": snap.__dict__, **status(None)}


@app.put("/links/{name}/state", tags=["上联管理"], summary="更改链路在线/离线状态")
def change_link_state(name: LinkName, req: LinkStateRequest) -> dict:
    snap = state.set_online(name, req.online)
    return {"changed": name, "online": req.online, "link": snap.__dict__, **status(None)}


@app.post("/switch", tags=["切换"], summary="执行上联切换（以生效瞬间状态为准，失败则原样退回）")
def switch_uplinks() -> dict:
    result = state.switch()
    return {**result, **status(None)}


@app.get("/status", tags=["查询"], summary="一次返回当前通告前缀/寿命及（可选）指定源地址的出口")
def status(
    source: Optional[str] = Query(
        default=None,
        description="可选：要查询出口的 IPv6 源地址，例如 2001:db8:1::1234",
    ),
) -> dict:
    payload: dict = {
        "now": state.now,
        "switched": state.switched,
        "initialized": state.initialized,
        "advertised_prefixes": state.advertised_prefixes() if state.initialized else [],
        "links": (
            {name: snap.__dict__ for name, snap in state.link_snapshots().items()}
            if state.initialized
            else {}
        ),
    }
    if source is not None:
        route = state.route_source(source)
        payload["source_route"] = route.__dict__
    return payload


@app.post(
    "/addresses",
    tags=["静态地址申请"],
    summary="提交静态 IPv6 地址申请（2 虚拟秒撞址探测，无冲突且前缀有效才启用）",
)
def submit_address(req: AddressRequest) -> dict:
    app_record = state.submit_address(host=req.host, address=req.address)
    return {"now": state.now, "application": app_record.to_dict()}


@app.get(
    "/addresses",
    tags=["静态地址申请"],
    summary="查询地址申请列表（可按主机过滤；查询即对账，反映快进后的最新状态）",
)
def list_addresses(
    host: Optional[str] = Query(default=None, description="可选：仅返回该主机的申请"),
) -> dict:
    apps = state.list_applications(host=host)
    return {"now": state.now, "applications": [a.to_dict() for a in apps]}


@app.get(
    "/addresses/{application_id}",
    tags=["静态地址申请"],
    summary="按申请编号查询结果",
)
def get_address(application_id: int) -> dict:
    app_record = state.get_application(application_id)
    if app_record is None:
        raise HTTPException(status_code=404, detail="申请编号不存在")
    return {"now": state.now, "application": app_record.to_dict()}


@app.post("/reset", tags=["初始化"], summary="清空演练状态（含全部地址申请）")
def reset() -> dict:
    state.reset()
    return {"reset": True, "initialized": False, "now": 0, "switched": False}
