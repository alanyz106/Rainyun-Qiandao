// Cap hashwx PoW 求解器（Node 版）。
//
// 为什么需要它：Cap 的 PoW 是「在 WASM 里逐个 nonce 试」，每命中一道题平均要
// 算 25 万次。Python 走 wasmtime 时每次调用都有跨语言开销（实测 ~9k hash/s），
// 一道题要一分钟以上；而 Node 用 compiled 模式能到 20 万 hash/s，一道题 1~3 秒。
//
// 用法（由 rainyun/cap/pow.py 调用）：
//   node hashwx_solver.js  <payload-json>
// 输出一行 JSON： {"nonce": "12345", "hashes": 66729, "ms": 1203}
// 出错时输出 {"error": "..."} 并以非 0 退出。

import { readFileSync } from "node:fs";
import { createHash } from "node:crypto";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const WASM_PATH = join(HERE, "hashwx.wasm");
const U64 = 0xFFFFFFFFFFFFFFFFn;

/** 建一个 compiled 模式的 solver（需先 hashwx_make 才能拿到子模块字节）。 */
const WASM_BYTES = readFileSync(WASM_PATH);

/**
 * 求一道 hashwx 题。
 *
 * 重要教训：Cap 的 wasm 有两条 API 路径
 *   - plain:     hashwx_exec(ctx, nonce)                     ← 服务端校验用的就是这条
 *   - compiled:  hashwx_exec_begin + 子模块 exec + exec_final
 *
 * compiled 看起来更快，但子模块需要 hashwx_exec_begin 事先把寄存器/内存状态
 * 准备好，用法稍有偏差就会算出**合法但不被服务端接受**的 nonce（表现为
 * 4 道题全算出来、redeem 却一直 invalid_solution）。
 *
 * 实测 plain 模式约 39k hash/s，一道题 1~6 秒，完全够用；宁可慢一点也不能错。
 */
function solveOne(payload, workerIndex = 0, workerCount = 1) {
  const instance = new WebAssembly.Instance(new WebAssembly.Module(WASM_BYTES), {});
  const ex = instance.exports;
  if (ex._initialize) ex._initialize();
  return solveWith(ex, payload, workerIndex, workerCount);
}

function solveWith(ex, payload, workerIndex = 0, workerCount = 1) {
  const { c: seedHex, d, n } = payload;
  if (typeof seedHex !== "string" || seedHex.length !== 64) {
    throw new Error(`challenge.c 非法: ${seedHex}`);
  }
  const width = Number(n) >>> 0;
  const divisor = BigInt(d);
  if (width < 1 || divisor < 1n) {
    throw new Error(`challenge 参数非法: d=${d} n=${n}`);
  }
  const target = U64 / divisor;

  const ctx = ex.hashwx_alloc(0); // 0 = plain 模式，与服务端校验路径一致
  if (ctx <= 0) throw new Error("hashwx_alloc 失败");
  const seedPtr = ex.hashwx_seed(ctx);
  const memory = ex.memory;

  const input = Buffer.alloc(40);
  Buffer.from(seedHex, "hex").copy(input, 0);

  const started = Date.now();
  let hashes = 0;
  for (let epoch = workerIndex; epoch < 4000; epoch += workerCount) {
    input.writeBigUInt64LE(BigInt(epoch), 32);
    new Uint8Array(memory.buffer, seedPtr, 32).set(
      createHash("sha256").update(input).digest(),
    );
    ex.hashwx_make(ctx, seedPtr);

    const base = BigInt(epoch) * BigInt(width);
    for (let i = 0; i < width; i++) {
      const nonce = base + BigInt(i);
      const value = BigInt.asUintN(64, ex.hashwx_exec(ctx, nonce));
      hashes++;
      if (value <= target) {
        return {
          nonce: nonce.toString(),
          hashes,
          ms: Date.now() - started,
          value: value.toString(),
          target: target.toString(),
        };
      }
    }
  }
  throw new Error("hashwx: 4000 个 epoch 内未找到解");
}

async function main() {
  const arg = process.argv[2];
  if (!arg) {
    console.log(JSON.stringify({ error: "缺少 payload 参数" }));
    process.exit(2);
  }
  const payload = JSON.parse(arg);
  const workers = Math.max(1, Number(process.env.CAP_POW_WORKERS || 1));

  if (workers === 1) {
    try {
      console.log(JSON.stringify(solveOne(payload)));
    } catch (err) {
      console.log(JSON.stringify({ error: String((err && err.message) || err) }));
      process.exit(1);
    }
    return;
  }

  // 多线程：每个 worker 负责 epoch % workers === i 的那部分
  const { Worker, isMainThread, workerData, parentPort } = await import("node:worker_threads");
  const results = await Promise.all(
    Array.from({ length: workers }, (_, i) => new Promise((resolve) => {
      const w = new Worker(new URL(import.meta.url), {
        workerData: { payload, workerIndex: i, workerCount: workers },
      });
      w.on("message", resolve);
      w.on("error", () => resolve(null));
    })),
  );
  const hit = results.find((r) => r && r.nonce !== undefined);
  if (hit) {
    console.log(JSON.stringify(hit));
  } else {
    const err = results.find((r) => r && r.error);
    console.log(JSON.stringify({ error: err ? err.error : "所有 worker 均未命中" }));
    process.exit(1);
  }
}

// worker 入口
if (!process.argv[2] && process.env.CAP_POW_WORKER !== "1") {
  // 正常主进程
} 

const workerThreads = await import("node:worker_threads");
if (workerThreads.isMainThread === false && workerThreads.workerData) {
  const { payload, workerIndex, workerCount } = workerThreads.workerData;
  try {
    workerThreads.parentPort.postMessage(solveOne(payload, workerIndex, workerCount));
  } catch (err) {
    workerThreads.parentPort.postMessage({ error: String((err && err.message) || err) });
  }
} else {
  main();
}
