"""上傳檔案檢查。純 Python,不依賴 Streamlit,可單獨測試。

用法:
    from checks import check_nhi, check_tfda
    result = check_nhi(open("all1_11511_1.TXT", "rb").read())
    print(result.ok, result.errors, result.warnings, result.stats)
"""
import io
import re
from dataclasses import dataclass, field
from datetime import date

import pandas as pd

# ---------- 健保檔:固定寬度、Big5、每列 1,859 bytes ----------
NHI_LINE_LEN = 1859
NHI_ENCODING = "cp950"
SPAN_PRICE = (28, 37)
SPAN_FROM = (38, 45)
SPAN_TO = (46, 53)
SPAN_CODE = (17, 27)
OPEN_END = "9991231"                       # 迄日 = 無期限
CODE_RE = re.compile(r"^[A-Z0-9]{10}$")

# ---------- 食藥署檔:CSV ----------
TFDA_REQUIRED = ["許可證字號", "註銷狀態", "有效日期", "中文品名", "英文品名", "適應症", "劑型",
                 "管制藥品分類級別", "主成分略述", "申請商名稱", "製造商名稱", "製造廠國別",
                 "用法用量", "異動日期"]
LICENSE_RE = re.compile(r"字第[A-Z]?\d+號$")      # 少數字號數字前有英文字母(如 R00033)


@dataclass
class CheckResult:
    ok: bool = True
    errors: list = field(default_factory=list)      # 有任何一項就不該匯入
    warnings: list = field(default_factory=list)    # 可以匯入,但要讓人知道
    stats: dict = field(default_factory=dict)       # 筆數、日期範圍等,給畫面顯示
    extra: dict = field(default_factory=dict)       # 給後續檢查用的資料(如藥品代碼集合),不顯示

    def error(self, msg):
        self.ok = False
        self.errors.append(msg)

    def warn(self, msg):
        self.warnings.append(msg)


def _roc_valid(s):
    """民國年 yyymmdd(7 碼)是否為合理日期。"""
    if len(s) != 7 or not s.isdigit():
        return False
    y, m, d = int(s[:3]) + 1911, int(s[3:5]), int(s[5:7])
    try:
        date(y, m, d)
        return True
    except ValueError:
        return False


def _roc_iso(s):
    return f"{int(s[:3]) + 1911:04d}-{s[3:5]}-{s[5:7]}"


def check_nhi(data: bytes) -> CheckResult:
    """檢查一個健保檔(all1_*.TXT)。"""
    r = CheckResult()
    if not data:
        r.error("檔案是空的。")
        return r

    lines = data.split(b"\r\n")
    if lines and lines[-1] == b"":
        lines.pop()                                  # 檔尾的換行不算一筆資料
    r.stats["總列數"] = len(lines)

    # 1. 每列長度必須是 1,859 bytes
    bad_len = [i for i, ln in enumerate(lines, 1) if len(ln) != NHI_LINE_LEN]
    if len(bad_len) == len(lines):
        r.error(f"所有列的長度都不是 {NHI_LINE_LEN} bytes,這可能不是健保藥品品項檔,或格式已改版。")
        return r                                     # 後面的欄位位置都不可信,直接結束
    if bad_len:
        r.error(f"有 {len(bad_len):,} 列長度不是 {NHI_LINE_LEN} bytes,第一筆在第 {bad_len[0]:,} 列。"
                "檔案可能被截斷或編輯過。")
    good = [ln for ln in lines if len(ln) == NHI_LINE_LEN]

    # 2. 編碼:允許少量無法解碼(實際資料就有),但要提醒
    undecodable = 0
    for ln in good:
        try:
            ln.decode(NHI_ENCODING)
        except UnicodeDecodeError:
            undecodable += 1
    if undecodable:
        r.warn(f"有 {undecodable:,} 列含 Big5 無法解碼的字元,匯入時會以替代字元處理。")

    # 3. 藥品代碼、日期、價格
    codes, bad_code, bad_date, bad_price, no_price = set(), 0, 0, 0, 0
    froms, n_open, n_future = [], 0, 0
    today_iso = date.today().isoformat()
    for ln in good:
        code = ln[SPAN_CODE[0]:SPAN_CODE[1]].decode("ascii", "replace").strip()
        if CODE_RE.match(code):
            codes.add(code)
        else:
            bad_code += 1
        d_from = ln[SPAN_FROM[0]:SPAN_FROM[1]].decode("ascii", "replace").strip()
        d_to = ln[SPAN_TO[0]:SPAN_TO[1]].decode("ascii", "replace").strip()
        if _roc_valid(d_from) and (d_to == OPEN_END or _roc_valid(d_to)):
            iso = _roc_iso(d_from)
            froms.append(iso)
            n_future += iso > today_iso
            n_open += d_to == OPEN_END
        else:
            bad_date += 1
        price = ln[SPAN_PRICE[0]:SPAN_PRICE[1]].decode("ascii", "replace").strip()
        if price == "-":                             # 資料中以「-」表示沒有價格,屬正常
            no_price += 1
        else:
            try:
                float(price)
            except ValueError:
                bad_price += 1

    if bad_code:
        r.error(f"有 {bad_code:,} 列的藥品代碼不是 10 碼英數字。")
    if bad_date:
        r.error(f"有 {bad_date:,} 列的有效起迄日不是合理的民國年日期。")
    if bad_price:
        r.error(f"有 {bad_price:,} 列的支付價不是數字。")

    past = [d for d in froms if d <= today_iso]
    data_date = max(past) if past else None          # 今天以前最新的生效日,即「健保資料日期」
    r.extra["codes"] = codes
    r.extra["data_date"] = data_date
    r.stats.update({
        "有效列數": len(good),
        "不重複藥品代碼": len(codes),
        "支付價為「-」的列數": no_price,
        "迄日為無期限的列數": n_open,
        "生效日在今天之後的列數": n_future,
        "最早生效日": min(froms) if froms else None,
        "最晚生效日": max(froms) if froms else None,
        "資料日期(最新已生效日)": data_date,
    })
    return r


