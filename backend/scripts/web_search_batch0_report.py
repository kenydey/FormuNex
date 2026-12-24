"""联网搜索批 0 离线汇总：读 chat_measurement 日志行，输出占比与基线。

用法：
    .venv/bin/python scripts/web_search_batch0_report.py app.log [more.log ...]
    .venv/bin/python scripts/web_search_batch0_report.py --questions questions.txt

--questions 模式：对历史问题清单（每行一问）做时效性规则分类占比，
用于批 0 先行估算（无在线日志时）。两种模式都只读、不改任何数据。

判读：时效性占比对照 SAG 决策门 >15%；unsupported 率均值为批 3
联网对照的引用诚实性基线（上升 >5 个百分点否决默认开启）。
规则分类有误差，正式结论须抽样人工校准后报区间。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.chat_measurement import classify_timeliness, summarize_records  # noqa: E402

_MARKER = "chat_measurement "


def parse_log_lines(lines) -> list[dict]:
    records = []
    for line in lines:
        idx = line.find(_MARKER)
        if idx < 0:
            continue
        try:
            records.append(json.loads(line[idx + len(_MARKER):].strip()))
        except (ValueError, TypeError):
            continue
    return records


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("logs", nargs="*", help="含 chat_measurement 日志行的文件")
    ap.add_argument("--questions", help="历史问题清单（每行一问）")
    args = ap.parse_args()

    if args.questions:
        questions = [q.strip() for q in Path(args.questions).read_text(encoding="utf-8").splitlines() if q.strip()]
        records = [{"timeliness": (c := classify_timeliness(q))["timeliness"],
                    "signals": c["signals"], "unsupported_rate": None} for q in questions]
    else:
        if not args.logs:
            ap.error("需要日志文件或 --questions")
        records = []
        for path in args.logs:
            records += parse_log_lines(Path(path).read_text(encoding="utf-8", errors="replace").splitlines())

    summary = summarize_records(records)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    ratio = summary["timeliness_ratio"]
    if ratio is not None:
        print(f"时效性占比 {ratio:.1%}（SAG 决策门 >15%：{'超线' if ratio > 0.15 else '未超线'}，"
              "规则分类口径，须抽样校准）")
    if summary["unsupported_rate_mean"] is not None:
        print(f"unsupported 率基线均值 {summary['unsupported_rate_mean']:.1%}"
              f"（{summary['unsupported_rate_turns']} 轮有 audit）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
