"""Cap instrumentation 反混淆与本地复算（纯 Python，无需浏览器）。

背景
----
Cap（https://github.com/tiagozip/cap，Apache-2.0）除 PoW 外还有第二层校验：
instrumentation。服务端每次生成一段随机混淆的 JS 放进 sandbox iframe 执行，
它既是环境探针（探测无头浏览器 / 自动化工具），也做数据绑定。

脚本内嵌一组随机常量（4 个 salt、2 个 hash 种子）。客户端算出 4 个变量后：

    state[key] = ((var ^ salt [^ g]) & 0x7FFFFFFF) % 900000 + 100000

服务端不保存这些随机常量，只存加密的 binding；收到提交的 d 后，
用 boundValues(binding, d) 重算期望值。

突破口
------
这些常量明文在客户端脚本里（仅被字符串表混淆），且

    g_i = hash(ser, outer_i ^ hash(mix, inner_i))

其中 ser 就是提交的 d 的 JSON 串，mix 是 4 个变量值按 int32 有符号、逗号拼接。
因此 state 可在本地完整复算 —— 不需要真浏览器。

算法与 cap 源码 core/src/instrumentation.js 对齐：
    hash(s, seed): h = seed >>> 0
                   每字符: h ^= code
                           h = (h + (h<<1) + (h<<4) + (h<<7) + (h<<8) + (h<<24)) >>> 0
"""

import json
import logging
import re

logger = logging.getLogger(__name__)

_MASK32 = 0xFFFFFFFF
_INT32_MAX = 0x7FFFFFFF


# ------------------------------------------------------------------ 基础算法

def cap_hash(text, seed):
    """等价于 Cap 脚本的 $H(s, seed) / 服务端 hashWith(seed)。"""
    h = seed & _MASK32
    for ch in text:
        h ^= ord(ch)
        h = (h + (h << 1) + (h << 4) + (h << 7) + (h << 8) + (h << 24)) & _MASK32
    return h


def to_int32(value):
    value &= _MASK32
    return value - 0x100000000 if value >= 0x80000000 else value


def dom_sum(x, y, z):
    """等价于 Cap 的 domSumMock（已用 200 组随机样本与真实 DOM 版比对）。

    客户端用 document.createElement 搭 8 层链、再从叶子回溯累加 textContent；
    这里用等价的路径模拟。
    """
    root = {"root": True}
    cur = root
    for val in (x, y, z):
        v = val
        node = cur
        for _ in range(8):
            child = {"parent": node, "text": v}
            if (v & 1) == 0:
                node = child
            v >>= 1
        cur = node

    total = 0
    node = cur
    while node is not root and node is not None:
        total += node["text"]
        node = node["parent"]
    # JS 的 % 保留被除数符号（与 Python 不同），且这里的结果会参与后续异或
    return total % 256 if total >= 0 else -((-total) % 256)


def serialize_bound(data):
    """按服务端要求序列化 d：键名升序、无空格。

    服务端 parseBound 会校验 serializeBound(JSON.parse(s)) == s，
    因此必须与 cap 的 canonicalize + JSON.stringify 逐字节一致。
    """
    return _dump_canonical(data)


def _dump_canonical(value):
    if isinstance(value, dict):
        return "{" + ",".join(
            json.dumps(k, ensure_ascii=False) + ":" + _dump_canonical(value[k])
            for k in sorted(value)
        ) + "}"
    if isinstance(value, list):
        return "[" + ",".join(_dump_canonical(v) for v in value) + "]"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    return "null"


# ------------------------------------------------------------------ 反混淆

_TABLE_DECL_RE = re.compile(r"^var (_T[0-9a-fA-F]+)\s*=")
_ESCAPES = {
    "n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f",
    "v": "\v", "\\": "\\", "/": "/", "'": "'", '"': '"', "0": "\0",
}


