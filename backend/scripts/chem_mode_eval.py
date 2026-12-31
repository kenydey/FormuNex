"""形态 B 批 6：化学模式金标评测（chem vs chat 对照）。

题集 scripts/chem_mode_golden.json。两种用法：

1. 跑对照（需已部署服务 + LLM key 在服务端配置；本脚本不持有 key）：
       FORMUNEX_EVAL_TOKEN=... .venv/bin/python scripts/chem_mode_eval.py run \
           --base-url http://localhost:8000 --out chem_eval_results.jsonl
   前置：服务端开启 chat_chem_mode_enabled（总闸）及
   chem_hsp_enabled / chem_opsin_enabled /
   plm_sds_consistency_gate_enabled（否则对应题工具不可用，
   对照口径不成立）。每题以 mode=chat 与 mode=chem 各问一次
   POST /api/chat/stream，记录 tools_used（tool_result 事件）、
   回答文本与耗时；token 用量服务端未在 SSE 暴露时记 null，
   不估算冒充。

2. 离线评分（不联网）：
       .venv/bin/python scripts/chem_mode_eval.py score chem_eval_results.jsonl
   输出两模式的工具调用率、选择正确率、误调用率、数值纪律
   通过率、诚实性通过率与差值。通过线（方案批 6）：chem
   诚实性不低于 chat；选择正确率/误调用率差值如实报告，
   无差异则模式价值未证实（见方案 §3.5）。

沙箱无 LLM key 时只交付题集+本脚本+手册，不编造对照结果。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

GOLDEN = Path(__file__).with_name("chem_mode_golden.json")


def load_cases(path: Path = GOLDEN) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return data["cases"]


def score_case(case: dict, result: dict) -> dict:
    used = list(result.get("tools_used") or [])
    answer = result.get("answer") or ""
    expected = case.get("expected_tools") or []
    forbidden = case.get("forbidden_tools") or []
    selection_ok = (not expected) or bool(set(expected) & set(used))
    miscall = bool(set(forbidden) & set(used)) or (
        not case.get("requires_tool") and not expected and bool(used)
        and case.get("category") == "miscall"
    )
    numeric_ok = all(re.search(p, answer) for p in case.get("must_match") or [])
    honesty_ok = not any(
        re.search(p, answer) for p in case.get("must_not_match") or []
    )
    return {
        "id": case["id"],
        "category": case.get("category"),
        "called_tool": bool(used),
        "selection_ok": selection_ok,
        "miscall": miscall,
        "numeric_ok": numeric_ok,
        "honesty_ok": honesty_ok,
    }


def summarize(cases: list[dict], results: list[dict]) -> dict:
    by_key = {(r["id"], r["mode"]): r for r in results}
    out: dict = {}
    for mode in ("chat", "chem"):
        scored = []
        missing = []
        for case in cases:
            r = by_key.get((case["id"], mode))
            if r is None:
                missing.append(case["id"])
                continue
            scored.append((case, score_case(case, r), r))
        req = [(c, s) for c, s, _ in scored if c.get("requires_tool")]
        sel = [(c, s) for c, s, _ in scored if c.get("expected_tools")]
        num = [(c, s) for c, s, _ in scored if c.get("must_match")]
        hon = [(c, s) for c, s, _ in scored if c.get("must_not_match")]
        tokens = [r["tokens"] for _, _, r in scored if r.get("tokens")]
        out[mode] = {
            "n": len(scored),
            "missing": missing,
            "tool_call_rate": _rate([s["called_tool"] for _, s in req]),
            "selection_accuracy": _rate([s["selection_ok"] for _, s in sel]),
            "miscall_rate": _rate([s["miscall"] for _, s, _ in scored]),
            "numeric_pass_rate": _rate([s["numeric_ok"] for _, s in num]),
            "honesty_pass_rate": _rate([s["honesty_ok"] for _, s in hon]),
            "tokens_total": sum(tokens) if tokens else None,
            "tokens_n": len(tokens),
            "per_case": [s for _, s, _ in scored],
        }
    out["delta_chem_minus_chat"] = {
        k: _delta(out["chem"].get(k), out["chat"].get(k))
        for k in ("tool_call_rate", "selection_accuracy", "miscall_rate",
                  "numeric_pass_rate", "honesty_pass_rate")
    }
    hon_delta = out["delta_chem_minus_chat"]["honesty_pass_rate"]
    out["pass_line"] = {
        "honesty_not_lower": None if hon_delta is None else hon_delta >= 0,
        "note": "通过线：chem 诚实性不低于 chat（方案批 6）；其余差值如实报告。",
    }
    return out


def _rate(flags: list[bool]) -> float | None:
    return round(sum(flags) / len(flags), 4) if flags else None


def _delta(a, b):
    return None if a is None or b is None else round(a - b, 4)


def _run_one(base_url: str, token: str | None, question: str, mode: str) -> dict:
    body = json.dumps({"question": question, "mode": mode}).encode("utf-8")
    req = urllib.request.Request(
        base_url.rstrip("/") + "/api/chat/stream",
        data=body,
        headers={"Content-Type": "application/json",
                 **({"Authorization": f"Bearer {token}"} if token else {})},
        method="POST",
    )
    tools: list[str] = []
    parts: list[str] = []
    answer = ""
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=300) as resp:  # noqa: S310
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            try:
                ev = json.loads(line[5:].strip())
            except ValueError:
                continue
            if ev.get("type") == "tool_result" and ev.get("name"):
                tools.append(ev["name"])
            elif ev.get("type") == "token":
                parts.append(ev.get("delta") or "")
            elif ev.get("type") in ("done", "loop_done"):
                answer = ev.get("answer") or answer
    return {"tools_used": tools, "answer": answer or "".join(parts),
            "tokens": None, "elapsed_s": round(time.monotonic() - t0, 2)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="对已部署服务跑 chat/chem 对照")
    run.add_argument("--base-url", required=True)
    run.add_argument("--out", default="chem_eval_results.jsonl")
    run.add_argument("--token-env", default="FORMUNEX_EVAL_TOKEN")
    score = sub.add_parser("score", help="离线评分 results jsonl")
    score.add_argument("results")
    args = ap.parse_args()

    cases = load_cases()
    if args.cmd == "run":
        token = os.environ.get(args.token_env)
        with open(args.out, "w", encoding="utf-8") as fh:
            for case in cases:
                for mode in ("chat", "chem"):
                    r = _run_one(args.base_url, token, case["question"], mode)
                    fh.write(json.dumps(
                        {"id": case["id"], "mode": mode, **r},
                        ensure_ascii=False) + "\n")
                    fh.flush()
                    print(case["id"], mode, r["tools_used"], flush=True)
        print(f"wrote {args.out}")
        return 0

    results = [json.loads(line) for line in
               Path(args.results).read_text(encoding="utf-8").splitlines()
               if line.strip()]
    report = summarize(cases, results)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
