"""出处校验（§7.5.2）：模型说的每个数字都必须能在本轮工具返回里按路径查到。

四条容易做错的：

1. **比较按「展示位数的四舍五入」，不是固定相对误差**：`32.9` 对 `32.90` 与 `32.94`
   都一致（`1.8` 对 `1.7987720417222` 也是正确四舍五入）；`32.99` 对 `33.00` 不一致。
   旧的 `1e-6` 相对容差把正确四舍五入判成错：2026-12-17 实测当天 150 次校验失败里
   绝大多数是这个形状，31 条推送里 9 条（29%）被换成「数据校验失败」占位句。
2. **路径从信封根算起**（含 `data.`）：`get_quote` 的信封是 `{"ok":…,"data":…}`，写
   `get_quote.price` 在根上找不到 `price`，会把所有正确引用判成错。
3. **表达式绝不用 `eval`**：模型输出是不受信输入，走 AST 白名单。
4. **「无出处数字」扫描要先剔除标记/代码/日期**：否则「9:35 的 600519 现价 32.90（…）」
   会报出三个假阳性。
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Literal

# 数字 + 出处标记。**必须支持负号与百分号**：模型会引用「-3.2%」。
_MARK = re.compile(r"(-?\d+(?:\.\d+)?)\s*%?\s*[（(]\s*(\w+)\.([\w.\[\]]+)\s*[）)]")
_CALC = re.compile(r"(-?\d+(?:\.\d+)?)\s*%?\s*[（(]\s*计算[:：]\s*([^）)]+)[）)]")

_SENT_SPLIT = re.compile(r"(?<=[。！？!?\n])")
# 剔除假阳性：出处标记整体、6 位代码、日期、时刻、百分比本身不单独算数字
_NOISE = (
    _MARK, _CALC,
    re.compile(r"\b\d{6}\b"),                       # 600519
    re.compile(r"\d{4}-\d{2}-\d{2}"),               # 2026-11-06
    re.compile(r"\b\d{8}\b"),                       # 20261030
    re.compile(r"\b\d{1,2}[:：]\d{2}\b"),           # 9:35
)
_ANY_NUM = re.compile(r"-?\d+(?:\.\d+)?")

_ALLOWED_NODES = (ast.Expression, ast.BinOp, ast.Constant, ast.Name, ast.Load,
                  ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Attribute, ast.Subscript,
                  # 计算式里的负数字面量（v0.2.247）：`-1.5 + -1.7` 是合法算术，但
                  # `UnaryOp/USub/UAdd` 不在白名单里 → ValueError → path_missing。
                  # 生产实测 2026-12-17 单日 20 条这种失败（`原因=path_missing 出处=.计算式`）。
                  # 只放行一元正负号，仍然**没有** Call/Subscript-非字面量等危险节点。
                  ast.UnaryOp, ast.USub, ast.UAdd)

#: 计算式里的 `bars.0.close`：提示词教模型用点号写下标（`llm/prompts.py:16`），
#: 但 `x.0.y` 不是合法 Python，`ast.parse` 直接 SyntaxError。这里先把「点号 +
#: 纯数字段」换成下标再解析。**前一个字符必须是标识符/右括号**（不能是数字，
#: 否则 `10.0 - 3.2` 里的 `10.0` 会被换成 `10[0]`）。
_DOT_INDEX = re.compile(r"(?<=[A-Za-z_)\]])\.(\d+)(?=\.|[)\s]|$|[-+*/,])")


@dataclass
class Claim:
    value: float
    shown_decimals: int
    tool: str
    path: str | None = None          # 直接引用
    expr: str | None = None          # 计算表达式


@dataclass
class Mismatch:
    sentence: str
    claim: Claim
    actual: float | None
    reason: Literal["path_missing", "value_differs"]


@dataclass
class GroundedText:
    text: str
    ungrounded: bool                 # 有数字没出处
    failed: bool                     # 有对不上的（重写一次后仍有）


def _decimals(raw: str) -> int:
    return len(raw.split(".", 1)[1]) if "." in raw else 0


def _rounding_tolerance(decimals: int) -> float:
    """按「展示位数」放宽的绝对容差：半个最末位 + 极小相对项。

    只按半个 ULP 比还不够：浮点里 `round(1.7987720417222, 1)` 是 `1.8`，
    差值 `0.0012279…` 小于 `0.05`，本来就能过；真正卡住的是 `1e-6` 相对容差。
    这里只引入展示位数带来的误差，**不引入任何其它放宽**：展示 0 位允许 ±0.5、
    1 位 ±0.05、2 位 ±0.005；再加一个与数量级成正比的极小项，避免大绝对值数字
    （如价格 32.9 vs 32.94，半个最末位 0.05 够用；指数收益率 4.31 对 4.3113857518
    差 0.0014 < 0.005 同样够用）——不需要额外相对项。
    """
    return 0.5 * (10 ** (-decimals)) + 1e-12


def extract(text: str) -> tuple[list[Claim], list[str]]:
    claims: list[Claim] = []
    for m in _MARK.finditer(text or ""):
        claims.append(Claim(value=float(m.group(1)), shown_decimals=_decimals(m.group(1)),
                            tool=m.group(2), path=m.group(3)))
    for m in _CALC.finditer(text or ""):
        claims.append(Claim(value=float(m.group(1)), shown_decimals=_decimals(m.group(1)),
                            tool="", path=None, expr=m.group(2).strip()))

    ungrounded: list[str] = []
    for raw in _SENT_SPLIT.split(text or ""):
        sent = raw.strip()
        if not sent:
            continue
        stripped = sent
        for pat in _NOISE:
            stripped = pat.sub(" ", stripped)
        if _ANY_NUM.search(stripped):
            ungrounded.append(sent)
    return claims, ungrounded


# ---- 路径取值 -------------------------------------------------------------

def _walk(root: Any, path: str) -> Any:
    cur = root
    for part in path.split("."):
        if isinstance(cur, dict):
            if part not in cur:
                raise KeyError(part)
            cur = cur[part]
        elif isinstance(cur, (list, tuple)):
            try:
                cur = cur[int(part)]
            except ValueError:
                # **模型把行列表当字典用**（v0.2.240）：`rows.new_dzqj.chg`。
                # `rows` 是列表，`int("new_dzqj")` 失败，原实现直接 path_missing，
                # 整句被替换成占位句。生产实测 2026-12-15：15 条便签里 8 条带
                # 「数据校验失败」，多数是这个形状，而引用的那一行确实在返回里。
                cur = _row_by_key(cur, part)
        else:
            raise KeyError(part)
    return cur


def _row_by_key(rows: Any, key: str) -> Any:
    """把列表当成"以 `code`/`name` 为键的行集"，返回唯一命中的那一行。

    **必须唯一**：两行同名时挑一行就是在猜，宁可 `path_missing` 让句子被替换，
    也不能替模型把数字凑上。找不到同理。
    """
    hits = [r for r in rows
            if isinstance(r, dict) and key in (r.get("code"), r.get("name"))]
    if len(hits) != 1:
        raise KeyError(key)
    return hits[0]


def _resolve(claim: Claim, returns: dict[str, list[dict]]) -> Any:
    envs = returns.get(claim.tool) or []
    if not envs:
        raise KeyError("no_return")
    last = envs[-1]
    return _walk(last, claim.path or "")


# ---- 表达式（AST 白名单，绝不 eval） ---------------------------------------

def _eval_expr(expr: str, returns: dict[str, list[dict]]) -> float:
    src = expr.replace("×", "*").replace("÷", "/").replace("＋", "+").replace("－", "-")
    src = _DOT_INDEX.sub(r"[\1]", src)
    tree = ast.parse(src, mode="eval")
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_NODES):
            raise ValueError(f"不允许的表达式节点 {type(node).__name__}")
    def _val(n):
        if isinstance(n, ast.Expression):
            return _val(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return float(n.value)
        if isinstance(n, ast.UnaryOp):
            v = _val(n.operand)
            if isinstance(n.op, ast.USub):
                return -v
            if isinstance(n.op, ast.UAdd):
                return v
            raise ValueError("不支持的一元运算")
        if isinstance(n, ast.BinOp):
            a, b = _val(n.left), _val(n.right)
            if isinstance(n.op, ast.Add):
                return a + b
            if isinstance(n.op, ast.Sub):
                return a - b
            if isinstance(n.op, ast.Mult):
                return a * b
            if isinstance(n.op, ast.Div):
                return a / b
            raise ValueError("不支持的运算符")
        if isinstance(n, ast.Attribute):
            return _walk_env(returns, _path_of(n))
        if isinstance(n, ast.Subscript):
            # 只接受 `base[数字]`（`_DOT_INDEX` 换出来的数组下标）；
            # 其它下标形式（变量、切片）一律拒绝
            base = n.value
            idx = n.slice
            if (isinstance(idx, ast.Constant) and isinstance(idx.value, int)
                    and not isinstance(idx.value, bool)
                    and isinstance(base, (ast.Attribute, ast.Name))):
                got = _val(base)
                if isinstance(got, (list, tuple)) and 0 <= idx.value < len(got):
                    return got[idx.value]
            raise ValueError("不支持的下标表达式")
        raise ValueError(f"不允许的表达式成分 {type(n).__name__}")
    return _val(tree)


def _walk_env(returns: dict, path: str) -> Any:
    """表达式里的 `get_quote.data.price`：先按工具名取**本轮最近一次**信封，再走剩余路径。"""
    tool, _, rest = path.partition(".")
    envs = returns.get(tool) or []
    if not envs:
        raise KeyError(tool)
    return _walk(envs[-1], rest) if rest else envs[-1]


def _path_of(node) -> str:
    parts: list[str] = []
    while True:
        if isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        elif (isinstance(node, ast.Subscript)
              and isinstance(node.slice, ast.Constant)
              and isinstance(node.slice.value, int)
              and not isinstance(node.slice.value, bool)):
            # `bars[0].close`（`_DOT_INDEX` 从 `bars.0.close` 换出来的）→ 路径段 "0"
            parts.append(str(node.slice.value))
            node = node.value
        else:
            break
    if not isinstance(node, ast.Name):
        raise ValueError("表达式路径必须以工具名开头")
    parts.append(node.id)
    return ".".join(reversed(parts))


# ---- 校验 -----------------------------------------------------------------

def check(claims: list[Claim], returns: dict[str, list[dict]]) -> list[Mismatch]:
    out: list[Mismatch] = []
    for c in claims:
        try:
            actual = _eval_expr(c.expr, returns) if c.expr else _resolve(c, returns)
        except (KeyError, IndexError, ValueError, TypeError, SyntaxError, ArithmeticError):
            out.append(Mismatch(sentence="", claim=c, actual=None, reason="path_missing"))
            continue
        if isinstance(actual, bool) or not isinstance(actual, (int, float)):
            out.append(Mismatch(sentence="", claim=c, actual=None, reason="path_missing"))
            continue
        actual = float(actual)
        # 声称的位数比实际值的有效位数更多 → 模型编了一个它没见过的数（如 32.943 对 32.94）。
        actual_decimals = len(repr(actual).split(".", 1)[1]) if "." in repr(actual) else 0
        if c.shown_decimals > actual_decimals + 2:
            out.append(Mismatch(sentence="", claim=c, actual=actual, reason="value_differs"))
            continue
        if abs(c.value - actual) > _rounding_tolerance(c.shown_decimals) + abs(actual) * 1e-12:
            out.append(Mismatch(sentence="", claim=c, actual=actual, reason="value_differs"))
    return out


def _with_sentences(text: str, mismatches: list[Mismatch]) -> list[Mismatch]:
    """给每条 Mismatch 补上原句：重写提示词要指名「哪句的哪个数对不上」。"""
    sentences = [s for s in _SENT_SPLIT.split(text or "") if s.strip()]
    for m in mismatches:
        needle = f"{m.claim.value:g}"
        m.sentence = next((s.strip() for s in sentences if needle in s), "")
    return mismatches


#: 校验不通过时替换掉的固定文案。抽成常量：`chat`、`agent/push` 与测试都按这句判断。
UNVERIFIED_SENTENCE = "数据校验失败，请查网页。"

# 连续出现的占位句（中间可能夹空白/换行/分隔符）只留一句
_REPEATED_PLACEHOLDER = re.compile(
    re.escape(UNVERIFIED_SENTENCE) + r"(?:\s*[／/\-—]*\s*" + re.escape(UNVERIFIED_SENTENCE) + r")+")

def _path_head(claim: Claim) -> str:
    """只有路径的**首段**能落库：`data` / `rows` / ``（计算式）。

    模型的路径是它自己写的文本，可能夹着任意内容；诊断只需要"哪一类形状"，
    首段够用，也避免把长串用户内容带进 job_state。
    """
    if not claim.path:
        return ""
    head = claim.path.split(".", 1)[0]
    return head[:24]


async def enforce(text: str, returns: dict[str, list[dict]],
                  rewrite: Callable[[str, list[Mismatch]], Awaitable[str]],
                  on_miss: Callable[[str, str, str], None] | None = None) -> GroundedText:
    claims, ungrounded = extract(text)
    bad = _with_sentences(text, check(claims, returns))
    if not bad:
        return GroundedText(text=text, ungrounded=bool(ungrounded), failed=False)

    retried = await rewrite(text, bad)
    claims2, ungrounded2 = extract(retried)
    still = _with_sentences(retried, check(claims2, returns))
    if still:
        # 重写一次仍然对不上：把出问题的句子换成固定文案，别把错数字发出去
        # **留下诊断样本**（v0.2.225）：2026-12-08 当天 24 条推送里 9 条（37%）
        # 带占位句，但原始句子被替换后**再也看不到**——想查是哪类数字对不上
        # 无从查起。这里把「被替换的原句 + 工具里的真值 + 原因」记进进程日志，
        # 只打前 3 条（一轮最多几条），不落库、不带正文全文。
        try:
            import logging as _log

            _lg = _log.getLogger("grounding")
            for _m in still[:3]:
                # **不记录原句**（v0.2.227 评审 P2）：`chat` 也走这条路径，
                # assistant 原话可能带着用户上下文——截断不等于脱敏。
                # 诊断需要的是「哪个工具的哪个字段、声明值、真值」，够定位。
                _claim = _m.claim
                # **计算式也不能原样记**（v0.2.229 评审 Minor）：`expr` 是从
                # 模型输出里切出来的，校验失败时未经 AST 白名单，可能就是
                # 用户内容；只记长度。
                if _claim.path:
                    _where = _claim.path
                elif _claim.expr:
                    _where = f"计算式(长度 {len(_claim.expr)})"
                else:
                    _where = ""
                _lg.warning("占位句替换：原因=%s 声明值=%r 出处=%s.%s 真值=%r 句长=%d",
                            _m.reason, _claim.value, _claim.tool, _where, _m.actual,
                            len(_m.sentence or ""))
        except Exception:                          # noqa: BLE001 —— 诊断不能影响正文
            pass
        out = retried
        # **样本要能落库**（v0.2.240）：2026-12-15 当天 15 条便签里 8 条带占位句，
        # 而进程日志随部署清空——事后再也查不到是哪类引用对不上。
        # 回调只收「原因 + 工具 + 路径首段」，不收原句、不收用户内容。
        if on_miss is not None:
            for m in still:
                try:
                    on_miss(m.reason, m.claim.tool, _path_head(m.claim))
                except Exception:                  # noqa: BLE001 —— 诊断不能影响正文
                    pass
        for m in still:
            if m.sentence:
                out = out.replace(m.sentence, UNVERIFIED_SENTENCE)
        # **连续重复的占位句合并成一句**（v0.2.202）。生产实测近 7 天 135 条推送里
        # 35 条（26%）带这个占位句，11-30 那天 24 条里 12 条；最狠的一条正文只有
        # 24 字，内容就是两句「数据校验失败，请查网页。」
        # 根因是模型爱重复句式：三句都算错就替换出三句一模一样的话，
        # 除了把正文冲干净什么都没说明。
        out = _REPEATED_PLACEHOLDER.sub(UNVERIFIED_SENTENCE, out)
        return GroundedText(text=out, ungrounded=bool(ungrounded2), failed=True)
    return GroundedText(text=retried, ungrounded=bool(ungrounded2), failed=False)
