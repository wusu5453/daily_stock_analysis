# -*- coding: utf-8 -*-
"""打印最近一个已发布通达信盘后包的交易日（YYYY-MM-DD），供 workflow 自动取日期。

用法: python scripts/national/resolve_date.py [最多回看天数，默认 12]
"""
import datetime
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import asd_runtime as a  # noqa: E402


def main() -> None:
    max_back = int(sys.argv[1]) if len(sys.argv) > 1 else 12
    d = datetime.date.today()
    errs = []
    for _ in range(max_back):
        ymd = d.strftime("%Y%m%d")
        try:
            df = a.tdx_daily_package(ymd)
            if df is not None and len(df) > 0:
                print(d.strftime("%Y-%m-%d"))
                return
        except Exception as exc:  # noqa: BLE001
            errs.append(f"{ymd}:{type(exc).__name__}")
        d -= datetime.timedelta(days=1)
    print("no tdx daily package found within %d days: %s" % (max_back, "; ".join(errs[:5])), file=sys.stderr)
    raise SystemExit(1)


if __name__ == "__main__":
    main()