def check_nhi_combined(results: dict) -> CheckResult:
    """合併檢查多個健保檔。results 是 {檔名: check_nhi 的結果}。"""
    r = CheckResult()
    if len(results) < 2:
        r.warn("只上傳了 1 個健保檔。完整資料通常分成上下兩個檔(_1、_2),請確認是否漏傳。")
    bad = [n for n, x in results.items() if not x.ok]
    if bad:
        r.error("下列檔案未通過個別檢查,無法合併:" + "、".join(bad))
        return r

    names = list(results)
    sets = [results[n].extra["codes"] for n in names]
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            a, b = sets[i], sets[j]
            if a == b:
                r.error(f"{names[i]} 與 {names[j]} 的藥品代碼完全相同,可能重複上傳了同一個檔案。")
            else:
                ratio = len(a & b) / min(len(a), len(b))
                if ratio > 0.05:
                    r.warn(f"{names[i]} 與 {names[j]} 有 {ratio:.0%} 的藥品代碼重複,"
                           "兩個檔案可能不是同一份資料切成的上下兩半。")

    dates = {results[n].extra["data_date"] for n in names} - {None}
    if len(dates) > 1:
        r.warn("各檔案的資料日期不同:" + "、".join(sorted(dates)) + "。可能來自不同月份的下載。")

    union = set().union(*sets)
    total_rows = sum(results[n].stats["有效列數"] for n in names)
    r.extra.update({"codes": union, "rows": total_rows, "data_date": max(dates) if dates else None})
    r.stats.update({
        "檔案數": len(names),
        "合計列數": f"{total_rows:,}",
        "合計不重複藥品代碼": f"{len(union):,}",
        "跨檔重複的藥品代碼": f"{sum(len(x) for x in sets) - len(union):,}",
        "資料日期": r.extra["data_date"],
    })
    return r


def compare_with_db(new: CheckResult, con) -> CheckResult:
    """把合併後的新檔,和目前資料庫(pharma.db)比較,看有沒有異常減少或日期倒退。"""
    r = CheckResult()
    try:
        old_rows = con.execute("SELECT COUNT(*) FROM nhi_price_hist").fetchone()[0]
        old_codes = con.execute("SELECT COUNT(DISTINCT code) FROM nhi_price_hist").fetchone()[0]
        old_date = con.execute("SELECT MAX(valid_from) FROM nhi_price_hist WHERE valid_from <= ?",
                               (date.today().isoformat(),)).fetchone()[0]
    except Exception as e:
        r.warn(f"讀不到目前資料庫,無法比較:{e}")
        return r

    new_rows, new_codes, new_date = new.extra["rows"], len(new.extra["codes"]), new.extra["data_date"]
    if new_rows < old_rows * 0.95:
        r.warn(f"新檔列數({new_rows:,})比目前資料庫({old_rows:,})少了 {1 - new_rows / old_rows:.1%},"
               "歷史資料是累積的,列數大幅減少可能表示檔案不完整。")
    if new_codes < old_codes * 0.95:
        r.warn(f"新檔藥品代碼({new_codes:,})比目前資料庫({old_codes:,})少了 {1 - new_codes / old_codes:.1%}。")
    if new_date and old_date:
        if new_date < old_date:
            r.warn(f"新檔的資料日期({new_date})比目前資料庫({old_date})還舊。")
        elif new_date == old_date:
            r.warn(f"新檔的資料日期與目前資料庫相同({old_date}),可能是重複匯入。")
    r.stats.update({
        "目前資料庫列數": f"{old_rows:,}", "新檔列數": f"{new_rows:,}",
        "目前資料庫藥品代碼": f"{old_codes:,}", "新檔藥品代碼": f"{new_codes:,}",
        "目前資料日期": old_date, "新檔資料日期": new_date,
    })
    return r


