"""回合循环（计划 Task 10，spec §5.4.4）：一次唤醒 = 一个有硬截止的多轮工具对话。

四个「不写就会出事」的点：

1. **整回合硬截止 25/60 秒**：`asyncio.wait_for` 取消后 `run_turn` 的局部变量全丢，
   所以 `rendered` 必须由外层先算好传入、`state` 必须是外层建的可变容器——否则超时
   回合写不进日志（`agent_turn.context_digest` 是 NOT NULL）。
2. **工具调用放到线程里**：`ToolRegistry.invoke` 是同步的（SQLite、numpy、15 秒的
   westock 子进程），在事件循环里同步调用时 `wait_for` 无法抢占，硬截止形同虚设。
3. **每次 chat 都在 `finally` 里记账**：被取消的在途调用中转站可能已经计费。
4. **沉默回合不跑 grounding**：`body` 为空，`extract` 会抛 `TypeError`，而心跳沉默是
   最常见的回合。
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Literal

from agent.context import Rendered, render_event, render_heartbeat
from agent.decision import EMIT_DECISION_TOOL, TurnDecision, parse_decision
from llm.budget import CHARS_TO_TOKENS
from llm.grounding import GroundedText, enforce

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    #只在类型检查时导入：`agent/push.py`运行期会反向依赖本模块，
    #顶层导入会成环。注解本身由 `from __future__ import annotations`延迟求值。
    from agent.push import AgentPusher

MAX_TOOL_CALLS_PER_ROUND = 6
#: `max_tokens` 的**兜底值**。真实来源是 `config/llm.yaml::llm.max_tokens`
#: （`tools` / `plain`），由 `_max_out()` 解析。
#:
#: **2026-11-20 的审计发现这两个配置键曾是死配置**：三个 `llm.chat()` 调用点
#: 全部显式传值（这里是 2000 和 1000，`chat/session.py` 也是 2000），而
#: `LlmClient.default_max_tokens()` 只在 `max_tokens` 为假时才生效——
#: 于是改 YAML 里的 `max_tokens` **完全没有效果**。遇到"空正文 /
#: `finish_reason=length` / JSON 截断"时，第一反应就是去调那个值，
#: 改了却不生效，最费时间。
MAX_TOKENS = 2000
REWRITE_MAX_TOKENS = 1000


def _max_out(deps, *, tools: bool = True) -> int:
    """本次请求实际要发的 `max_tokens`：**配置优先**，缺省回退模块常量。

    预算的 `est_out` 也用同一个函数取，否则"扣多少"和"发多少"会脱钩。
    """
    llm_cfg = getattr(getattr(deps, "cfg", None), "llm", None)
    mt = getattr(llm_cfg, "max_tokens", None)
    val = getattr(mt, "tools" if tools else "plain", None)
    try:
        if val and not isinstance(val, bool):      # `int(True)` 会变成 1
            got = int(val)
            # **必须校验正数**：`tools: -5` 会直接发出非法 `max_tokens`，
            # `tools: yes` 会被 `int(True)` 变成 1（每次空正文 → 一直重试）。
            # `_limit()` 那边有同类校验，这里以前漏了（第七轮评审 L7）。
            # 只接受**整数**：`2.9` 会被 `int()` 截成 2，
            # 那是个没人会想要的 max_tokens（每次只够发 2 个 token）。
            if got > 0 and float(val) == got:
                return got
    except (TypeError, ValueError):
        pass
    return MAX_TOKENS if tools else REWRITE_MAX_TOKENS


@dataclass
class Trigger:
    """一次唤醒。`group`/`events`/`channel` 必须有默认值：六种 wake_kind 里只有
    `event` 一定有组，其余四种没有事件，没默认值就要各写一套占位实参。"""

    wake_kind: Literal["event", "heartbeat", "alarm", "auction", "open", "close"]
    group: Any | None = None
    events: list = field(default_factory=list)
    channel: Literal["A", "B"] | None = None
    market: str | None = None
    rounds_budget: int = 6
    deadline_s: float = 60
    alarm_id: int | None = None
    # **闹钟的上下文**（`agent/main.py` 的 `_trigger` 一直往实例上挂，但渲染器没读过）。
    # 不声明成正式字段，模型就永远拿不到"要回访哪只票、为什么回访"——
    # 不同闹钟会渲染出完全相同的请求。
    target: str | None = None
    note: str = ""


@dataclass
class TurnResult:
    decision: TurnDecision
    rounds: int = 0
    tool_calls: list[dict] = field(default_factory=list)
    rendered: Rendered | None = None
    usage: Any | None = None
    latency_ms: int = 0
    fallback: int = 0
    why: str | None = None
    push_seq: str | None = None
    level: str | None = None
    grounded: GroundedText | None = None


@dataclass
class Deps:
    conn: Any
    cfg: Any
    clock: Any
    llm: Any
    budget: Any
    tools: Any
    render: Callable[[Trigger], Rendered]
    pusher: AgentPusher | None = None
    westock: Any = None


def render_trigger(trigger: Trigger, conn, clock, cfg) -> Rendered:
    """默认的分派渲染器：事件回合走 `render_event`，其余走 `render_heartbeat`。

    `window_start` 取「当日 09:25」与「上一条 `agent_turn.ts`」中较晚者——比它更早的
    事件在上一次回合里已经看过了。
    """
    if trigger.wake_kind == "event" and trigger.group is not None:
        return render_event(trigger.group, conn, clock, cfg)
    now = clock.now()
    start = now.replace(hour=9, minute=25, second=0, microsecond=0)
    row = conn.execute("SELECT max(ts) FROM agent_turn").fetchone()
    if row and row[0]:
        from datetime import datetime

        try:
            last = datetime.fromisoformat(row[0])
        except (TypeError, ValueError):
            last = None
        if last is not None and last > start:
            start = last
    return render_heartbeat(start, conn, clock, cfg)


def _messages(trigger: Trigger, rendered: Rendered) -> list[dict]:
    from llm.prompts import SYSTEM_PROMPT

    what = f"唤醒类型：{trigger.wake_kind}"
    if trigger.wake_kind == "event":
        what += f"（{len(trigger.events or [])} 条事件，通道 {trigger.channel}）"
    # **闹钟的标的与备注必须进请求**：它们是这次唤醒的唯一理由，
    # 只挂在 Trigger 上等于没说——模型会按普通心跳处理，不知道要回访谁。
    if trigger.wake_kind == "alarm":
        if trigger.target:
            what += f"\n回访标的：{trigger.target}"
        if trigger.note:
            what += f"\n回访原因：{trigger.note}"
        if trigger.alarm_id is not None:
            what += f"\n闹钟记录：#{trigger.alarm_id}"
    return [{"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": rendered.text + "\n\n" + what}]


def make_rewriter(deps: Deps, state: dict) -> Callable[[str, list], Awaitable[str]]:
    """grounding 的「回灌重写」：把标错的句子改写一遍。

    **重写单独记在 `state["rewrites"]`，不占 `state["rounds"]`**：
    F-34 的「一轮收场」量的是「模型是否一次看完就下结论」，重写只是把数字改对，
    算进轮数会把合格回合误判成多轮（2 轮）。用量照样记账、预算照样查。
    """
    async def rewrite(text: str, bad: list) -> str:
        lines = []
        for m in bad:
            where = f"{m.claim.tool}.{m.claim.path or m.claim.expr}"
            if getattr(m, "reason", "") == "absence_contradicted":
                # 「无数据」声明不是数字差（v0.2.262）：claim.value 是占位的 0.0，
                # 回灌模型会把 0.0 当成它自己说的数。
                lines.append(f"- {where} 被说成没有数据，实际返回 {m.actual}")
            else:
                lines.append(f"- {m.claim.value}（{where}） 实际 {m.actual}")
        wrong = "\n".join(lines)
        msgs = [{"role": "system", "content": "只输出改写后的正文，不要解释。"},
                {"role": "user", "content": f"{text}\n\n以下内容与工具返回不一致：\n{wrong}\n"
                                            "请改正这些内容后只输出正文。"}]
        # 重写也是一次真实调用：额度不够就不发（否则「预算已耗尽仍能靠重写超支」）
        rewrite_out = _max_out(deps, tools=False)
        if not deps.budget.allow(est_in=_est_in(msgs), est_out=rewrite_out):
            return text
        try:
            result = await deps.llm.chat(msgs, max_tokens=rewrite_out, timeout_s=10,
                                         deduct=_deduct(deps, state), est_in=_est_in(msgs),
                                         on_attempt=_make_auditor(deps, state))
        except (asyncio.CancelledError, GeneratorExit):
            raise                                  # 额度已扣不退，无需再记账
        except Exception:                           # noqa: BLE001 —— 重写失败就保留原文
            return text
        _bump_rounds(state)
        return (result.content or "").strip() or text

    return rewrite


def _bump_rounds(state: dict) -> None:
    """重写单独计数（不占 `rounds`）。"""
    state["rewrites"] = int(state.get("rewrites") or 0) + 1


#: 预算耗尽的统一措辞。`agent/main.py` 用它判断"今天不可能再跑了"，
#: 从而跳过闹钟——避免"每 2 秒重跑一次必败回合"的死循环（生产实测一天 17885 行）。
BUDGET_EXHAUSTED_WHY = "agent 日预算已用完"
#: 单次请求比剩余额度还大时用的 why。
#:
#: **绝不能和 `BUDGET_EXHAUSTED_WHY` 混用**（v0.2.96 修的，Codex 实测）：
#: 那条的语义是"今天没额度了，任何请求都别发"，`agent/main.py` 会把它 latch 成
#: `_quota_exhausted` 并**跳过当天所有闹钟**。
#:
#: 而"这次请求太大"只说明**这一个回合**做不了。实测：合并事件组请求需要
#: 41367 输入 token，而剩余 41366 —— 差 1 个 token，就把整天的回访全锁死了；
#: 可实际上紧接着只需 8913 的心跳、单票回访完全跑得动。
#: Codex 用同进程新建 `AgentMain` 实例验证过：latch 一清，那条闹钟立刻完成。
BUDGET_TOO_LARGE_WHY = "本次请求超出剩余额度"
#: 判定"额度真的没了"时用的最小请求输入估算。
#:
#: **实测值，不是拍脑袋**（第五轮评审指出原来的 2000 与真实差 4.5 倍）：
#: 用真实 `ToolRegistry` 构造最小的心跳回合，`tools` 字符串 6793 字符、
#: `SYSTEM_PROMPT` 603 字符，`_est_in(msgs, tools)` = **5189**（系数 0.7）。
#: 取 7000 = 5189 再留 ~35% 余量（重试事件会带更长的历史）。
#:
#: 这个值同时是**自洽性保证**：只要剩余额度 >= 7000，最小回合（5189）就一定能跑，
#: 于是不会出现"门控说还能跑、实际每个回合都失败写空转"的尾巴。
#:
#: **它跟着 `CHARS_TO_TOKENS` 缩放**：字符估算从 1.2 改成 0.7 后，同一个最小回合
#: 从 8911 变成 5189（8911 × 0.7/1.2），所以这里从 12000 变成 7000。
#: 两者必须同时改，否则"最小回合放得下"的判据就和实际估算口径脱钩。
MIN_TURN_EST_IN = 7000
#: "轮数用尽"的 why 文案。**必须与 `agent/main.py` 的判定同源**：
#: 它是"模型自己在 N 轮内没有收敛"，重试必然再次用尽，不该退回闹钟重跑。
ROUNDS_EXHAUSTED_WHY = "轮数用尽"
#: "上游日额度用尽"的 why 文案（v0.2.259）。
#:
#: 上游中转站的免费额度是「每天（北京时区）最多 N 积分」，用尽后返回 429 并写明
#: 重置时刻——**重试到天荒地老也等不到恢复**。生产实测 2026-12-17 / 12-18 上午
#: 09:20-09:47：连续 23 个回合死在同一个 429 上（单次 24~285 秒），开盘段整个被
#: 卡住 27 分钟，7 条事件直到收盘都没处理。
#:
#: `agent/main.py` 按这个前缀判断"上游额度用尽"，暂停调模型一段时间，
#: 让事件保持 `new`（而不是被标成 escalated 后回收成 gave_up）。
QUOTA_EXHAUSTED_WHY = "LLM 日额度用尽"

#: 最后一轮注入的收场提醒（v0.2.247）。措辞要求点名 `emit_decision` 并禁止再提工具调用，
#: 否则模型会在最后一轮继续查数据，回合以 `timeout` 收场、事件被打成 `gave_up`。
LAST_ROUND_NOTE = ("轮数提醒：这是本回合的最后一轮（第 {n}/{n} 轮）。"
                   "现在必须调用 emit_decision 收场：有可核的新事实就 speak，"
                   "没有就 silent 并在 why_silent 里写清缺哪一项。本轮不要再提工具调用。")

#: 兜底硬上限（秒）。只在"上游彻底不回包"时才会撞上，不是正常的时长约束。
#: 取 10 分钟，**刻意小于 `api/watchdog.py` 的 `AGENT_TURN_STALE_S`（15 分钟）**：
#: 让回合自己收尾并记一行 `timeout`，比"被外部判定为卡死"留下更好的证据。
#: 正常回合几十秒到几分钟，撞不到这里。
SAFETY_DEADLINE_S = 600.0


def _call_timeout(cap: float, deadline_s: float | None, started: float) -> float | None:
    """本轮单次调用的超时。**返回 `None` 表示不设上限**。

    三层约束，取最小的那层：
      · `cap` —— 配置的单次调用上限（`<= 0` 表示不限，这是默认值）
      · `deadline_s` —— 回合的总时长上限（`<= 0` 表示不限，默认）
    都放开时返回 `None`，让 SDK 一直等到上游返回。

    **绝不能把 0 或负数传下去**：那会被 SDK 当成"立刻超时"，
    于是每个 attempt 都瞬间失败——正是这个坑导致过整个交易日报废。
    """
    cap = float(cap or 0)
    deadline_s = float(deadline_s or 0)
    limits: list[float] = []
    if cap > 0:
        limits.append(cap)
    if deadline_s > 0:
        # 不能是负数或 0：到点了但还没发出的调用至少要有 1 秒
        limits.append(max(deadline_s - (time.monotonic() - started), 1.0))
    if not limits:
        # **绝不返回 None**：`None` 会一路传到 SDK 变成"永远等"。
        # 上游不回包时那就是永久卡死。兜底给一个足够大的值。
        return SAFETY_DEADLINE_S
    return min(limits)


def budget_shortfall(deps, est_in: int, est_out: int = MAX_TOKENS) -> str | None:
    """额度不够时返回**该用哪条 why**：`None` 表示够。

    **"今天没了"和"这次太大"必须分开**（v0.2.96）。合在一起时，
    一个仅超出 1 个 token 的合并事件组会把 `agent/main.py` 的
    `_quota_exhausted` latch 置上，于是当天剩余时间所有回访都被跳过。
    """
    if deps.budget.allow(est_in=est_in, est_out=est_out):
        return None
    if deps.budget.allow(est_in=MIN_TURN_EST_IN, est_out=est_out):
        return BUDGET_TOO_LARGE_WHY
    return BUDGET_EXHAUSTED_WHY


def _est_in(msgs: list[dict], tools: list[dict] | None = None) -> int:
    """输入 token 估算：**消息正文 + 工具 schema + 历史 tool_calls 参数**。

    只算 `content` 会低估一大截：工具 schema 有一两千 token，历史工具调用的
    `arguments` 也是正文级别的量，漏掉它们会让临近日预算的请求被放行。

    换算系数见 `CHARS_TO_TOKENS`（实测校准：中位 0.383 token/字符，
    取 0.7 对实测最大值仍留 32% 余量）。
    """
    chars = 0
    for m in msgs:
        chars += len(str(m.get("content") or ""))
        for c in m.get("tool_calls") or []:
            chars += len(str(c))
    if tools is not None:
        chars += len(str(tools))
    return int(chars * CHARS_TO_TOKENS)


def _now_iso(deps: Deps) -> str:
    try:
        return deps.clock.now().isoformat()
    except Exception:                                      # noqa: BLE001
        from datetime import datetime, timezone, timedelta

        return datetime.now(timezone(timedelta(hours=8))).isoformat()


def _deduct(deps, state=None):
    """给 `LlmClient` 的**非退款扣减**回调：每次网络请求发出前原子扣掉保守额度。

    `state` 用来打「请求真的开始发了」的标记：扣减通过 = `LlmClient` 紧接着就会发。
    轮数统计需要它——一个请求已发出但随后被 `BudgetExceeded` 拒绝（翻倍重试）
    或被硬截止取消的回合，**应该算一轮**，而不是 0 轮。

    **兼容只判老接口，不吞异常**：`hasattr` 在调用**前**探测，`deduct` 内部抛的
    `AttributeError` 是真实编程错误，必须上抛——旧写法 `except AttributeError`
    包住整个调用，会让实现里的 bug 变成「放行」，硬上限直接失效。
    """
    budget = deps.budget
    has_deduct = hasattr(budget, "deduct")

    def deduct(est_in, est_out):
        if has_deduct:
            ok = bool(budget.deduct(est_in, est_out))
        else:
            ok = bool(budget.allow(est_in, est_out))
        if ok and state is not None:
            state["sent"] = True
        return ok
    return deduct


def _make_auditor(deps, state):
    """给 `LlmClient` 的审计回调：每次 attempt 结束后写 token_audit 并累计到 state。"""
    def on_attempt(seq, usage, unknown, est_in, est_out):
        try:
            deps.budget.audit(usage, unknown=unknown, est_in=est_in, est_out=est_out,
                              attempt_seq=seq)
        except Exception:                                  # noqa: BLE001
            pass
        if usage is not None:
            _accumulate(state, usage)
    return on_attempt


def _accumulate(state: dict, usage) -> None:
    """把一次 attempt 的真实用量累加进 `state["usage"]`（日志/展示用，不参与预算）。"""
    prev = state.get("usage")
    if prev is None:
        state["usage"] = usage
        return
    try:
        prev.prompt_tokens = int(getattr(prev, "prompt_tokens", 0)) + int(
            getattr(usage, "prompt_tokens", 0))
        prev.completion_tokens = int(getattr(prev, "completion_tokens", 0)) + int(
            getattr(usage, "completion_tokens", 0))
        prev.total_tokens = prev.prompt_tokens + prev.completion_tokens
    except Exception:                                      # noqa: BLE001
        state["usage"] = usage


def _budget_write_failed(conn) -> bool:
    """本进程的 agent 池记账故障标志（按池隔离，跨进程可见）。"""
    try:
        row = conn.execute(
            "SELECT value FROM job_state WHERE name = 'budget.write_failed:agent'").fetchone()
    except Exception:                                      # noqa: BLE001
        return True                                        # 读不到就 fail-closed
    return bool(row and row[0])


async def run_turn(trigger: Trigger, deps: Deps, rendered: Rendered,
                   state: dict | None = None) -> TurnResult:
    state = state if state is not None else {"rounds": 0, "usage": None}
    started = time.monotonic()
    msgs = _messages(trigger, rendered)
    tools = list(deps.tools.schema(trigger.wake_kind)) + [EMIT_DECISION_TOOL]
    tool_calls: list[dict] = []
    # **回合级**工具返回：`ToolRegistry._returns` 是跨回合累计的，上一回合查过报价、
    # 本回合没查却引用同一个旧数字时，用累计值校验会「恰好通过」——出处校验要防的
    # 正是这件事。
    tool_returns: dict[str, list[dict]] = {}
    rounds = 0
    usage = None
    nudged = False

    while rounds < trigger.rounds_budget:
        # **最后一轮点名要求收场**（v0.2.247）。实测 2026-12-17：事件回合 117 个里
        # 43 个 `timeout`，其中 78 个跑到 `rounds=3`——模型把预算全花在查数据上，
        # 一轮不留给 `emit_decision`，于是白烧三次调用、事件最终 `gave_up`
        # （当天 38 条自选股事件从未送达）。提醒放在预算检查之前，估算才含它。
        if not nudged and rounds == trigger.rounds_budget - 1:
            nudged = True
            msgs = msgs + [{"role": "user",
                            "content": LAST_ROUND_NOTE.format(n=trigger.rounds_budget)}]
        timeout_s = _call_timeout(deps.cfg.llm.timeouts.agent_call_s,
                                  trigger.deadline_s, started)
        # **每一轮都查**：只在回合开头查的话，首轮把额度用光后，后续工具轮与
        # grounding 重写仍然继续调用中转站——日预算是硬上限，不是软提示
        short = budget_shortfall(deps, _est_in(msgs, tools), _max_out(deps))
        if short is not None:
            # **这里不加轮数**：一次 LLM 都没发出去，记成 1 轮会把 F-34 的
            # 「一轮收场」占比虚高到 1.0。
            # **必须记 `error` 而不是 `timeout`**：预算耗尽不是"慢"，
            # 它是配置/额度问题。记成 timeout 会让「回合超时率」这个告警口径
            # 失真——实测某天上午 11 条 timeout 里有 10 条其实是预算耗尽
            # （耗时 0–5 秒，根本没等），真实超时率被虚报成 51%（实际约 5%）。
            # 入口层（`run_with_deadline` 前面的预检）一直记的是 `error`，
            # 这里跟它统一。
            return _result(TurnDecision.error(short), rounds, tool_calls,
                           rendered, state, started, deps)
        # **`rounds` 在 `chat` 真正发出后才加**（见下）：`deduct` 扣不动时
        # `LlmClient` 会在发请求前抛 `BudgetExceeded`，那次不算一轮。
        # **三个出口各记一次账，且都记在构造结果之前**。
        # 为什么不用 `finally`：except 分支里先 `_result(...)` 再靠 finally 补记，
        # 构造结果时 `state["usage"]` 还是旧值 → `agent_turn.tokens_*` 恒为 NULL，
        # 预算有数、日志空白（第五轮实测）。
        # 为什么取消要单独接：`CancelledError` 是 BaseException，`except Exception`
        # 接不住；而被 `wait_for` 取消时之前几次尝试已经计费，`LlmClient` 会把累计
        # usage 挂在异常上带出来。
        result = None
        try:
            result = await deps.llm.chat(msgs, tools, max_tokens=_max_out(deps),
                                         timeout_s=timeout_s, deduct=_deduct(deps, state),
                                         est_in=_est_in(msgs, tools),
                                         on_attempt=_make_auditor(deps, state))
        except (asyncio.CancelledError, GeneratorExit):
            # 有请求在途时被硬截止取消：那一轮**已经开始**，`run_with_deadline`
            # 的超时分支要读到它（否则 rounds=0，F-34 漏样本）
            if state.get("sent") and not state.get("rounds"):
                state["rounds"] = max(int(state.get("rounds") or 0), 1)
            raise                                       # 额度已扣不退，无需再记账
        except Exception as exc:                        # noqa: BLE001 —— 分类见下
            # 延迟导入：`llm.client` 会拉起 openai 栈，而 `agent.main` 的模块级
            # import 不该付这个代价（`test_agent_main_does_not_pull_openai`）。
            from llm.client import BudgetExceeded as _BudgetExceeded

            if not isinstance(exc, _BudgetExceeded):
                # 请求真的发出去了（且额度已扣），这才算一轮
                rounds += 1
                state["rounds"] = rounds
            elif state.get("sent") and rounds == 0:
                # 前一个请求已经发出、被翻倍重试的扣减拒绝：这是一个**开始过的
                # 逻辑轮**，不能记 0（F-34 的「一轮收场」占比会因此漏样本）
                rounds = 1
                state["rounds"] = rounds
            decision = _map_llm_error(exc)
            return _result(decision, rounds, tool_calls, rendered, state, started, deps)
        rounds += 1
        state["rounds"] = rounds
        usage = state.get("usage") or usage

        calls = list(getattr(result, "tool_calls", None) or [])
        if not calls:
            return _result(TurnDecision.invalid("本轮没有调用任何工具（应收场于 emit_decision）"),
                           rounds, tool_calls, rendered, state, started, deps)

        emit = next((c for c in calls if _name(c) == "emit_decision"), None)
        if emit is not None:
            raw_args = _args(call=emit)
            decision = parse_decision(raw_args, channel=trigger.channel or "B",
                                      event_kind=_event_kind(trigger))
            if decision.kind == "invalid":
                # 留诊断样本：`why` 里有 JSON 报错位置，补上参数**长度**才能区分
                # 「截断」和「乱码」。**不记原文**——emit 的参数里是模型正文，
                # 可能间接带着用户内容（与 grounding v0.2.227 同口径）。
                log.warning("emit_decision invalid：%s 参数长度=%d",
                            decision.why, len(raw_args or ""))
            return await _finalize(decision, rounds, tool_calls, rendered, state, started, deps,
                                   trigger, tool_returns)

        # 一轮里最多执行 6 个：超出**不执行**，只记 "capped"（防模型一轮发起 20 个打满预算）
        for c in calls[:MAX_TOOL_CALLS_PER_ROUND]:
            name = _name(c)
            args = _json_args(c)
            try:
                env = await asyncio.to_thread(deps.tools.invoke, name, args, trigger.wake_kind)
            except Exception as exc:                        # noqa: BLE001
                env = {"ok": False, "reason": f"tool_error:{type(exc).__name__}"}
            tool_calls.append({"name": name, "args": args})
            call_id = _call_id(c) or name
            msgs.append({"role": "assistant", "content": "",
                         "tool_calls": [{"id": call_id, "type": "function",
                                         "function": {"name": name,
                                                      "arguments": _raw_args(c)}}]})
            tool_returns.setdefault(name, []).append(env)
            msgs.append({"role": "tool", "tool_call_id": call_id, "content": _dump(env)})
        for _ in calls[MAX_TOOL_CALLS_PER_ROUND:]:
            tool_calls.append({"name": _name(_), "args": _json_args(_), "capped": True})

    return _result(TurnDecision.timeout(ROUNDS_EXHAUSTED_WHY), rounds, tool_calls, rendered, state,
                   started, deps)


async def run_with_deadline(trigger: Trigger, deps: Deps) -> TurnResult:
    """整回合硬截止。`rendered` 与 `state` 必须在这里建并传进去（见模块文档）。"""
    rendered = deps.render(trigger)
    # **这里刻意不做预算预检**（v0.2.100，第五轮评审 M1）。
    #
    # 原来这里用 `ceil(rendered.chars / 2) + 800` 估一次。评审实测同一最小心跳：
    # 预检算出 **807**，而 `run_turn()` 轮内用的是 `_est_in(msgs, tools)` = **8911**
    # —— 差 **11 倍**。预检几乎永远放行，真正的门一直是轮内那个。
    # 两个口径同时存在时，"到底是'今天没了'还是'这次太大'"实际上由两个不同的
    # 分母分别决定，边界行为不可预测。
    #
    # `run_turn()` 的第一轮循环开头就在这里往下几行做同一个判断（用的是正确口径），
    # 所以预检不但口径错，还是**冗余**的。删掉它，让预算判定只有一个落点。
    state: dict = {"rounds": 0, "usage": None}
    started = time.monotonic()
    # **`deadline_s <= 0` 表示不设"正常"时长上限**，但仍然套一层**兜底硬上限**
    # `SAFETY_DEADLINE_S`。
    #
    # 为什么兜底不能去掉：轮数上限只保证"跑够轮数就退出"，管不到**卡在某一次
    # 调用里**——上游如果不回包（不是慢，是真挂），`await` 永不返回，回合永远
    # 结束不了，心跳也跟着停摆。`api/watchdog.py` 的 `agent_stalled` 会告警，
    # 但它只报警、不杀回合。所以这里留一个"只有真挂了才会撞上"的值：
    # 正常回合最多几十秒到几分钟，30 分钟是个纯安全网，不会误杀正常回合。
    limit = float(trigger.deadline_s or 0)
    if limit <= 0:
        limit = SAFETY_DEADLINE_S
    try:
        return await asyncio.wait_for(run_turn(trigger, deps, rendered, state), limit)
    except asyncio.TimeoutError:
        return TurnResult(decision=TurnDecision.timeout(), rounds=int(state.get("rounds") or 0),
                          rendered=rendered, usage=state.get("usage"),
                          latency_ms=int((time.monotonic() - started) * 1000),
                          why="回合超时",
                          grounded=GroundedText(text="", ungrounded=False, failed=False))


# ---------------------------------------------------------------- 内部


def _grounding_miss_recorder(deps):
    """把「哪类引用对不上」计数进 `job_state`，一天一行 JSON。

    为什么是回调而不是直接打日志：`grounding` 不知道库，而进程日志随部署清空
    （2026-12-15 当天 15 条便签 8 条带占位句，第二天已无从追查）。桶键只放
    「原因 + 工具 + 路径首段」，不带原句，也不带用户内容。

    写库失败要吞掉：诊断坏了不能反过来把回合搞挂。
    """
    key = f"grounding.miss.{deps.clock.today()}"

    def record(reason: str, tool: str, head: str) -> None:
        import json as _json

        bucket = f"{reason}|{tool}|{head}"
        try:
            row = deps.conn.execute(
                "SELECT value FROM job_state WHERE name = ?", (key,)).fetchone()
            data = _json.loads(row[0]) if row and row[0] else {}
            if not isinstance(data, dict):
                data = {}
            data[bucket] = int(data.get(bucket, 0)) + 1
            with deps.conn:
                deps.conn.execute(
                    "INSERT OR REPLACE INTO job_state(name, value) VALUES (?,?)",
                    (key, _json.dumps(data, ensure_ascii=False)))
        except Exception:                          # noqa: BLE001 —— 诊断不能影响回合
            pass

    return record



def _map_llm_error(exc: Exception) -> TurnDecision:
    """`RetriesExhausted` → timeout（502 是外部故障，不是程序错误）；`NonRetryable` → error。

    `QuotaExhausted` 是 `RetriesExhausted` 的子类，**必须先判它**：上游日额度用尽
    不是"这次请求太大"，而是"这个端点现在根本发不出请求"——`agent/main.py` 靠这个
    文案前缀暂停调模型，让事件保持 `new` 而不是被回收成 `gave_up`（v0.2.259）。
    """
    name = type(exc).__name__
    if name == "QuotaExhausted":
        return TurnDecision.timeout(f"{QUOTA_EXHAUSTED_WHY}（不重试，等额度恢复）：{exc}")
    if name == "RetriesExhausted":
        return TurnDecision.timeout(f"LLM 重试耗尽：{exc}")
    if name == "NonRetryable":
        return TurnDecision.error(f"LLM 状态码 {getattr(exc, 'status', '?')}")
    return TurnDecision.error(f"LLM 调用异常：{name}")


async def _finalize(decision: TurnDecision, rounds: int, tool_calls: list[dict],
                    rendered: Rendered, state: dict, started: float, deps: Deps,
                    trigger: Trigger, tool_returns: dict | None = None) -> TurnResult:
    base = _result(decision, rounds, tool_calls, rendered, state, started, deps)
    if deps.pusher is None:
        return base

    # grounding 只在真的说话时跑：沉默回合 body 为空，extract(None) 会抛 TypeError
    if decision.kind == "speak" and decision.body:
        returns = {**tool_returns, "ctx": [rendered.ctx]}
        base.grounded = await enforce(decision.body, returns, rewrite=make_rewriter(deps, state),
                                      on_miss=_grounding_miss_recorder(deps))
        # 重写可能带来**主调用没给的 usage**：结果里的 usage 以 state 为准，
        # 否则预算记了 500/20、`agent_turn.tokens_*` 还是 NULL
        base.usage = state.get("usage") or base.usage
        # **重写不计入 `rounds`**：F-34 的「一轮收场」量的是「模型是否一次看完就下结论」，
        # 重写只是把数字改对，算进去会把合格回合误判成多轮。重写次数单独记在
        # `state["rewrites"]`，需要时由日志读。
    else:
        base.grounded = GroundedText(text="", ungrounded=False, failed=False)

    # **预算写库失败就不推送**：额度已扣不可退，但推出去的数据可能漏了账。
    # 注意：保守扣减模型已经没有 fail-closed 标志了，这里按已有 job_state 检查。
    if _budget_write_failed(deps.conn):
        return base

    if decision.kind == "speak":
        # **按通道分流，不能只看 wake_kind**：通道 B 的事件（index_move / sector_move /
        # 半路提醒…）由 jobs 的模板通道负责第一段，agent 这边**没有第一段可追加**——
        # 一律走 second_segment 的话，B 事件的开口决定会被静默丢弃。
        ev = trigger.events[0] if trigger.events else None
        if ev is not None:
            code = ev.target if getattr(ev, "scope", None) == "stock" else None
            target = getattr(ev, "target", None)
        else:
            # **闹钟/心跳回合没有事件，但唤醒自带标的**（v0.2.186，审查发现）：
            # 这里原来只看 `trigger.events`，而闹钟回合的 `events` 恒为空，
            # 于是 `target`/`code` 永远是 None —— 所有"回访某只票"的便签都退化成
            # 无标的市场便签：标题里没有股票名、`_note_seq` 拼成
            # `note-market-cn_main-*`，**同票去重也完全失效**（不同票被当成同一条）。
            target = getattr(trigger, "target", None) or None
            code = target if _is_stock_target(target) else None
        push = deps.pusher
        if trigger.wake_kind == "event" and trigger.channel == "A":
            base.push_seq = await asyncio.to_thread(
                push.second_segment, trigger.group.events[0].id, decision, base.grounded)
        elif trigger.wake_kind == "event":
            base.push_seq = await asyncio.to_thread(
                push.agent_note, decision, base.grounded, code, target,
                critical=_is_critical(ev, deps.cfg))
        elif trigger.wake_kind == "open":
            base.push_seq = await asyncio.to_thread(
                push.open_second_segment, deps.clock.today(), decision, base.grounded)
        elif trigger.wake_kind in ("heartbeat", "alarm"):
            base.push_seq = await asyncio.to_thread(
                push.agent_note, decision, base.grounded, code, target,
                critical=_is_critical(ev, deps.cfg))
    base.level = decision.level
    return base


def _is_stock_target(target) -> bool:
    """这个标的是不是**个股**（而不是指数/板块）。

    `_note_seq` 对指数（`sh*`/`sz*` 但市场判为 INDEX）与板块（`pt*`）
    各有自己的分支，把它们当股票传会让 `push_log.code` 写进一个指数代码，
    下游按股票聚合的地方（复盘、个股页）就全乱了。
    """
    if not target:
        return False
    try:
        from core.market import INDEX, SECTOR, classify_market
        kind = classify_market(str(target))
    except Exception:                                  # noqa: BLE001 —— 判不了就当不是个股
        return False
    return kind is not None and kind not in (INDEX, SECTOR)


def _is_critical(ev, cfg) -> bool:
    """这条便签是不是**极端行情**（可突破通道 B 日上限）。

    判据只有显著度：`salience >= strategy.attention.salience_critical`。
    2026-11-27：指数事件实测显著度 1.12，而当天 15 条额度 13:22 就打满，
    13:43 的「涨停破 250」被静默丢弃——用户在最猛的行情里一条没收到。

    读不到配置时**返回 False**（保守）：宁可少放几条，也不能因为配置写错
    把日上限整个打开。
    """
    if ev is None:
        return False
    try:
        threshold = float(cfg.strategy.attention.salience_critical)
        salience = float(getattr(ev, "salience", 0) or 0)
    except (AttributeError, TypeError, ValueError):
        return False
    return salience >= threshold


def _result(decision: TurnDecision, rounds: int, tool_calls: list[dict], rendered: Rendered,
            state: dict, started: float, deps: Deps) -> TurnResult:
    return TurnResult(decision=decision, rounds=rounds, tool_calls=tool_calls, rendered=rendered,
                      usage=state.get("usage"),
                      latency_ms=int((time.monotonic() - started) * 1000),
                      why=decision.why, level=decision.level,
                      grounded=GroundedText(text="", ungrounded=False, failed=False))


def _call_id(call) -> str | None:
    """工具调用 id。**SDK 对象没有 `.get()`**：真实返回是 pydantic 模型，
    写 `c.get("id")` 会在生产路径直接 AttributeError（单测的假 dict 永远暴露不了）。"""
    if isinstance(call, dict):
        return call.get("id")
    return getattr(call, "id", None)


def _name(call) -> str:
    if isinstance(call, dict):
        return str(call.get("name") or (call.get("function") or {}).get("name") or "")
    return str(getattr(getattr(call, "function", None), "name", "") or "")


def _raw_args(call) -> str:
    if isinstance(call, dict):
        fn = call.get("function") or {}
        return str(fn.get("arguments") or call.get("arguments") or "")
    return str(getattr(getattr(call, "function", None), "arguments", "") or "")


def _json_args(call) -> dict:
    import json

    raw = _raw_args(call)
    try:
        value = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _args(call) -> str:
    return _raw_args(call)


def _dump(env: Any) -> str:
    import json

    try:
        return json.dumps(env, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return "{}"


def _event_kind(trigger: Trigger) -> str | None:
    if trigger.group is not None and trigger.group.events:
        return trigger.group.events[0].kind
    return trigger.events[0].kind if trigger.events else None
