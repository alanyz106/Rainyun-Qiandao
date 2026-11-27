"""hashwx 工作量证明求解器。

雨云签到页用的 CapCaptcha（https://github.com/tiagozip/cap）会给 4 道
`hashwx` 计算题：客户端用 Rust 编译的 WASM 并行暴力搜索 nonce。

    seed = sha256(challenge 的随机 c + 8 字节小端 epoch)   # 每 epoch 一次
    hashwx_make(ctx, seedPtr)                             # 用 seed 初始化内部状态
    value = hashwx_exec(ctx, epoch * n + i)               # 逐个候选值
    命中条件：value <= (2^64 - 1) / d

性能说明
--------
每道题平均要算 ~25 万次。实测本机吞吐：

    Node  compiled 模式    ~200,000 hash/s   → 一道题 1~3 秒   ← 默认走这条
    Node  非 compiled       ~39,000 hash/s   → 一道题 6~10 秒
    Python(wasmtime)          ~9,000 hash/s   → 一道题 30~60 秒

所以默认把搜索交给常驻的 ``hashwx_solver.js``（子进程）；只有 Node 不可用时
才退回进程内 wasmtime 实现（功能一致，只是慢）。

注意：WASM 导出的返回值是有符号 i64，必须按 u64 解释后再比较，
否则永远比不出正确结果（本项目踩过的坑）。
"""

import hashlib
import json
import logging
import os
import shutil
import struct
import subprocess
import time

logger = logging.getLogger(__name__)

_HERE = os.path.dirname(__file__)
_WASM_PATH = os.path.join(_HERE, "hashwx.wasm")
_SOLVER_JS = os.path.join(_HERE, "hashwx_solver.js")
_MAX_EPOCHS = 4000
_NODE_TIMEOUT = 180


class PowError(RuntimeError):
    """PoW 求解失败。"""


def _find_node():
    """找 node 可执行文件；没有则返回 None（改为进程内求解）。"""
    custom = os.getenv("CAP_NODE_BIN")
    if custom and os.path.exists(custom):
        return custom
    return shutil.which("node")


def solve_hashwx(payload):
    """求解单道 hashwx 题，返回 nonce 字符串。"""
    node = _find_node()
    if node:
        try:
            return _solve_via_node(node, payload)
        except PowError:
            raise
        except Exception as exc:
            logger.warning("Node 求解失败(%s)，退回进程内实现", exc)
    return _solve_in_process(payload)


# ------------------------------------------------------------------ Node 桥

def _solve_via_node(node, payload):
    started = time.time()
    try:
        proc = subprocess.run(
            [node, _SOLVER_JS, json.dumps(payload)],
            capture_output=True,
            text=True,
            timeout=_NODE_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise PowError(f"Node 求解超时({_NODE_TIMEOUT}s)") from exc

    line = (proc.stdout or "").strip().splitlines()
    if not line:
        raise PowError(f"Node 无输出（stderr: {(proc.stderr or '')[:200]}）")
    try:
        data = json.loads(line[-1])
    except ValueError as exc:
        raise PowError(f"Node 输出非 JSON: {line[-1][:200]}") from exc

    if data.get("error"):
        raise PowError(f"Node 求解报错: {data['error']}")

    nonce = data.get("nonce")
    if nonce is None:
        raise PowError(f"Node 未返回 nonce: {data}")
    logger.info(
        "PoW 命中: nonce=%s 试算=%s 用时=%.2fs",
        nonce, data.get("hashes"), time.time() - started,
    )
    return str(nonce)


# ------------------------------------------------------------- 进程内兜底

_solver = None


class _InProcessSolver:
    """直接跑官方 wasm（plain 模式）。比 Node 慢，但零外部依赖。

    注意必须用 plain 路径（hashwx_exec），与 cap 服务端 verifyHashwxSolution
    完全一致；compiled 路径虽然更快，但用法不对会算出服务端不认的 nonce。
    """

    def __init__(self):
        import wasmtime

        self._store = wasmtime.Store()
        module = wasmtime.Module.from_file(self._store.engine, _WASM_PATH)
        instance = wasmtime.Instance(self._store, module, [])
        self._ex = instance.exports(self._store)
        try:
            self._ex["_initialize"](self._store)
        except Exception:
            pass
        self._ctx = self._ex["hashwx_alloc"](self._store, 0)
        if self._ctx <= 0:
            raise PowError("hashwx_alloc 失败")
        self._seed_ptr = self._ex["hashwx_seed"](self._store, self._ctx)
        self._mem = self._ex["memory"]
        self._run = self._ex["hashwx_exec"]
        self._make = self._ex["hashwx_make"]

    def solve(self, payload):
        store = self._store
        mem = self._mem
        width = int(payload["n"]) & 0xFFFFFFFF
        divisor = int(payload["d"])
        seed = bytes.fromhex(payload["c"])
        if len(seed) != 32 or width < 1 or divisor < 1:
            raise PowError(f"challenge 参数非法: {payload}")
        target = ((1 << 64) - 1) // divisor

        buf = bytearray(seed) + bytearray(8)
        started = time.time()
        hashes = 0
        for epoch in range(_MAX_EPOCHS):
            buf[32:40] = struct.pack("<Q", epoch)
            mem.write(store, hashlib.sha256(bytes(buf)).digest(), self._seed_ptr)
            self._make(store, self._ctx, self._seed_ptr)

            base = epoch * width
            for i in range(width):
                nonce = base + i
                value = self._run(store, self._ctx, nonce) & 0xFFFFFFFFFFFFFFFF
                hashes += 1
                if value <= target:
                    logger.info(
                        "PoW 命中(进程内): nonce=%d 试算=%d 用时=%.2fs",
                        nonce, hashes, time.time() - started,
                    )
                    return str(nonce)

        raise PowError(f"PoW 在 {_MAX_EPOCHS} 个 epoch 内未找到解（试算 {hashes} 次）")


def _solve_in_process(payload):
    global _solver
    if _solver is None:
        _solver = _InProcessSolver()
    return _solver.solve(payload)