def _slice_array(src, start):
    """从 src[start]（'['）截出配平的数组字面量。"""
    depth = 0
    i = start
    quote = None
    while i < len(src):
        ch = src[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "\"'":
            quote = ch
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
        i += 1
    raise ValueError("字符串表未闭合")


def _parse_string_array(literal):
    """解析单层字符串数组字面量，例如 ["a", 'b']。"""
    out = []
    i = 0
    n = len(literal)
    while i < n:
        ch = literal[i]
        if ch in "[,] \t\r\n":
            i += 1
            continue
        if ch not in "\"'":
            raise ValueError(f"数组元素起始字符异常: {ch!r}")
        quote = ch
        i += 1
        buf = []
        while i < n:
            c = literal[i]
            if c == "\\":
                nxt = literal[i + 1]
                if nxt in _ESCAPES:
                    buf.append(_ESCAPES[nxt])
                    i += 2
                    continue
                if nxt == "u":
                    if literal[i + 2] == "{":
                        end = literal.index("}", i + 3)
                        buf.append(chr(int(literal[i + 3:end], 16)))
                        i = end + 1
                    else:
                        buf.append(chr(int(literal[i + 2:i + 6], 16)))
                        i += 6
                    continue
                if nxt == "x":
                    buf.append(chr(int(literal[i + 2:i + 4], 16)))
                    i += 4
                    continue
                buf.append(nxt)
                i += 2
                continue
            if c == quote:
                i += 1
                break
            buf.append(c)
            i += 1
        out.append("".join(buf))
    return out


def deobfuscate(script):
    """把 _Txxxx[n] 还原为字符串字面量。未混淆时原样返回。"""
    m = _TABLE_DECL_RE.match(script)
    if not m:
        return script

    table_name = m.group(1)
    arr_start = script.index("[", script.index("=", m.end() - 1))
    table = _parse_string_array(_slice_array(script, arr_start))

    body_start = script.find(";(function(){")
    body = script[body_start:] if body_start >= 0 else script
    pattern = re.compile(r"\b" + re.escape(table_name) + r"\[(\d+)\]")

    def repl(match):
        idx = int(match.group(1))
        if idx >= len(table):
            return match.group(0)
        return json.dumps(table[idx], ensure_ascii=False)

    return pattern.sub(repl, body)


# ------------------------------------------------------------------ 结构解析

_VARS_RE = re.compile(
    r"var (\w+)=(\d+)(?:,(\w+)=(\d+),(\w+)=(\d+),(\w+)=(\d+)"
    r"|;var (\w+)=(\d+);var (\w+)=(\d+);var (\w+)=(\d+));function"
)
_STATE_RE = re.compile(
    r'([\w$]+)\["([\w$]+)"\]=\(\(([\w$]+)\["\2"\]\^(\d+)(?:\^([\w$]+))?\)'
    r"&(?:0x7FFFFFFF|2147483647)\)"
    r"%(?:900000|9e5)\+(?:100000|1e5)"
)
# g 的定义有两种写法：
#   ① 命名式：  g1 = hash(ser, (outer ^ hash(mix, inner))>>>0)
#   ② 内联式：  var l=serialize(a), g1=hash(l,(outer ^ hash(mix,inner))>>>0), ...
# 且哈希函数名可能是 $ 这类非 \w 字符，所以标识符统一用 [\w$]+。
_G_RE = re.compile(
    r'([\w$]+)=([\w$]+)\(([\w$]+),\((-?\d+)\^\2\('
    r'((?:[\w$]+\["[\w$]+"\]\+","\+)*[\w$]+\["[\w$]+"\])'
    r",(-?\d+)\)\)>>>0\)"
)
_MIX_KEY_RE = re.compile(r'\["([\w$]+)"\]')
_U_PAIR_RE = re.compile(r'([\w$]+)\["([\w$]+)"\]=([\w$]+)')
_NONCE_RE = re.compile(r'nonce:"([0-9a-f]{32})"')

# vars 计算段里只出现这几种语句形式（均已按 JS 语义做 int32 处理）
_EQ_UA = re.compile(
    r"^(\w+)\s*=\s*\1\s*\^\s*\(navigator\.userAgent\s*\?\s*(\d+)\s*:\s*(\d+)\)$"
)
_EQ_NOT = re.compile(r"^(\w+)\s*=\s*~\(\s*(\w+)\s*&\s*(\w+)\s*\)$")
_EQ_XOR = re.compile(r"^(\w+)\s*=\s*\1\s*\^\s*(\w+)$")
_EQ_OR = re.compile(r"^(\w+)\s*=\s*\1\s*\|\s*(\w+)$")
_EQ_AND = re.compile(r"^(\w+)\s*=\s*\1\s*&\s*(\w+)$")
_EQ_CALL3 = re.compile(
    r"^(\w+)\s*=\s*(\w+)\(\s*(\w+)\s*,\s*(\w+)\s*,\s*(\w+)\s*\)$"
)


def _strip_functions(segment):
    """删掉 segment 里所有 ``name(...){...}`` 形式的函数定义。

    vars 声明结尾的 ``function`` 关键字会一并切走（名字紧贴在后面），
    因此这里不带 function 关键字匹配。支持嵌套函数与大括号配平。
    """
    out = []
    i = 0
    n = len(segment)
    fn_re = re.compile(r"\b(\w+)\s*\([^(){}]*\)\s*\{")
    while i < n:
        m = fn_re.search(segment, i)
        if not m:
            out.append(segment[i:])
            break
        out.append(segment[i:m.start()])
        k = m.end() - 1  # 指向 '{'
        depth = 0
        quote = None
        while k < n:
            ch = segment[k]
            if quote:
                if ch == "\\":
                    k += 2
                    continue
                if ch == quote:
                    quote = None
            elif ch in "\"'":
                quote = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    k += 1
                    break
            k += 1
        i = k
    return "".join(out)


def _split_statements(code):
    """按顶层逗号/分号切分语句（忽略括号与三元表达式内部）。"""
    parts = []
    buf = []
    depth = 0
    for ch in code:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch in ",;" and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return [p for p in parts if p]


def _apply_stmt(stmt, env, helper_fn, helper_dom):
    m = _EQ_UA.match(stmt)
    if m:
        # f = f ^ (navigator.userAgent ? A : B) —— 浏览器环境取真分支 A
        dst = m.group(1)
        env[dst] = to_int32(env[dst] ^ int(m.group(2)))
        return
    m = _EQ_NOT.match(stmt)
    if m:
        dst, a, b = m.group(1), m.group(2), m.group(3)
        env[dst] = to_int32(~(to_int32(env[a]) & to_int32(env[b])))
        return
    m = _EQ_XOR.match(stmt)
    if m:
        dst, src = m.group(1), m.group(2)
        env[dst] = to_int32(env[dst] ^ env[src])
        return
    m = _EQ_OR.match(stmt)
    if m:
        dst, src = m.group(1), m.group(2)
        env[dst] = to_int32(env[dst] | env[src])
        return
    m = _EQ_AND.match(stmt)
    if m:
        dst, src = m.group(1), m.group(2)
        env[dst] = to_int32(env[dst] & env[src])
        return
    m = _EQ_CALL3.match(stmt)
    if m:
        dst, fn = m.group(1), m.group(2)
        a, b, c = m.group(3), m.group(4), m.group(5)
        va, vb, vc = env[a], env[b], env[c]
        if fn == helper_fn:
            # helper F(a,b,c) 的等价式：(c^a) | (c^b)
            env[dst] = to_int32(to_int32(vc ^ va) | to_int32(vc ^ vb))
        elif fn == helper_dom:
            env[dst] = dom_sum(va, vb, vc)
        else:
            raise ValueError(f"未知 helper: {fn}")
        return
    raise ValueError(f"无法解析的算式语句: {stmt[:120]}")


def solve_instrumentation(html, probe_data):
    """解析 challenge 脚本，本地复算 state。

    :param html: 已解压（未反混淆）的 instrumentation 脚本
    :param probe_data: 要提交的 d（dict）
    :return: (nonce_id, state_dict, serialized_d)
    """
    body = deobfuscate(html)

    m = _VARS_RE.search(body)
    if not m:
        raise ValueError("未找到 vars 声明，Cap 脚本结构可能已变更")
    g = m.groups()
    if g[2] is not None:  # 逗号式 var a=1,b=2,c=3,d=4;
        vars_ = [g[0], g[2], g[4], g[6]]
        inits = [int(g[1]), int(g[3]), int(g[5]), int(g[7])]
    else:  # 分号式 var a=1;var b=2;...
        vars_ = [g[0], g[8], g[10], g[12]]
        inits = [int(g[1]), int(g[9]), int(g[11]), int(g[13])]

    # 声明结尾的 "function" 关键字之后紧跟第一个 helper 名；
    # 第二个 helper 名在第一个 helper 定义结束后的 "function " 之后。
    head = body[m.end():m.end() + 40]
    hm = re.match(r"\s*(\w+)\s*\(", head)
    if not hm:
        raise ValueError("未找到第一个 helper 名")
    helper_fn = hm.group(1)
    # 第一个 helper 体是 "name(...){...}"，跨过它再找第二个 "function name("
    body_start = body.index("{", m.end() + hm.end() - 1)
    depth = 0
    k = body_start
    quote = None
    while k < len(body):
        ch = body[k]
        if quote:
            if ch == "\\":
                k += 2
                continue
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                k += 1
                break
        k += 1
    hm2 = re.search(r"\bfunction\s+(\w+)\s*\(", body[k:])
    if not hm2:
        raise ValueError("未找到第二个 helper 名")
    helper_dom = hm2.group(1)

    out_idx = body.find("={};", m.end())
    if out_idx < 0:
        raise ValueError("未找到输出对象")
    out_start = body.rfind("var ", 0, out_idx)
    code = _strip_functions(body[m.end():out_start])
    code = re.sub(r"^\s*function\b", "", code).strip()

    env = {name: value for name, value in zip(vars_, inits)}
    for stmt in _split_statements(code):
        _apply_stmt(stmt, env, helper_fn, helper_dom)
    raw = {name: env[name] for name in vars_}

    # U 段： var z={};return z["key"]=var,...
    u_end = body.find("})()", out_idx)
    u_seg = body[out_idx: u_end if u_end > 0 else out_idx + 800]
    u_pairs = [(mm.group(2), mm.group(3)) for mm in _U_PAIR_RE.finditer(u_seg)]
    vals = {}
    if u_pairs:
        for key, var_name in u_pairs:
            if var_name in raw:
                vals[key] = raw[var_name]
    if not vals:
        vals.update(raw)

    states = _STATE_RE.findall(body)
    if len(states) != 4:
        raise ValueError(f"state 条目数异常: {len(states)}")

    ser = serialize_bound(probe_data)

    # g 是绑定项：cap 在不同配置下可能给出 0、1 或 2 个。
    # 有 g 时必须精确解析出 mix 键序（它决定 mix 串），没有则跳过。
    g_defs = _G_RE.findall(body)
    gv = {}
    if g_defs:
        mix_keys = _MIX_KEY_RE.findall(g_defs[0][4])
        if len(mix_keys) != 4:
            raise ValueError(f"mix 键数异常: {len(mix_keys)}")
        mix_str = ",".join(str(to_int32(vals[k])) for k in mix_keys)
        for target, _hash_fn, _src, outer, _mix, inner in g_defs:
            seed = (int(outer) ^ cap_hash(mix_str, int(inner))) & _MASK32
            gv[target] = cap_hash(ser, seed)

    state = {}
    for _out, key, _src_var, salt, extra in states:
        if key not in vals:
            raise ValueError(f"state 键 {key} 未在变量表中出现")
        value = to_int32(vals[key]) ^ int(salt)
        if extra:
            if extra not in gv:
                raise ValueError(f"未定义的 g 变量: {extra}")
            value ^= gv[extra]
        state[key] = ((value & _INT32_MAX) % 900000) + 100000

    nonce = _NONCE_RE.search(body)
    if not nonce:
        raise ValueError("未找到 instrumentation nonce")
    return nonce.group(1), state, ser
