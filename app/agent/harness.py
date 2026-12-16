"""Per-turn budgets, typed planning hints and evidence checks. No commit authority."""

import asyncio
import re
import time
import httpx
from pydantic import BaseModel, Field
from typing import Literal

Tool = Literal[
    "get_order", "check_stock", "search_policy", "get_progress", "prepare_request"
]


class Plan(BaseModel):
    goal: Literal[
        "查询订单", "查询进度", "政策咨询", "退货", "换货", "人工工单", "澄清"
    ]
    steps: list[Tool] = Field(min_length=1, max_length=5)


class StopTurn(Exception):
    pass


class Run:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.start = clock()
        self.calls = self.models = self.retries = 0
        self.notes = []
        self.decisions = []
        self.plan = None
        self.initial = None
        self.tokens = {"input_tokens": 0, "output_tokens": 0}
        self.stopped = None
        self.repairs = 0
        self.writes = set()

    def note(self, text):
        if text not in self.notes and len(self.notes) < 12:
            self.notes.append(text)

    def stop(self, why):
        self.stopped = why
        self.note(why)

    def reserve(self, model=False):
        if self.clock() - self.start >= 100:
            self.stop("本轮时间预算已用完")
        elif model and self.models >= 8:
            self.stop("决策模型调用已达上限")
        elif not model and self.calls >= 12:
            self.stop("工具调用已达上限")
        if self.stopped:
            return False
        if model:
            self.models += 1
        else:
            self.calls += 1
        return True

    async def propose(self, query, model, allowed):
        if not self.reserve(True):
            return
        try:
            schema = Plan.model_json_schema()
            schema["properties"]["steps"]["items"]["enum"] = sorted(allowed)
            async with httpx.AsyncClient(timeout=10, trust_env=False) as c:
                res = await c.post(
                    "http://127.0.0.1:11434/api/chat",
                    json={
                        "model": model,
                        "stream": False,
                        "think": False,
                        "format": schema,
                        "options": {
                            "num_ctx": 8192,
                            "temperature": 0,
                            "num_predict": 150,
                        },
                        "messages": [
                            {
                                "role": "system",
                                "content": "为售后任务给出目标和最少工具步骤。先get_order核实订单。只有询问已提交申请进度才用get_progress，退换期限或资格属于政策咨询，用search_policy，换码需check_stock。仅明确办理才用prepare_request拟定方案，咨询不能创建方案。只输出JSON。",
                            },
                            {"role": "user", "content": query[:900]},
                        ],
                    },
                )
                data = res.raise_for_status().json()
                self.tokens = {
                    "input_tokens": data.get("prompt_eval_count", 0),
                    "output_tokens": data.get("eval_count", 0),
                }
                plan = Plan.model_validate_json(data["message"]["content"])
                if not set(plan.steps) <= allowed:
                    raise ValueError("unavailable tool")
                self.plan = {
                    "goal": plan.goal,
                    "steps": list(dict.fromkeys(plan.steps)),
                }
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            self.note("规划不可用，按工具反馈继续决策")

    async def call(self, name, args, fn):
        write = name == "prepare_request"
        if write:
            key = (
                args.get("line_id"),
                args.get("kind"),
                args.get("size"),
                args.get("unused"),
            )
            if key in self.writes:
                self.note("已拦截相同草稿的重复请求")
                return {"ok": False, "code": "DUPLICATE_DRAFT"}
            self.writes.add(key)
        for attempt in range(2):
            if not self.reserve():
                raise StopTurn
            try:
                return await fn()
            except (TimeoutError, ConnectionError):
                if write or attempt or self.retries:
                    self.stop("草稿响应不确定，未重试" if write else "只读工具仍不可用")
                    raise StopTurn from None
                self.retries += 1
                self.note("只读工具超时或断开，重试一次")
                await asyncio.sleep(0.1)

    def summary(self):
        return dict(
            plan=self.plan,
            initial=self.initial,
            notes=self.notes,
            decisions=self.decisions,
            model_calls=self.models,
            mcp_calls=self.calls,
            repairs=self.repairs,
            retries=self.retries,
            stop=self.stopped,
            elapsed_ms=round((self.clock() - self.start) * 1000),
        )


