"""矿山安全监察管理平台 — 跨模块业务规则引擎。

实现10条真实跨模块数据流、业务规则校验和3类岗位准入规则。
所有规则通过 store 读写内存数据，不引入外部依赖。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from app.store import store


# ---------------------------------------------------------------------------
# Gas concentration thresholds
# ---------------------------------------------------------------------------
GAS_ALERT_THRESHOLD = 1.0        # 瓦斯浓度 >= 1.0% 触发预警
GAS_EMERGENCY_THRESHOLD = 1.5    # 瓦斯浓度 >= 1.5% 触发紧急停产
CO_ALERT_THRESHOLD = 24          # 一氧化碳 >= 24ppm 触发报警

# License expiry window
LICENSE_EXPIRY_WARNING_DAYS = 30

# Rectification deadline tolerance
RECTIFY_OVERDUE_DAYS = 0         # 超过整改期限即标记逾期


# ===========================================================================
# Cross-module flow 1: 矿山登记 → 证照管理 → 井巷设计
# ===========================================================================

def flow_mine_to_license(mine_id: int) -> dict[str, Any]:
    """检查矿山登记状态以决定证照管理是否可确认。"""
    mine = store.find("mine_register", mine_id)
    if mine is None:
        return {"ok": False, "message": f"矿山 {mine_id} 不存在", "mine": None}
    if mine.get("status") != "已确认":
        return {"ok": False, "message": f"矿山 {mine.get('矿山名称')} 尚未确认，无法颁发证照", "mine": mine}
    return {"ok": True, "message": "", "mine": mine}


def flow_license_to_shaft(mine_id: int) -> dict[str, Any]:
    """井巷设计前提：矿山已确认且持有效证照。"""
    mine_result = flow_mine_to_license(mine_id)
    if not mine_result["ok"]:
        return mine_result
    # 检查有效证照（通过 mine_id 字段匹配）
    licenses = [
        row for row in store.rows("license_mgr")
        if row.get("mine_id") == mine_id and row.get("status") == "已确认"
    ]
    if not licenses:
        return {"ok": False, "message": f"矿山没有有效证照，无法进行井巷设计", "mine": mine_result["mine"]}
    return {"ok": True, "message": "", "mine": mine_result["mine"], "licenses": licenses}


# ===========================================================================
# Cross-module flow 2: 井巷设计 → 通风系统 → 瓦斯监测
# ===========================================================================

def flow_shaft_to_ventilation(shaft_id: int) -> dict[str, Any]:
    """通风系统仅对井巷设计中已确认的巷道生效。"""
    shaft = store.find("shaft_plan", shaft_id)
    if shaft is None:
        return {"ok": False, "message": f"巷道方案 {shaft_id} 不存在"}
    if shaft.get("status") != "已确认":
        return {"ok": False, "message": f"巷道方案 {shaft.get('巷道类型')} 尚未确认"}
    return {"ok": True, "message": "", "shaft": shaft}


def flow_ventilation_to_gas(vent_id: int) -> dict[str, Any]:
    """瓦斯监测点引用通风分区，仅已确认通风方案有效。"""
    vent = store.find("ventilation", vent_id)
    if vent is None:
        return {"ok": False, "message": f"通风方案 {vent_id} 不存在"}
    if vent.get("status") != "已确认":
        return {"ok": False, "message": f"通风方案尚未确认"}
    return {"ok": True, "message": "", "ventilation": vent}


# ===========================================================================
# Cross-module flow 3: 瓦斯监测 → 巡检计划 → 巡检记录
# ===========================================================================

def _parse_gas(row: dict[str, Any]) -> float:
    try:
        return float(str(row.get("瓦斯浓度", "0")).replace("%", ""))
    except ValueError:
        return 0.0


def _parse_co(row: dict[str, Any]) -> float:
    try:
        return float(str(row.get("一氧化碳", "0")))
    except ValueError:
        return 0.0


def gas_alert_level(row: dict[str, Any]) -> str:
    """单条监测记录的预警级别；0.35% 且 CO 正常时为 normal。"""
    gas_val = _parse_gas(row)
    co_val = _parse_co(row)
    if gas_val >= GAS_EMERGENCY_THRESHOLD:
        return "emergency"
    if gas_val >= GAS_ALERT_THRESHOLD:
        return "alert"
    if co_val >= CO_ALERT_THRESHOLD:
        return "co_alert"
    return "normal"


# 巡检工单状态：只有非终态、未被撤回的才算“有效待执行”
INSPECT_ACTIVE_STATUSES = ("草稿", "待确认", "已确认")
INSPECT_CLOSED_STATUSES = ("已撤回",)


def _plan_code(plan: dict[str, Any]) -> str:
    return str(plan.get("登记编号", ""))


def _grants_actual_receipt(plan: dict[str, Any]) -> bool:
    """判断旧工单是否已有“实际受理回执”。

    现场完成凭据（inspect_log）或现场备注都代表现场已真正接手，
    这类工单不能当成可清理的重复项。
    """
    if plan.get("现场完成凭据"):
        return True
    if str(plan.get("现场备注", "")).strip():
        return True
    if plan.get("受理回执"):
        return True
    return False


def _linked_log(plan: dict[str, Any]) -> dict[str, Any] | None:
    plan_id = plan.get("id")
    for row in store.rows("inspect_log"):
        if row.get("inspect_plan_id") == plan_id:
            return row
    return None


def gas_plans_for(gas_id: int) -> list[dict[str, Any]]:
    """同一监测记录（登记编号 INSP-G<gas_id>）下的全部巡检工单。"""
    code = f"INSP-G{gas_id}"
    return [row for row in store.rows("inspect_plan") if _plan_code(row) == code]


def effective_inspect_plan(gas_id: int) -> dict[str, Any] | None:
    """返回某条瓦斯监测记录唯一有效的巡检工单。

    优先级：已有现场完成凭据的历史工单 > 其它未撤回工单 > 草稿。
    找不到则返回 None。
    """
    plans = [p for p in gas_plans_for(gas_id) if p.get("status") not in INSPECT_CLOSED_STATUSES]
    if not plans:
        return None
    completed = [p for p in plans if _grants_actual_receipt(p) or _linked_log(p) is not None]
    if completed:
        return sorted(completed, key=lambda p: int(p.get("id", 0)))[0]
    return sorted(plans, key=lambda p: int(p.get("id", 0)))[0]


def _merge_historical_duplicates(gas_id: int) -> list[dict[str, Any]]:
    """把同一监测记录下多出来的旧工单收敛到唯一有效工单。

    已实地完成的旧工单保留原编号、现场完成凭据和现场备注；
    未完成又不能证明有受理回执的重复项，收回成“已撤回 / 缺项处理”。
    """
    plans = gas_plans_for(gas_id)
    if len(plans) <= 1:
        return []
    canonical = effective_inspect_plan(gas_id)
    retired: list[dict[str, Any]] = []
    for plan in plans:
        if plan is canonical:
            continue
        if _grants_actual_receipt(plan) or _linked_log(plan) is not None:
            # 现场真实办过：保持原样，只把它挂到有效工单上，不伪造撤回
            plan["duplicate_of"] = canonical.get("id")
            continue
        plan["status"] = "已撤回"
        plan["pending"] = False
        plan["abnormal"] = False
        plan["退回原因"] = "重复派单，转缺项处理"
        plan["缺项处理"] = True
        plan["duplicate_of"] = canonical.get("id")
        retired.append(plan)
    return retired


def _dispatch_receipt(plan: dict[str, Any], canonical: dict[str, Any]) -> dict[str, Any]:
    """生成实际受理回执：说明本次派单落到哪张工单。"""
    return {
        "受理编号": _plan_code(plan),
        "巡检计划id": plan.get("id"),
        "有效工单id": canonical.get("id") if canonical else None,
        "状态": plan.get("status"),
        "现场完成凭据": plan.get("现场完成凭据"),
        "现场备注": plan.get("现场备注"),
        "说明": "派单已受理，同号工单已收敛为唯一有效巡检工单",
    }


def gas_dispatch_summary(gas_id: int) -> dict[str, Any]:
    """瓦斯监测的交接视图：唯一有效巡检工单 + 交班待办 + 回执。"""
    canonical = effective_inspect_plan(gas_id)
    if canonical is None:
        return {"gas_id": gas_id, "ok": False, "message": "该监测记录尚无巡检工单", "plan": None, "pending": []}
    receipt = canonical.get("受理回执") or _dispatch_receipt(canonical, canonical)
    pending = [
        {
            "巡检计划id": p.get("id"),
            "登记编号": _plan_code(p),
            "状态": p.get("status"),
            "退回原因": p.get("退回原因", ""),
            "缺项处理": p.get("缺项处理", False),
        }
        for p in gas_plans_for(gas_id)
        if p is not canonical
    ]
    return {
        "gas_id": gas_id,
        "ok": True,
        "message": f"唯一有效巡检工单 {_plan_code(canonical)}（id={canonical.get('id')}）",
        "plan": canonical,
        "receipt": receipt,
        "pending": pending,
    }


def check_gas_thresholds() -> list[dict[str, Any]]:
    """检查所有已确认的瓦斯监测记录，返回超阈值记录列表。"""
    alerts: list[dict[str, Any]] = []
    for row in store.rows("gas_monitor"):
        if row.get("status") != "已确认":
            continue
        level = gas_alert_level(row)
        if level != "normal":
            alerts.append({
                **row,
                "alert_level": level,
                "gas_value": _parse_gas(row),
                "co_value": _parse_co(row),
            })
    return alerts


def gas_trigger_inspect_plan(gas_id: int) -> dict[str, Any]:
    """瓦斯超阈值自动生成巡检计划。

    同一条监测记录只保留一张待执行巡检：首次派单、以及丢回执后的重试，
    都会返回同一张有效工单。遇到历史同号重复单时先收敛，再给出实际受理回执。
    不同监测记录各自独立派单。
    """
    gas = store.find("gas_monitor", gas_id)
    if gas is None:
        return {"ok": False, "message": f"监测记录 {gas_id} 不存在"}
    if gas.get("status") != "已确认":
        return {"ok": False, "message": "监测记录未确认"}

    alert_level = gas_alert_level(gas)
    gas_val = _parse_gas(gas)
    # 来源核对沿用既有阈值口径：只看瓦斯浓度，0.35% 及未确认记录不派单
    if gas_val < GAS_ALERT_THRESHOLD:
        return {"ok": False, "message": f"瓦斯浓度 {gas_val}% 未达预警阈值"}

    retired = _merge_historical_duplicates(gas_id)
    canonical = effective_inspect_plan(gas_id)
    receipt: dict[str, Any] | None = None

    if canonical is None:
        plans = store.rows("inspect_plan")
        new_id = max((int(row.get("id", 0)) for row in plans), default=0) + 1
        canonical = {
            "id": new_id,
            "巡检区域": f"{gas.get('监测位置', '')} 瓦斯预警巡检",
            "巡检项目": "瓦斯浓度、一氧化碳浓度、通风状态",
            "计划日期": date.today().isoformat(),
            "检查班组": "安监班组A",
            "登记编号": f"INSP-G{gas_id}",
            "负责人": gas.get("负责人", "安监员"),
            "生效版本": "v1",
            "备注说明": f"由瓦斯监测记录 {gas_id} 自动触发（浓度 {gas_val}%）",
            "status": "已确认",
            "pending": False,
            "abnormal": alert_level == "emergency",
            "trigger_gas_id": gas_id,
            "mine_id": gas.get("mine_id"),
        }
        plans.append(canonical)
        message = f"已自动生成巡检计划 {new_id}"
    else:
        # 重复派单/丢回执重试：不新增同号工单，复用唯一有效工单
        message = f"巡检计划 {_plan_code(canonical)} 已存在，沿用唯一有效工单 {canonical.get('id')}"

    # 已有实地巡检凭据的历史工单沿用原编号和现场备注，不重建状态；
    # 其余有效工单记录本次实际受理回执。
    receipt = _dispatch_receipt(canonical, canonical)
    if not (canonical.get("现场完成凭据") or _linked_log(canonical) is not None):
        canonical["受理回执"] = receipt

    # 回写瓦斯监测的交班待办；已排定的班组和日期要保留，不能被重试冲掉
    scheduled = canonical.get("排定回执")
    gas["交班待办"] = {
        "巡检计划id": canonical.get("id"),
        "登记编号": _plan_code(canonical),
        "状态": "已排定" if scheduled else canonical.get("status"),
        "检查班组": canonical.get("检查班组"),
        "计划日期": canonical.get("计划日期"),
        "现场完成凭据": canonical.get("现场完成凭据"),
        "现场备注": canonical.get("现场备注"),
        "回执": receipt,
    }
    gas["派单回执"] = receipt

    return {
        "ok": True,
        "message": message,
        "plan": canonical,
        "receipt": receipt,
        "retired": retired,
    }


def schedule_inspect_plan(plan_id: int, team: str | None = None, note: str | None = None) -> dict[str, Any]:
    """排定巡检：只接受唯一有效巡检工单，并把排定结果回写到瓦斯监测交班待办。"""
    plan = store.find("inspect_plan", plan_id)
    if plan is None:
        return {"ok": False, "message": f"巡检任务 {plan_id} 不存在"}
    gas_id = plan.get("trigger_gas_id")
    effective = effective_inspect_plan(int(gas_id)) if gas_id is not None else None
    effective_id = effective.get("id") if effective else None
    if plan.get("status") == "已撤回":
        return {
            "ok": False,
            "message": f"巡检任务 {plan_id} 是重复派单已退回，不可排定，需走缺项处理",
            "effective_plan_id": effective_id,
        }
    if plan.get("status") == "已确认" and gas_id is None:
        # 普通计划允许重复排定，这里只做状态保持
        pass

    if gas_id is not None:
        if effective is None or effective.get("id") != plan.get("id"):
            return {
                "ok": False,
                "message": f"巡检任务 {plan_id} 不是 {_plan_code(plan)} 的唯一有效工单，请使用 {effective_id}",
                "effective_plan_id": effective_id,
            }

    if team:
        plan["检查班组"] = team
    if note:
        plan["备注说明"] = note
    plan["status"] = "已确认"
    plan["pending"] = False
    plan.setdefault("排定回执", {})
    receipt = {
        "巡检计划id": plan.get("id"),
        "登记编号": _plan_code(plan),
        "检查班组": plan.get("检查班组"),
        "计划日期": plan.get("计划日期"),
        "备注": plan.get("备注说明"),
    }
    plan["排定回执"] = receipt

    if gas_id is not None:
        gas = store.find("gas_monitor", int(gas_id))
        if gas is not None:
            gas["交班待办"] = {
                "巡检计划id": plan.get("id"),
                "登记编号": _plan_code(plan),
                "状态": "已排定",
                "检查班组": plan.get("检查班组"),
                "计划日期": plan.get("计划日期"),
                "回执": receipt,
            }
    return {"ok": True, "message": f"巡检任务 {_plan_code(plan)} 已排定给 {plan.get('检查班组')}", "plan": plan, "receipt": receipt}


def withdraw_duplicate_plan(plan_id: int, reason: str | None = None) -> dict[str, Any]:
    """撤回旧重复工单，并转入缺项处理（未完成项）。"""
    plan = store.find("inspect_plan", plan_id)
    if plan is None:
        return {"ok": False, "message": f"巡检任务 {plan_id} 不存在"}
    gas_id = plan.get("trigger_gas_id")
    if gas_id is not None:
        canonical = effective_inspect_plan(int(gas_id))
        if canonical is not None and canonical.get("id") == plan.get("id"):
            return {"ok": False, "message": f"巡检任务 {plan_id} 是唯一有效工单，不可撤回"}
    if _grants_actual_receipt(plan) or _linked_log(plan) is not None:
        return {"ok": False, "message": f"巡检任务 {plan_id} 已有现场完成凭据，不可按重复单撤回"}

    plan["status"] = "已撤回"
    plan["pending"] = False
    plan["退回原因"] = reason or "重复派单，转缺项处理"
    plan["缺项处理"] = True
    return {"ok": True, "message": f"巡检任务 {plan_id} 已退回，可进入缺项处理", "plan": plan}


# ===========================================================================
# Cross-module flow 4: 巡检记录 → 隐患整改
# ===========================================================================

def inspect_log_to_hazard(log_id: int) -> dict[str, Any]:
    """巡检记录中检查结论为不合格时，自动生成隐患整改记录。"""
    log = store.find("inspect_log", log_id)
    if log is None:
        return {"ok": False, "message": f"巡检记录 {log_id} 不存在"}
    if log.get("status") != "已确认":
        return {"ok": False, "message": "巡检记录未确认"}

    conclusion = str(log.get("检查结论", ""))
    if "合格" in conclusion and "不合格" not in conclusion:
        return {"ok": False, "message": "巡检结论合格，无需生成隐患"}

    # 自动创建隐患整改
    hazards = store.rows("hazard_rectify")
    new_id = max((int(row.get("id", 0)) for row in hazards), default=0) + 1
    hazard = {
        "id": new_id,
        "隐患描述": f"{log.get('检查点位', '')}：{log.get('问题描述', '检查不合格')}",
        "风险等级": "高风险" if log.get("abnormal") else "中风险",
        "整改措施": "立即停止作业，进行隐患排查与整改",
        "整改期限": (date.today() + timedelta(days=7)).isoformat(),
        "登记编号": f"HAZA-L{log_id}",
        "负责人": log.get("负责人", "安监员"),
        "生效版本": "v1",
        "备注说明": f"由巡检记录 {log_id} 自动生成",
        "status": "草稿",
        "pending": True,
        "abnormal": log.get("abnormal", False),
        "source_inspect_log_id": log_id,
    }
    hazards.append(hazard)
    return {"ok": True, "message": f"已自动生成隐患整改 {new_id}", "hazard": hazard}


# ===========================================================================
# Cross-module flow 5: 隐患整改 → 整改验收
# ===========================================================================

def verify_hazard_rectify(hazard_id: int) -> dict[str, Any]:
    """整改验收关联隐患整改，每个隐患只能验收一次。"""
    hazard = store.find("hazard_rectify", hazard_id)
    if hazard is None:
        return {"ok": False, "message": f"隐患单 {hazard_id} 不存在"}
    if hazard.get("status") != "已确认":
        return {"ok": False, "message": "隐患尚未整改完成，不可验收"}

    # 检查是否已有验收记录
    for row in store.rows("rectify_verify"):
        if str(row.get("登记编号", "")) == f"RECT-H{hazard_id}":
            return {"ok": False, "message": f"隐患单 {hazard_id} 已有验收记录", "existing": row}

    return {"ok": True, "message": "", "hazard": hazard}


# ===========================================================================
# Cross-module flow 6: 应急预案 → 演练记录 → 安全培训
# ===========================================================================

def flow_plan_to_drill(plan_id: int) -> dict[str, Any]:
    """演练记录关联应急预案，仅已确认预案可执行演练。"""
    plan = store.find("emergency_plan", plan_id)
    if plan is None:
        return {"ok": False, "message": f"应急预案 {plan_id} 不存在"}
    if plan.get("status") != "已确认":
        return {"ok": False, "message": "应急预案尚未确认"}
    return {"ok": True, "message": "", "plan": plan}


def drill_to_training(drill_id: int) -> dict[str, Any]:
    """演练评估得分低于60分或参演人数不足时，建议安排安全培训。"""
    drill = store.find("drill_record", drill_id)
    if drill is None:
        return {"ok": False, "message": f"演练记录 {drill_id} 不存在"}
    if drill.get("status") != "已确认":
        return {"ok": False, "message": "演练记录未确认"}

    try:
        score = float(str(drill.get("评估得分", "0")))
    except ValueError:
        score = 0

    try:
        participants = int(str(drill.get("参演人数", "0")))
    except ValueError:
        participants = 0

    needs_training = score < 60 or participants < 10
    reason = ""
    if score < 60:
        reason += f"演练得分 {score} 低于60分；"
    if participants < 10:
        reason += f"参演人数 {participants} 不足10人；"

    return {
        "ok": True,
        "needs_training": needs_training,
        "reason": reason.strip("；"),
        "drill": drill,
    }


# ===========================================================================
# Cross-module flow 7: 设备检测 → 物资供应
# ===========================================================================

def equip_inspect_to_supply(inspect_id: int) -> dict[str, Any]:
    """设备检测不合格时自动生成物资供应申请。"""
    insp = store.find("equip_inspect", inspect_id)
    if insp is None:
        return {"ok": False, "message": f"检测记录 {inspect_id} 不存在"}
    if insp.get("status") != "已确认":
        return {"ok": False, "message": "检测记录未确认"}

    result = str(insp.get("检测结果", ""))
    if "合格" in result and "不合格" not in result:
        return {"ok": False, "message": "设备检测合格，无需补充物资"}

    # 自动生成物资申请
    supplies = store.rows("supply_chain")
    new_id = max((int(row.get("id", 0)) for row in supplies), default=0) + 1
    supply = {
        "id": new_id,
        "物资名称": f"{insp.get('设备名称', '')} 备件及维修材料",
        "规格型号": f"检测问题: {result}",
        "申请数量": 1,
        "紧急程度": "紧急" if insp.get("abnormal") else "普通",
        "登记编号": f"SUPP-E{inspect_id}",
        "负责人": insp.get("负责人", "矿长"),
        "生效版本": "v1",
        "备注说明": f"由设备检测记录 {inspect_id} 自动生成",
        "status": "草稿",
        "pending": True,
        "abnormal": insp.get("abnormal", False),
        "source_equip_inspect_id": inspect_id,
    }
    supplies.append(supply)
    return {"ok": True, "message": f"已自动生成物资申请 {new_id}", "supply": supply}


# ===========================================================================
# Cross-module flow 8: 事故上报 → 隐患整改 → 闭坑审查
# ===========================================================================

def accident_to_hazard(accident_id: int) -> dict[str, Any]:
    """事故上报后自动创建相关隐患整改项。"""
    acc = store.find("accident_log", accident_id)
    if acc is None:
        return {"ok": False, "message": f"事故记录 {accident_id} 不存在"}
    if acc.get("status") != "已确认":
        return {"ok": False, "message": "事故记录未确认"}

    hazards = store.rows("hazard_rectify")
    new_id = max((int(row.get("id", 0)) for row in hazards), default=0) + 1
    hazard = {
        "id": new_id,
        "隐患描述": f"事故 {acc.get('事故类型', '')} 相关隐患排查 ({acc.get('初步原因', '')})",
        "风险等级": "高风险",
        "整改措施": f"针对事故原因 {acc.get('初步原因', '')} 进行全面排查整改",
        "整改期限": (date.today() + timedelta(days=3)).isoformat(),
        "登记编号": f"HAZA-A{accident_id}",
        "负责人": acc.get("负责人", "安监员"),
        "生效版本": "v1",
        "备注说明": f"由事故记录 {accident_id} 自动生成",
        "status": "已确认",
        "pending": False,
        "abnormal": True,
        "source_accident_id": accident_id,
    }
    hazards.append(hazard)
    return {"ok": True, "message": f"已自动生成隐患整改 {new_id}", "hazard": hazard}


def check_closure_prerequisites() -> dict[str, Any]:
    """闭坑审查前置条件检查。"""
    # 1) 所有隐患整改必须已完成
    open_hazards = [
        row for row in store.rows("hazard_rectify")
        if row.get("status") in ("草稿", "待确认")
    ]

    # 2) 检查是否有未处理事故
    open_accidents = [
        row for row in store.rows("accident_log")
        if row.get("status") not in ("已确认", "已撤回")
    ]

    # 3) 环评记录是否全部达标
    env_records = store.rows("env_impact")
    env_failures = [
        row for row in env_records
        if str(row.get("达标状况", "")) != "达标"
    ]

    can_close = len(open_hazards) == 0 and len(open_accidents) == 0 and len(env_failures) == 0

    blockers: list[str] = []
    if open_hazards:
        blockers.append(f"有 {len(open_hazards)} 条隐患未整改完成")
    if open_accidents:
        blockers.append(f"有 {len(open_accidents)} 条事故未结案")
    if env_failures:
        blockers.append(f"有 {len(env_failures)} 条环评不达标")

    return {
        "can_close": can_close,
        "blockers": blockers,
        "open_hazards": len(open_hazards),
        "open_accidents": len(open_accidents),
        "env_failures": len(env_failures),
    }


# ===========================================================================
# Cross-module flow 9: 环境影响 → 闭坑审查
# ===========================================================================

def env_for_closure(mine_id: int) -> dict[str, Any]:
    """获取指定矿山的环评汇总数据，供闭坑审查使用。"""
    env_rows = store.rows("env_impact")
    mine_env = [
        row for row in env_rows
        if row.get("mine_id") == mine_id
    ]
    compliant = [row for row in mine_env if str(row.get("达标状况", "")) == "达标"]
    non_compliant = [row for row in mine_env if str(row.get("达标状况", "")) != "达标"]

    return {
        "ok": True,
        "mine_id": mine_id,
        "total": len(mine_env),
        "compliant": len(compliant),
        "non_compliant": len(non_compliant),
        "can_proceed": len(non_compliant) == 0,
        "records": mine_env,
    }


# ===========================================================================
# Cross-module flow 10: 班前会管理 → 巡检计划
# ===========================================================================

def foreman_to_inspect(foreman_id: int) -> dict[str, Any]:
    """根据班前会出勤情况分配巡检人员。"""
    foreman = store.find("foreman_shift", foreman_id)
    if foreman is None:
        return {"ok": False, "message": f"班前记录 {foreman_id} 不存在"}
    if foreman.get("status") != "已确认":
        return {"ok": False, "message": "班前记录未确认"}

    try:
        shift_enrollment = int(str(foreman.get("出勤人数", "0")))
    except ValueError:
        shift_enrollment = 0

    work_area = str(foreman.get("作业面", ""))

    if shift_enrollment < 3:
        return {"ok": False, "message": f"出勤人数 {shift_enrollment} 不足，无法分配巡检任务", "available": shift_enrollment}

    # 按出勤人数创建巡检计划
    inspect_teams = max(1, shift_enrollment // 3)
    plans = store.rows("inspect_plan")
    created: list[dict[str, Any]] = []
    for i in range(inspect_teams):
        new_id = max((int(row.get("id", 0)) for row in plans), default=0) + 1
        plan = {
            "id": new_id,
            "巡检区域": f"{work_area} 第{i+1}组区域",
            "巡检项目": "安全设施、通风状态、瓦斯浓度",
            "计划日期": date.today().isoformat(),
            "检查班组": f"班次{i+1}组",
            "登记编号": f"INSP-F{foreman_id}-{i+1}",
            "负责人": foreman.get("负责人", "安监员"),
            "生效版本": "v1",
            "备注说明": f"由班前会记录 {foreman_id} 出勤 {shift_enrollment} 人自动分配",
            "status": "已确认",
            "pending": False,
            "abnormal": False,
            "source_foreman_id": foreman_id,
        }
        plans.append(plan)
        created.append(plan)

    return {
        "ok": True,
        "message": f"已创建 {len(created)} 个巡检计划",
        "plans": created,
        "available": shift_enrollment,
    }


# ===========================================================================
# Business validation rules (independent validators)
# ===========================================================================

def validate_gas_threshold(values: dict[str, Any]) -> tuple[bool, str]:
    """校验瓦斯浓度阈值。"""
    gas_str = str(values.get("瓦斯浓度", "0")).replace("%", "")
    try:
        gas_val = float(gas_str)
    except ValueError:
        return False, "瓦斯浓度必须是数值"

    if gas_val >= GAS_EMERGENCY_THRESHOLD:
        return True, f"警报：瓦斯浓度 {gas_val}% 已达紧急停产阈值 {GAS_EMERGENCY_THRESHOLD}%"
    elif gas_val >= GAS_ALERT_THRESHOLD:
        return True, f"预警：瓦斯浓度 {gas_val}% 已达预警阈值 {GAS_ALERT_THRESHOLD}%"
    return True, "正常"


def check_license_expiry() -> list[dict[str, Any]]:
    """检查证照即将过期（30天以内）。"""
    expiring: list[dict[str, Any]] = []
    today = date.today()
    for row in store.rows("license_mgr"):
        if row.get("status") != "已确认":
            continue
        expiry_str = str(row.get("有效期至", ""))
        try:
            expiry = date.fromisoformat(expiry_str)
            days_left = (expiry - today).days
            if days_left <= LICENSE_EXPIRY_WARNING_DAYS:
                expiring.append({**row, "days_left": days_left})
        except ValueError:
            pass
    return expiring


def check_rectify_overdue() -> list[dict[str, Any]]:
    """检查逾期的隐患整改项。"""
    overdue: list[dict[str, Any]] = []
    today = date.today()
    for row in store.rows("hazard_rectify"):
        if row.get("status") in ("已撤回", "已确认"):
            continue
        deadline_str = str(row.get("整改期限", ""))
        try:
            deadline = date.fromisoformat(deadline_str)
            days_overdue = (today - deadline).days
            if days_overdue > RECTIFY_OVERDUE_DAYS:
                overdue.append({**row, "days_overdue": days_overdue})
        except ValueError:
            pass
    return overdue


def get_rectify_overview() -> dict[str, Any]:
    """隐患整改概览。"""
    rows = store.rows("hazard_rectify")
    drafted = sum(1 for r in rows if r.get("status") == "草稿")
    confirmed = sum(1 for r in rows if r.get("status") == "待确认")
    done = sum(1 for r in rows if r.get("status") == "已确认")
    overdue = check_rectify_overdue()
    return {
        "total": len(rows),
        "drafted": drafted,
        "in_progress": confirmed,
        "completed": done,
        "overdue": len(overdue),
    }


# ===========================================================================
# Dashboard / cross-module summary
# ===========================================================================

def cross_module_dashboard() -> dict[str, Any]:
    """跨模块综合看板。"""
    gas_alerts = check_gas_thresholds()
    expiring_licenses = check_license_expiry()
    overdue_rectify = check_rectify_overdue()
    closure_status = check_closure_prerequisites()

    return {
        "gas_alerts": len(gas_alerts),
        "gas_alert_details": [
            {"id": a["id"], "location": a.get("监测位置"), "level": a["alert_level"],
             "gas": a.get("gas_value"), "co": a.get("co_value")}
            for a in gas_alerts
        ],
        "expiring_licenses": len(expiring_licenses),
        "expiring_license_details": [
            {"id": l["id"], "type": l.get("证照类型"), "days_left": l.get("days_left")}
            for l in expiring_licenses
        ],
        "overdue_rectifications": len(overdue_rectify),
        "overdue_details": [
            {"id": r["id"], "desc": r.get("隐患描述"), "days_overdue": r.get("days_overdue")}
            for r in overdue_rectify
        ],
        "closure_ready": closure_status["can_close"],
        "closure_blockers": closure_status["blockers"],
    }


# ===========================================================================
# Persona / role access control
# ===========================================================================

PERSONA_MODULES = {
    "安监员": [
        "mine_register", "gas_monitor", "inspect_plan", "inspect_log",
        "hazard_rectify", "rectify_verify", "training_safe", "env_impact",
    ],
    "矿长": [
        "license_mgr", "emergency_plan", "drill_record", "foreman_shift",
        "accident_log", "supply_chain",
    ],
    "技术专家组": [
        "shaft_plan", "ventilation", "equip_inspect", "closure_audit",
    ],
}

PERSONA_DESC = {
    "安监员": "负责矿山登记、瓦斯监测、巡检计划与记录、隐患排查整改、安全培训和环境影响评估",
    "矿长": "负责证照管理、应急预案、演练记录、班前会管理、事故上报和物资供应审批",
    "技术专家组": "负责井巷设计审核、通风系统核定、设备检测和闭坑审查",
}


def persona_modules(persona: str) -> list[str]:
    """获取指定岗位可访问的模块列表。"""
    return PERSONA_MODULES.get(persona, [])


def check_persona_access(persona: str, module: str) -> bool:
    """检查指定岗位是否有准入规则访问某模块。"""
    return module in PERSONA_MODULES.get(persona, [])