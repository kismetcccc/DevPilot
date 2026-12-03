from __future__ import annotations

import argparse
import json
from pathlib import Path

from evaluations.metrics import Redactor
from evaluations.reporting import Reporter


# 从已有脱敏 JSON 重新生成展示文件，不调用 API，也不修改原始断言和测量数据
def main() -> None:
    parser = argparse.ArgumentParser(description="重新渲染已有评测报告，不运行测试")
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    path = args.report.resolve()
    document = json.loads(path.read_text(encoding="utf-8"))
    Reporter(path.parent, document["metadata"], Redactor([])).save(document)
    print(path.parent / "report.md")


if __name__ == "__main__":
    main()
