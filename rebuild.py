"""資料庫重建。純 Python,不依賴 Streamlit,可單獨測試。

流程:
    preflight()      重新檢查「目前使用中」的健保檔與食藥署檔
    build()          呼叫 build_match.py,把新資料庫建在暫存資料夾(不動正在使用的資料庫)
    validate()       新舊資料庫比較,有嚴重問題就不讓切換

切換資料庫由 db_swap.activate() 負責(版本化,不覆蓋正在使用的檔案)。
資料夾(在 app.py 旁邊的 data/ 之下):
    data/.rebuild/         暫存的新資料庫與串接報告
    data/last_build.json   上次重建用了哪些資料檔
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import storage
from checks import CheckResult, check_nhi, check_nhi_combined, check_tfda
from queries import MATCH_OK

BUILD_SCRIPT = Path(__file__).parent / "build_match.py"
STAGE_NAME, LAST_BUILD = ".rebuild", "last_build.json"
TABLES = ["nhi_item", "nhi_price_hist", "nhi_tfda_match", "tfda_license"]
TIMEOUT_SEC = 3600
SHRINK_WARN = 0.95          # 筆數比舊庫少超過 5% 就提醒


@dataclass
class BuildResult:
    ok: bool = False
    db: Path = None
    seconds: float = 0.0
    report: str = ""
    error: str = ""


def db_path_of(con):
    """從已開啟的連線取得 pharma.db 的實際路徑。"""
    for _, name, path in con.execute("PRAGMA database_list"):
        if name == "main" and path:
            return Path(path)
    raise RuntimeError("無法取得資料庫路徑")


# ───────────── 輸入檔 ─────────────

def input_files(base=storage.DATA_DIR):
    """(健保檔路徑清單, 食藥署檔路徑或 None, 問題清單)。只認副檔名正確的檔案。"""
    nhi = [p for p in storage.current_files("NHI", base) if p.suffix.lower() == ".txt"]
    tfda = [p for p in storage.current_files("TFDA", base) if p.suffix.lower() == ".csv"]
    problems = []
    if not nhi:
        problems.append("「目前使用中」沒有健保檔(.TXT),請先到「健保資料庫維護」上傳並儲存。")
    if not tfda:
        problems.append("「目前使用中」沒有食藥署檔(.csv),請先到「食藥署資料庫維護」上傳並儲存。")
    if len(tfda) > 1:
        problems.append("食藥署使用中的檔案超過 1 個,無法判斷要用哪一個。")
    if not BUILD_SCRIPT.exists():
        problems.append(f"找不到建庫腳本:{BUILD_SCRIPT}")
    return nhi, (tfda[0] if len(tfda) == 1 else None), problems


def inputs_signature(nhi, tfda):
    """目前使用中資料檔的指紋(檔名、大小、sha256),用來判斷資料庫是不是用這批檔案建的。"""
    sig = [("NHI", p.name, p.stat().st_size, storage._file_digest(p)) for p in sorted(nhi)]
    if tfda:
        sig.append(("TFDA", tfda.name, tfda.stat().st_size, storage._file_digest(tfda)))
    return [list(x) for x in sig]


def read_last_build(base=storage.DATA_DIR):
    p = Path(base) / LAST_BUILD
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return None
    return None


def _write_last_build(base, sig, backup):
    p = Path(base) / LAST_BUILD
    rec = {"built_at": datetime.now().isoformat(timespec="seconds"), "inputs": sig,
           "backup": str(backup) if backup else None}
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


# ───────────── 步驟 1:檢查 → 建置 → 驗證 ─────────────

def preflight(nhi, tfda):
    """重新檢查實際在磁碟上的檔案(不是只相信上傳當時的檢查)。回傳 {名稱: CheckResult}。"""
    out = {}
    per_file = {}
    for p in nhi:
        per_file[p.name] = check_nhi(p.read_bytes())
        out[p.name] = per_file[p.name]
    out["健保檔合併檢查"] = check_nhi_combined(per_file)
    out[tfda.name] = check_tfda(tfda.read_bytes())
    return out


def build(nhi, tfda, base=storage.DATA_DIR):
    """用 build_match.py 在暫存資料夾建新資料庫。不會動到正式的 pharma.db。"""
    stage = Path(base) / STAGE_NAME
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    cmd = [sys.executable, str(BUILD_SCRIPT), "--nhi", *map(str, nhi), "--tfda", str(tfda), "--out", str(stage)]
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    t0 = datetime.now()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           env=env, timeout=TIMEOUT_SEC)
    except subprocess.TimeoutExpired:
        return BuildResult(error=f"建置超過 {TIMEOUT_SEC // 60} 分鐘仍未完成,已中止。")
    secs = (datetime.now() - t0).total_seconds()
    if p.returncode != 0:
        tail = "\n".join((p.stderr or p.stdout or "").strip().splitlines()[-15:])
        hint = "\n\n缺少 tabulate 套件,請執行:pip install tabulate" if "tabulate" in tail else ""
        return BuildResult(seconds=secs, error=f"build_match.py 失敗(代碼 {p.returncode}):\n{tail}{hint}")
    db = stage / "pharma.db"
    if not db.exists():
        return BuildResult(seconds=secs, error="build_match.py 執行完畢,但沒有產生 pharma.db。")
    rpt = stage / "match_report.md"
    return BuildResult(ok=True, db=db, seconds=secs,
                       report=rpt.read_text(encoding="utf-8") if rpt.exists() else "")


def _cols(con, table):
    return [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]


def _counts(con):
    """各表筆數,以及被查詢頁面實際採用的串接筆數。"""
    c = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES}
    c["adopted"] = con.execute(f"SELECT COUNT(*) FROM nhi_tfda_match WHERE {MATCH_OK}").fetchone()[0]
    c["licenses"] = con.execute("SELECT COUNT(DISTINCT 許可證字號) FROM tfda_license").fetchone()[0]
    c["date"] = con.execute("SELECT MAX(valid_from) FROM nhi_price_hist WHERE valid_from <= ?",
                            (datetime.now().date().isoformat(),)).fetchone()[0]
    return c


def validate(new_db, old_db):
    """新舊資料庫比較。errors 會擋住替換;warnings 只提醒。"""
    r = CheckResult()
    try:
        new = sqlite3.connect(f"file:{Path(new_db).resolve().as_posix()}?mode=ro", uri=True)
    except sqlite3.Error as e:
        r.error(f"新資料庫無法開啟:{e}")
        return r
    old = None
    try:
        if new.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            r.error("新資料庫的完整性檢查(quick_check)未通過。")
            return r
        have = {x[0] for x in new.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        missing = [t for t in TABLES if t not in have]
        if missing:
            r.error("新資料庫缺少資料表:" + "、".join(missing))
            return r
        try:
            old = sqlite3.connect(f"file:{Path(old_db).resolve().as_posix()}?mode=ro", uri=True)
            old_tables = {x[0] for x in old.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        except sqlite3.Error as e:
            old, old_tables = None, set()
            r.warn(f"讀不到目前的資料庫,無法比較:{e}")

        if old is not None:                               # 先比欄位:查詢頁面依賴的欄位不能少
            for t in TABLES:
                if t not in old_tables:
                    continue
                lost = set(_cols(old, t)) - set(_cols(new, t))
                added = set(_cols(new, t)) - set(_cols(old, t))
                if lost:
                    r.error(f"{t} 少了欄位:" + "、".join(sorted(lost)) + "(查詢頁面可能因此出錯)")
                if added:
                    r.warn(f"{t} 多了欄位:" + "、".join(sorted(added)))
            if r.errors:
                return r

        nc = _counts(new)
        for t in TABLES:
            if nc[t] == 0:
                r.error(f"新資料庫的 {t} 是空的。")
        if nc["nhi_tfda_match"] != nc["nhi_item"]:
            r.error(f"串接表筆數({nc['nhi_tfda_match']:,})與健保品項數({nc['nhi_item']:,})不一致。")
        if old is None or not set(TABLES) <= old_tables:
            r.stats.update({t: f"{nc[t]:,}" for t in TABLES})
            return r
        oc = _counts(old)

        for t, label in [("nhi_item", "健保品項"), ("nhi_price_hist", "價格歷程列數"), ("tfda_license", "食藥署許可證列數")]:
            if oc[t] and nc[t] < oc[t] * SHRINK_WARN:
                r.warn(f"{label}({nc[t]:,})比目前資料庫({oc[t]:,})少了 {1 - nc[t] / oc[t]:.1%}。")
        if oc["adopted"] and nc["adopted"] < oc["adopted"] * SHRINK_WARN:
            r.warn(f"被採用的串接({nc['adopted']:,})比目前({oc['adopted']:,})少了 {1 - nc['adopted'] / oc['adopted']:.1%}。")
        if nc["date"] and oc["date"] and nc["date"] < oc["date"]:
            r.warn(f"新資料庫的健保資料日期({nc['date']})比目前({oc['date']})還舊。")
        same = all(nc[k] == oc[k] for k in [*TABLES, "adopted"]) and nc["date"] == oc["date"]
        if same:
            r.warn("新資料庫的各表筆數、資料日期都與目前相同,重建後可能沒有任何變化。")
        r.extra["same_counts"] = same
        r.stats.update({
            "健保品項(舊 → 新)": f"{oc['nhi_item']:,} → {nc['nhi_item']:,}",
            "價格歷程列數(舊 → 新)": f"{oc['nhi_price_hist']:,} → {nc['nhi_price_hist']:,}",
            "食藥署許可證列數(舊 → 新)": f"{oc['tfda_license']:,} → {nc['tfda_license']:,}",
            "被採用的串接(舊 → 新)": f"{oc['adopted']:,} → {nc['adopted']:,}",
            "健保資料日期(舊 → 新)": f"{oc['date']} → {nc['date']}",
        })
        return r
    except sqlite3.Error as e:
        r.error(f"檢查新資料庫時發生錯誤:{e}")
        return r
    finally:
        new.close()
        if old is not None:
            old.close()
