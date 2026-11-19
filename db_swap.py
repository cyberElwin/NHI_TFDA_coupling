"""資料庫版本管理與安全切換。純 Python,不依賴 Streamlit,可單獨測試。

為什麼不直接「用新檔蓋掉 pharma.db」:
    網頁開著時,Streamlit 的資料庫連線一直握著 pharma.db。在 Windows 上,被開著的檔案不能被替換或刪除,
    直接覆蓋會出現 PermissionError。所以改成「版本化」:
        data/db/pharma_20261117_153000.db   每次重建產生一個新檔,舊的原封不動保留
        data/db/current.json                記錄「現在用哪一個」(只是一個小文字檔,隨時可以換)
    切換 = 改 current.json;還原 = 改回上一版。從頭到尾不需要替換或刪除正在使用的資料庫檔。
"""
import argparse
import json
import os
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

from checks import CheckResult
from queries import MATCH_OK

DB_DIR = Path(__file__).parent / "data" / "db"
POINTER = "current.json"
REQUIRED = ["nhi_item", "nhi_price_hist", "tfda_license", "nhi_tfda_match", "build_meta"]
MAX_DROP = 0.05            # 新資料庫的主要表,比目前使用中的少超過 5% 就擋下
MAX_USABLE_SHIFT = 0.10    # 「串接採用比例」變動超過 10 個百分點就提醒