class Intent:
    def __init__(self, msg, ref):
        self.msg = msg
        self.size = None
        sizes = set(
            re.findall(r"(?<![A-Za-z0-9])(\d{2})(?=\s*码|[。？！,.，\s]|$)", msg)
        )
        if len(sizes) == 1:
            self.size = int(next(iter(sizes)))
        self.exchange = "换" in msg and not re.search("不换|不用换|别换", msg)
        self.fallback = bool(
            re.search(r"(没货|缺货|无货|售罄|没有|没库存|无库存).{0,8}退", msg)
        )
        self.readonly = bool(
            re.search(
                r"不要|取消|别办|不办|不退|不换|只查|仅查|先查|查询|进度|多久|几天|期限|规则|政策|条件|可以吗|能否|是否|怎么|如何|能退吗|能换吗|[?？]|吗",
                msg,
            )
        )
        self.kinds = set()
        if self.readonly:
            return
        if (
            ref.get("resume")
            or ref.get("returning")
            or re.search(
                "退货|退掉|想退|要退|帮我退|只退|申请退|退了|退这|退那|退一下", msg
            )
        ):
            self.kinds.add("return")
        if self.exchange:
            self.kinds.add("exchange")
        if self.fallback:
            self.kinds.add("return")
        if re.search("转人工|建.{0,3}工单|开.{0,3}工单|人工工单", msg):
            self.kinds.add("ticket")

    def allowed(self, number):
        if not number:
            return {"list_orders", "find_product"}
        names = {"get_order", "search_policy"}
        if self.kinds:
            names.add("prepare_request")
        if self.exchange or re.search("库存|有货|尺码", self.msg):
            names.add("check_stock")
        if re.search(
            "进度|记录|状态|到哪|到账|提交过|申请过|处理到|查.*工单", self.msg
        ):
            names.add("get_progress")
        return names

    def reconcile(self, run):
        """The proposal can choose an order, never cancel required evidence."""
        if not run.plan:
            return
        run.initial = run.plan
        goal = run.plan["goal"]
        steps = list(run.plan["steps"])
        if "get_order" in steps:
            steps.remove("get_order")
        steps.insert(0, "get_order")

        def require(tool):
            if tool not in steps:
                steps.append(tool)

        if re.search("进度|工单状态|退款到哪", self.msg):
            goal = "查询进度"
            require("get_progress")
        elif re.search("期限|几天|多久|政策|最晚|截止", self.msg) and re.search(
            "退|换", self.msg
        ):
            goal = "政策咨询"
            require("search_policy")
        elif "ticket" in self.kinds:
            goal = "人工工单"
        elif "exchange" in self.kinds:
            goal = "换货"
        elif "return" in self.kinds:
            goal = "退货"
        elif goal in ("换货", "退货", "人工工单"):
            goal = "查询订单"
        if self.size and (self.exchange or "库存" in self.msg):
            require("check_stock")
        if "prepare_request" in steps:
            steps.remove("prepare_request")
            steps.append("prepare_request")
        run.plan = dict(goal=goal, steps=steps)
        if run.plan != run.initial:
            run.note("已按顾客要求校正计划目标或核验步骤")

    def stock(self, trace):
        for a in reversed(trace):
            if ("stock" in a or a.get("name") == "check_stock") and a["args"].get(
                "size"
            ) == self.size:
                n = a.get("stock")
                return (
                    n
                    if a.get("code", "OK") == "OK" and type(n) is int and n >= 0
                    else None
                )
        return None

    def guard(self, kw, trace):
        kind = kw.get("kind")
        if kind not in self.kinds:
            return "本轮未授权这种方案，请仅回答或澄清"
        if kind == "exchange" or (kind == "return" and self.exchange):
            if not self.size:
                return "请顾客明确唯一目标尺码"
            if kind == "exchange" and kw.get("size") != self.size:
                return "方案尺码与用户要求不一致"
            stock = self.stock(trace)
            if stock is None:
                return f"{self.size} 码库存未知"
            if kind == "return" and (not self.fallback or stock != 0):
                return "缺货转退货条件未满足"
            if kind == "exchange" and stock == 0:
                return "目标尺码缺货，请按顾客意愿调整方案"
        return None

    def missing(self, trace, ref):
        if any(a["code"] not in ("OK", "OUT_OF_STOCK") for a in trace):
            return None
        done = {a["name"] for a in trace}
        if "get_order" not in done:
            return "未核对订单。"
        if re.search("进度|工单状态|退款到哪", self.msg) and "get_progress" not in done:
            return "尚无申请记录证据（get_progress）。"
        if (
            re.search("期限|几天|多久|政策|最晚|截止", self.msg)
            and re.search("退|换", self.msg)
            and "search_policy" not in done
        ):
            return "还没有适用政策的证据。"
        if (
            (self.exchange or "库存" in self.msg)
            and self.size
            and self.stock(trace) is None
        ):
            return f"尚未查证目标库存（{self.size} 码）。"
        if self.kinds and ref.get("unused") is True and "prepare_request" not in done:
            if self.exchange and not self.size:
                return None
            if self.exchange and self.stock(trace) == 0:
                return "库存为零，顾客的条件请求尚未解决。" if self.fallback else None
            return "用户已明确申请并说明未使用，尚无方案，尚未满足请求。"
        return None
