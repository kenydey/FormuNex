"""P2: 清理历史孤儿表格 sidecar。

背景：F-3 之前 sidecar 按 content sha256 落键，之后统一按 SourceDocument
UUID 落键。旧 sha256 键的文件没有任何读者会打开（load_tables(doc.id)
只读 UUID 键），属于孤儿。

用法（仓库根）：
    .venv/bin/python backend/scripts/cleanup_orphan_sidecars.py        # 只列出
    .venv/bin/python backend/scripts/cleanup_orphan_sidecars.py --delete  # 删除（需输入 YES 确认）

孤儿判定：data/source_tables/<stem>.json 的 stem 在 source_documents 表中
无对应行（旧 sha256 键，以及 UUID 键但行已删除，两者读者都打不开）。

删除护栏（审计 13 F-02）：
  - --delete 必须输入 YES 二次确认（或显式 --yes）；
  - DB 中 source_documents 为空集时拒绝删除——指错库/空库会把全部
    sidecar 判成孤儿。确属空库清理时加 --allow-empty-db。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

# backend/（含 app 包），不是仓库根：从任意 cwd 运行都能 import app。
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# v7: 默认改为脚本相对路径的 backend/data/source_tables（后端实际写入位置），
# 此前 ./data/source_tables 从仓库根运行时是错的目录。
TABLES_DIR = Path(
    os.environ.get("FORMUNEX_TABLES_DIR")
    or str(Path(__file__).resolve().parents[1] / "data" / "source_tables")
)


def _is_uuidish(stem: str) -> bool:
    import re

    return bool(re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", stem))


def main() -> int:
    ap = argparse.ArgumentParser(description="列出/删除孤儿表格 sidecar")
    ap.add_argument("--delete", action="store_true", help="实际删除（默认只列出）")
    ap.add_argument("--yes", action="store_true", help="跳过 YES 输入确认（脚本化调用；空集护栏仍生效）")
    ap.add_argument("--allow-empty-db", action="store_true",
                    help="DB 中无 source_documents 时仍允许删除（默认拒绝，防指错库删全部）")
    ap.add_argument("--db", default=None, help="SQLite 路径（默认 backend/data/formunex.db）")
    args = ap.parse_args()

    if not TABLES_DIR.is_dir():
        print(f"no tables dir: {TABLES_DIR}")
        return 0

    # 风险8 修正：--db 之前被接受但从未使用。default_session_factory 优先读
    # FORMUNEX_DB_URL，在建 factory 之前注入即可接线。
    if args.db:
        os.environ["FORMUNEX_DB_URL"] = f"sqlite:///{args.db}"

    from app.db.database import default_session_factory
    from app.db.models import SourceDocument

    factory = default_session_factory()
    with factory() as session:
        known = {r[0] for r in session.query(SourceDocument.id).all()}

    orphans: list[Path] = []
    for path in sorted(TABLES_DIR.glob("*.json")):
        stem = path.stem
        if stem in known:
            continue
        # UUID 键但行已删：同样算孤儿（行不在了，读者打不开）。
        orphans.append(path)

    legacy = [p for p in orphans if not _is_uuidish(p.stem)]
    print(f"tables dir: {TABLES_DIR}")
    print(f"DB 中 source_documents: {len(known)} 行")
    print(f"sidecar 总数: {len(list(TABLES_DIR.glob('*.json')))}, 孤儿: {len(orphans)}（旧 sha256 键: {len(legacy)}）")
    for p in orphans:
        print(("DEL " if args.delete else "orphan ") + p.name)
    if not args.delete or not orphans:
        return 0
    if not known and not args.allow_empty_db:
        print("拒绝删除：DB 中 source_documents 为空集，全部 sidecar 都会被判孤儿——"
              "多半是指错了库（--db / FORMUNEX_DB_URL）。确属空库清理请加 --allow-empty-db。")
        return 2
    if not args.yes:
        confirm = input(f"DELETE {len(orphans)} orphan sidecars from {TABLES_DIR}? type YES: ")
        if confirm.strip() != "YES":
            print("aborted.")
            return 1
    for p in orphans:
        p.unlink(missing_ok=True)
    print(f"已删除 {len(orphans)} 个孤儿 sidecar")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