def check_tfda(data: bytes) -> CheckResult:
    """檢查食藥署許可證檔(CSV)。"""
    r = CheckResult()
    if not data:
        r.error("檔案是空的。")
        return r

    # 1. 編碼:先試 UTF-8(含 BOM),不行再試 Big5
    for enc in ("utf-8-sig", "cp950"):
        try:
            text = data.decode(enc)
            if enc != "utf-8-sig":
                r.warn("檔案不是 UTF-8,改以 Big5 讀取,請確認中文沒有變成亂碼。")
            break
        except UnicodeDecodeError:
            continue
    else:
        r.error("無法以 UTF-8 或 Big5 解碼,檔案可能不是文字檔。")
        return r

    # 2. 能否讀成表格、欄位是否齊全
    try:
        df = pd.read_csv(io.StringIO(text), dtype=str)
    except Exception as e:
        r.error(f"無法讀成 CSV:{e}")
        return r
    missing = [c for c in TFDA_REQUIRED if c not in df.columns]
    if missing:
        r.error("缺少必要欄位:" + "、".join(missing))
        return r
    if df.empty:
        r.error("沒有任何資料列。")
        return r

    # 3. 許可證字號
    lic = df["許可證字號"].fillna("")
    n_blank = int((lic.str.strip() == "").sum())
    n_badfmt = int((~lic.str.contains(LICENSE_RE) & (lic.str.strip() != "")).sum())
    if n_blank:
        r.error(f"有 {n_blank:,} 列沒有許可證字號。")
    if n_badfmt:
        r.error(f"有 {n_badfmt:,} 列的許可證字號格式不是「…字第 數字 號」,無法取出後 5 碼。")

    # 4. 日期、註銷
    exp = pd.to_datetime(df["有效日期"], format="%Y/%m/%d", errors="coerce")
    n_bad_exp = int(exp.isna().sum())
    if n_bad_exp:
        r.warn(f"有 {n_bad_exp:,} 列的有效日期無法解析。")
    n_expired = int((exp < pd.Timestamp(date.today())).sum())
    if n_expired:
        r.warn(f"有 {n_expired:,} 列的有效日期已早於今天。")
    n_cancel = int(df["註銷狀態"].notna().sum())
    if n_cancel:
        r.warn(f"有 {n_cancel:,} 列有註銷狀態。串接規則是依「只含有效證」設計,請確認是否要納入。")

    n_letter = int(lic.str.contains(r"字第[A-Z]").sum())
    chg = pd.to_datetime(df["異動日期"], format="%Y/%m/%d", errors="coerce")
    r.extra.update({"rows": len(df), "licenses": int(lic.nunique()),
                    "change_date": None if chg.isna().all() else chg.max().strftime("%Y-%m-%d")})
    r.stats.update({
        "資料列數": len(df),
        "不重複許可證": int(lic.nunique()),
        "字號含英文字母的列數": n_letter,
        "管制藥品列數": int(df["管制藥品分類級別"].notna().sum()),
        "用法用量缺值比例": f"{df['用法用量'].isna().mean():.1%}",
        "最新異動日期": None if chg.isna().all() else chg.max().strftime("%Y-%m-%d"),
    })
    return r


def compare_tfda_with_db(new: CheckResult, con) -> CheckResult:
    """把新的食藥署檔,和目前資料庫(pharma.db)比較總量與日期。"""
    r = CheckResult()
    try:
        old_rows, old_lic, old_chg = con.execute(
            "SELECT COUNT(*), COUNT(DISTINCT 許可證字號), MAX(異動日期) FROM tfda_license").fetchone()
    except Exception as e:
        r.warn(f"讀不到目前資料庫,無法比較:{e}")
        return r
    old_date = old_chg.replace("/", "-") if old_chg else None
    n_rows, n_lic, n_date = new.extra["rows"], new.extra["licenses"], new.extra["change_date"]
    if n_rows < old_rows * 0.95:
        r.warn(f"新檔列數({n_rows:,})比目前資料庫({old_rows:,})少了 {1 - n_rows / old_rows:.1%},檔案可能不完整。")
    if n_lic < old_lic * 0.95:
        r.warn(f"新檔許可證數({n_lic:,})比目前資料庫({old_lic:,})少了 {1 - n_lic / old_lic:.1%}。")
    if n_date and old_date:
        if n_date < old_date:
            r.warn(f"新檔的最新異動日期({n_date})比目前資料庫({old_date})還舊。")
        elif n_date == old_date:
            r.warn(f"新檔的最新異動日期與目前資料庫相同({old_date}),可能是重複匯入。")
    r.stats.update({
        "目前資料庫列數": f"{old_rows:,}", "新檔列數": f"{n_rows:,}",
        "目前資料庫許可證數": f"{old_lic:,}", "新檔許可證數": f"{n_lic:,}",
        "目前最新異動日期": old_date, "新檔最新異動日期": n_date,
    })
    return r