def _open_ro(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


def _stats(path):
    con = _open_ro(path)
    try:
        s = {"integrity": con.execute("PRAGMA integrity_check").fetchone()[0]}
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        s["tables"] = tables
        for t in REQUIRED:
            if t in tables and t != "build_meta":
                s[t] = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        if "nhi_tfda_match" in tables:
            s["usable"] = con.execute("SELECT COALESCE(SUM(usable), 0) FROM nhi_tfda_match").fetchone()[0]
            try:   # 查詢頁用 MATCH_OK 決定採用誰,必須和建庫時寫入的 usable 一致
                s["match_ok"] = con.execute(f"SELECT COUNT(*) FROM nhi_tfda_match WHERE {MATCH_OK}").fetchone()[0]
            except sqlite3.OperationalError:
                s["match_ok"] = None
        if "build_meta" in tables:
            s["meta"] = dict(con.execute("SELECT key, value FROM build_meta").fetchall())
        return s
    finally:
        con.close()                      # 一定要關,否則 Windows 之後無法移動這個檔案


def validate_new_db(new_path, live_path=None):
    """檢查新建好的資料庫能不能切換過去。回傳 CheckResult(errors 有東西就不該切換)。"""
    r = CheckResult()
    p = Path(new_path)
    if not p.is_file():
        r.error(f"找不到新資料庫:{p}")
        return r
    try:
        new = _stats(p)
    except sqlite3.DatabaseError as e:
        r.error(f"不是有效的 SQLite 資料庫:{e}")
        return r

    if new["integrity"] != "ok":
        r.error(f"資料庫完整性檢查未通過:{new['integrity']}")
    missing = [t for t in REQUIRED if t not in new["tables"]]
    if missing:
        r.error("缺少資料表:" + "、".join(missing))
        return r
    for t in ("nhi_item", "nhi_price_hist", "tfda_license", "nhi_tfda_match"):
        if new[t] == 0:
            r.error(f"資料表 {t} 是空的。")
    if new["nhi_tfda_match"] != new["nhi_item"]:
        r.error(f"串接結果筆數({new['nhi_tfda_match']:,})與健保品項數({new['nhi_item']:,})不一致。")
    if new["usable"] == 0:
        r.error("沒有任何採用的串接結果(usable 全是 0),串接可能整個失敗。")
    if new.get("match_ok") is not None and new["match_ok"] != new["usable"]:
        r.error(f"採用規則不一致:建庫寫入的 usable 共 {new['usable']:,} 筆,但查詢頁的 MATCH_OK 條件會採用 {new['match_ok']:,} 筆。"
                "請讓 build_match.py 與 queries.py 的規則一致。")

    r.stats.update({"健保品項": f"{new['nhi_item']:,}", "價格歷史列": f"{new['nhi_price_hist']:,}",
                    "食藥署列數": f"{new['tfda_license']:,}", "採用的串接": f"{new['usable']:,}",
                    "建庫時間": new["meta"].get("built_at")})

    if live_path and Path(live_path).is_file() and not r.errors:
        try:
            old = _stats(live_path)
        except sqlite3.DatabaseError:
            r.warn("目前使用中的資料庫無法讀取,略過與它的比較。")
        else:
            for t, label in (("nhi_item", "健保品項"), ("nhi_price_hist", "價格歷史列"), ("tfda_license", "食藥署列數")):
                if old.get(t) and new[t] < old[t] * (1 - MAX_DROP):
                    r.error(f"{label}({new[t]:,})比目前使用中的({old[t]:,})少了 {1 - new[t] / old[t]:.1%},請確認來源檔案是否完整。")
            if old.get("nhi_item") and new["nhi_item"]:
                shift = new["usable"] / new["nhi_item"] - old["usable"] / old["nhi_item"]
                if abs(shift) > MAX_USABLE_SHIFT:
                    r.warn(f"串接採用比例變動 {shift:+.1%}(目前 {old['usable'] / old['nhi_item']:.1%} → "
                           f"新 {new['usable'] / new['nhi_item']:.1%}),請確認串接規則或檔案格式沒有改變。")
            r.stats["目前使用中的建庫時間"] = old["meta"].get("built_at") if "meta" in old else None
    return r


# ---------- 版本與指標檔 ----------
def _read_pointer(base):
    p = Path(base) / POINTER
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {"current": None, "history": []}


def _write_pointer(base, data):
    base = Path(base)
    tmp = base / (POINTER + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, base / POINTER)       # 一次換掉這個小文字檔,不會留下寫到一半的內容


def current_db_path(base=DB_DIR, override=None, fallback=None):
    """目前該用哪個資料庫檔。順序:手動指定 → 版本指標檔 → 備用路徑(舊的 pharma.db)。"""
    if override:
        return str(override)
    cur = _read_pointer(base).get("current")
    if cur and (Path(base) / cur).is_file():
        return str(Path(base) / cur)
    return str(fallback) if fallback else None


def list_versions(base=DB_DIR):
    base = Path(base)
    cur = _read_pointer(base).get("current")
    out = []
    for p in sorted(base.glob("pharma_*.db"), reverse=True):
        try:
            built = _stats(p)["meta"].get("built_at")
        except sqlite3.DatabaseError:
            built = None
        out.append({"檔名": p.name, "建庫時間": built, "大小(MB)": round(p.stat().st_size / 1024 / 1024, 1),
                    "使用中": "是" if p.name == cur else ""})
    return out


def activate(new_path, base=DB_DIR, live_path=None, keep=5):
    """驗證 → 把新資料庫移進版本資料夾 → 切換指標。驗證沒過會丟 ValueError,什麼都不會動。"""
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    pointer = _read_pointer(base)
    live = live_path or current_db_path(base)
    check = validate_new_db(new_path, live)
    if not check.ok:
        raise ValueError("新資料庫未通過檢查:" + ";".join(check.errors))

    built = _stats(new_path)["meta"].get("built_at") or datetime.now().isoformat(timespec="seconds")
    name = f"pharma_{datetime.fromisoformat(built).strftime('%Y%m%d_%H%M%S')}.db"
    dest = base / name
    k = 2
    while dest.exists():
        dest = base / f"{dest.stem.split('_v')[0]}_v{k}.db"
        k += 1
    shutil.move(str(new_path), str(dest))        # 新檔沒有任何程式連著,可以安全移動

    pointer["history"] = [h for h in pointer.get("history", []) if h["file"] != dest.name]
    if pointer.get("current"):
        pointer["history"].append({"file": pointer["current"], "replaced_at": datetime.now().isoformat(timespec="seconds")})
    pointer["current"] = dest.name
    _write_pointer(base, pointer)
    removed = prune(base, keep)
    return {"activated": dest.name, "previous": pointer["history"][-1]["file"] if pointer["history"] else None,
            "pruned": removed, "warnings": check.warnings}


def rollback(base=DB_DIR):
    """還原成上一版(上一版檔案還在才行)。"""
    base = Path(base)
    pointer = _read_pointer(base)
    hist = pointer.get("history", [])
    while hist and not (base / hist[-1]["file"]).is_file():
        hist.pop()
    if not hist:
        raise ValueError("沒有可還原的上一版。")
    prev = hist.pop()["file"]
    pointer["history"], pointer["current"] = hist, prev
    _write_pointer(base, pointer)
    return prev


def prune(base=DB_DIR, keep=5):
    """只保留最新 keep 個版本,更舊的刪除。使用中的版本永遠不刪。"""
    base = Path(base)
    cur = _read_pointer(base).get("current")
    files = sorted(base.glob("pharma_*.db"), reverse=True)
    removed = []
    for p in files[keep:]:
        if p.name != cur:
            p.unlink()
            removed.append(p.name)
    return removed


def main():
    ap = argparse.ArgumentParser(description="資料庫版本管理")
    ap.add_argument("--base", default=str(DB_DIR), help="版本資料夾(預設 data/db)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("activate", help="驗證並切換到新建好的資料庫")
    a.add_argument("db")
    a.add_argument("--live", help="目前使用中的資料庫(比較用,例如舊的 pharma.db)")
    c = sub.add_parser("check", help="只驗證,不切換")
    c.add_argument("db")
    c.add_argument("--live")
    sub.add_parser("list", help="列出所有版本")
    sub.add_parser("rollback", help="還原成上一版")
    args = ap.parse_args()

    if args.cmd == "list":
        for v in list_versions(args.base):
            print(v)
    elif args.cmd == "rollback":
        print("已還原為", rollback(args.base))
    else:
        live = getattr(args, "live", None) or current_db_path(args.base)
        if args.cmd == "check":
            res = validate_new_db(args.db, live)
            print("通過" if res.ok else "不通過")
            for k, v in res.stats.items():
                print(f"  {k}: {v}")
            for e in res.errors:
                print("  [錯誤]", e)
            for w in res.warnings:
                print("  [提醒]", w)
        else:
            print(json.dumps(activate(args.db, args.base, getattr(args, "live", None)), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
