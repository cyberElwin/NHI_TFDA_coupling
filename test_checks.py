"""手動測試檢查函式。用法: python test_checks.py 健保檔1 [健保檔2 ...] 食藥署檔.csv"""
import sys
from checks import check_nhi, check_tfda


def show(name, res):
    print(f"\n=== {name} ===")
    print("通過" if res.ok else "不通過")
    for k, v in res.stats.items():
        print(f"  {k}: {v}")
    for e in res.errors:
        print("  [錯誤]", e)
    for w in res.warnings:
        print("  [提醒]", w)


for path in sys.argv[1:]:
    data = open(path, "rb").read()
    show(path, check_tfda(data) if path.lower().endswith(".csv") else check_nhi(data))
