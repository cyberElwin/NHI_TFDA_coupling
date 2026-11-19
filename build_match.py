#!/usr/bin/env python3
"""健保藥品品項檔 x 食藥署許可證檔 串接 (Level 1~3),並建立 SQLite 資料庫。

僅使用公開資料。串接結果為「候選對應」,非臨床決策依據。

命令列:
    python build_match.py --nhi data/NHI --tfda data/TFDA --out data/build_tmp
    (--nhi 可給資料夾或檔案;--tfda 同理,資料夾裡只能有一個 CSV)
程式裡呼叫:
    from build_match import build
    summary = build(nhi_paths, tfda_path, out_dir, make_reports=False)
"""
import argparse, hashlib, json, os, re, sqlite3, time, unicodedata, difflib
from datetime import datetime
from pathlib import Path
import pandas as pd

LINE_LEN = 1859
# (起, 迄) byte 位置,從 0 起算。標 [?] 者為依資料分布推測,尚未對照官方欄位說明。
F = dict(code=(17, 27), price=(28, 37), vfrom=(38, 45), vto=(46, 53),
         eng=(54, 175), ingredient=(236, 291), strength=(294, 305), strength_unit=(306, 316),
         form=(358, 376), mfr_short=(604, 624), flag_767=(767, 768),  # [?]
         zh=(771, 838), mfr=(1806, 1848), atc=(1849, 1856),
         flag_3_5=(3, 5), flag_14=(14, 15))                              # [?]

# 首字母定義:僅 X 由使用者確認,其餘待對照官方文件
CODE_CATEGORY = {"X": "project_import"}
EXACT_NAME = 0.9        # Level 2 品名相似度 >= 此值(品名完全相同)才採用

# 健保碼首字母 ↔ 許可證字別(使用者提供的對照表)。X 是專案進口(另外處理)。
# 前綴群:"衛" = 衛署 / 衛部(對照表只寫衛署,但資料顯示衛部證也對應同一個字母,故視為同類;此為依資料的推論),"內" = 內衛
LETTER_TYPE = {"A": ("衛", "藥製"), "B": ("衛", "藥輸"), "J": ("衛", "菌疫製"), "K": ("衛", "菌疫輸"),
               "N": ("內", "藥製"), "P": ("內", "藥輸"), "R": ("內", "菌疫製"), "S": ("內", "菌疫輸"),
               "V": ("衛", "罕藥輸"), "W": ("衛", "罕藥製"), "Y": ("衛", "罕菌疫輸"), "Z": ("衛", "罕菌疫製")}
KNOWN_KINDS = {kind for _, kind in LETTER_TYPE.values()}


def roc_to_iso(s):
    s = s.strip()
    if len(s) != 7 or not s.isdigit():
        return None
    return f"{int(s[:3]) + 1911:04d}-{s[3:5]}-{s[5:7]}"


def collect_files(paths, suffixes):
    """paths 可以是檔案或資料夾;資料夾會展開成裡面符合副檔名的檔案(不分大小寫)。"""
    out = []
    for p in ([paths] if isinstance(paths, (str, Path)) else paths):
        p = Path(p)
        if p.is_dir():
            out += sorted(f for f in p.iterdir() if f.is_file() and f.suffix.lower() in suffixes)
        elif p.is_file():
            out.append(p)
        else:
            raise FileNotFoundError(f"找不到:{p}")
    return out


def read_nhi(paths):
    rows, bad = [], 0
    for p in paths:
        with open(p, "rb") as f:
            for raw in f.read().split(b"\r\n"):
                if len(raw) != LINE_LEN:
                    continue
                try:
                    raw.decode("cp950")
                except UnicodeDecodeError:
                    bad += 1
                d = {k: raw[a:b].decode("cp950", "replace").strip() for k, (a, b) in F.items()}
                rows.append(d)
    df = pd.DataFrame(rows)
    df["valid_from"] = df.vfrom.map(roc_to_iso)
    df["valid_to"] = df.vto.map(lambda s: None if s == "9991231" else roc_to_iso(s))
    df["is_current"] = (df.vto == "9991231").astype(int)
    df["price"] = pd.to_numeric(df.price, errors="coerce")
    return df, bad


# ---------- 正規化 ----------
def nfkc(s):
    return unicodedata.normalize("NFKC", s if isinstance(s, str) else "").upper()


def norm_name(s):
    s = nfkc(s)
    s = re.sub(r"[\"'“”‘’\s\-－_./,，、()（）\[\]]", "", s)
    s = re.sub(r"\d+(\.\d+)?(毫克|公絲|MG|ML|毫升|公克|GM|G|微克|MCG)?(/\w+)?", "", s)  # 去劑量以免干擾
    return s


def norm_mfr(s):
    s = nfkc(s)
    s = re.sub(r"(股份)?有限公司|股份有限公司|CO\.?,?\s*LTD\.?|LIMITED|LTD\.?|INC\.?|GMBH|S\.?A\.?|B\.?V\.?|AG|(工廠|分公司|[一-龥]{1,3}廠)$", "", s)
    s = re.sub(r"[\s\-_.,()（）&']", "", s)
    return s


def mfr_match(a, b):
    a, b = norm_mfr(a), norm_mfr(b)
    if len(a) < 2 or len(b) < 2:
        return False
    k = min(len(a), len(b), 5)
    return a[:k] == b[:k] or a in b or b in a


def form_cat(s):
    s = nfkc(s)
    for key, cat in [("錠", "tab"), ("膠囊", "cap"), ("注射", "inj"), ("膏", "oint"), ("凝膠", "oint"),
                     ("栓", "supp"), ("貼", "patch"), ("眼", "eye"), ("糖漿", "liq"), ("懸", "liq"),
                     ("液", "liq"), ("粉", "pow"), ("顆粒", "pow"), ("吸入", "inh"), ("噴", "spray")]:
        if key in s:
            return cat
    return s or None


def sim(a, b):
    a, b = norm_name(a), norm_name(b)
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def serial5(lic):
    m = re.search(r"(\d+)號", lic or "")
    return m.group(1)[-5:].zfill(5) if m else None


def lic_kind(lic):
    """字別大類:製(國產)/輸(輸入)/陸輸/菌疫 等,僅作診斷與弱特徵。"""
    m = re.search(r"字第", lic or "")
    pre = lic.split("字第")[0] if m else ""
    return re.sub(r"^(內衛|衛署|衛部)", "", pre) or None


def parse_license(lic):
    """許可證字號 → (前綴群, 字別)。例如 衛署藥製字第002863號 → ("衛", "藥製")。解析不出來回傳 (None, None)。"""
    m = re.match(r"^(內衛|衛署|衛部)(.*?)字第", lic) if isinstance(lic, str) else None
    return (("內" if m.group(1) == "內衛" else "衛"), m.group(2)) if m else (None, None)


def license_type_label(lic):
    m = re.match(r"^(內衛|衛署|衛部)(.*?)字第", lic) if isinstance(lic, str) else None
    return m.group(1) + m.group(2) if m else None


def type_check(letter, lic):
    """健保碼首字母與許可證字別是否相符。
    ok 相符 / mismatch 不符 / unknown 對照表沒有涵蓋(首字母或字別不在表內)/ None 沒有證號可比"""
    if not isinstance(lic, str):
        return None
    rule = LETTER_TYPE.get(letter)
    if rule is None:
        return "unknown"
    grp, kind = parse_license(lic)
    if kind not in KNOWN_KINDS:
        return "unknown"
    return "ok" if (grp, kind) == rule else "mismatch"


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _grade(best, n_lic):
    """依最佳候選的佐證程度分級。回傳 (level, reason)。"""
    if best["m_mfr"] and best["m_form"]:
        return 1, "serial+mfr+form"
    if best["s_name"] >= 0.6 or best["m_mfr"]:
        why = "serial+name" if best["s_name"] >= 0.6 else "serial+mfr_only"
        if best["s_name"] >= 0.6 and best["m_mfr"]:
            why = "serial+name+mfr(form_mismatch)"
        return 2, why
    if n_lic == 1:
        return 3, "serial_unique_only"
    return 0, "serial_ambiguous_no_support"


def match_all(cur, t, progress=print):
    """對每個健保碼,依後 5 碼找食藥署候選證,再用廠商、劑型、品名分級。回傳串接結果表。"""
    by_serial = {k: g for k, g in t.groupby("serial5")}
    out, total = [], len(cur)
    for n, r in enumerate(cur.itertuples(index=False), 1):
        if n % 10000 == 0:
            progress(f"串接中 {n:,} / {total:,}")
        cands = by_serial.get(r.mid5)
        base = dict(code=r.code, zh_nhi=r.zh, mfr_nhi=r.mfr, form_nhi=r.form,
                    code_category=CODE_CATEGORY.get(r.code[0], "unknown"), letter=r.code[0])
        if r.code[0] == "X":  # 專案進口:無一般許可證,不做串接
            out.append({**base, "level": 0, "reason": "project_import_no_license", "license_no": None,
                        "n_candidates": 0, "n_compat": 0})
            continue
        if cands is None:
            out.append({**base, "level": 0, "reason": "no_serial_match", "license_no": None,
                        "n_candidates": 0, "n_compat": 0})
            continue
        n_lic = cands["許可證字號"].nunique()
        scored = []
        for c in cands.itertuples(index=False):
            c = c._asdict() if hasattr(c, "_asdict") else c
            zh_t, en_t = c["中文品名"], c["英文品名"]
            s_name = max(sim(r.zh, zh_t), sim(r.eng, en_t), sim(r.zh, en_t))
            m_mfr = mfr_match(r.mfr, c["製造商名稱"]) or mfr_match(r.mfr, c["申請商名稱"])
            m_form = form_cat(r.form) == form_cat(c["劑型"])
            scored.append(dict(license_no=c["許可證字號"], zh_tfda=zh_t, mfr_tfda=c["製造商名稱"],
                               form_tfda=c["劑型"], s_name=round(s_name, 3), m_mfr=m_mfr, m_form=m_form,
                               tc=type_check(r.code[0], c["許可證字號"])))
        # 以 (廠商, 劑型, 名稱相似度) 排序
        scored.sort(key=lambda x: (x["m_mfr"] + x["m_form"], x["s_name"]), reverse=True)
        # 主要對接條件:健保碼首字母對應的許可證字別相符 + 中間 5 碼相符。不符合的不是候選,不論廠商、劑型、品名多像。
        compat = [c for c in scored if c["tc"] == "ok"]
        if compat:
            best = compat[0]
            lvl, why = _grade(best, len(compat))        # 廠商、劑型、品名只用來決定信心等級
        else:
            best, lvl = scored[0], 0                    # 沒有合格候選:不對接。保留最像的那筆供稽核
            tcs = {c["tc"] for c in scored}
            why = ("letter_not_in_table" if r.code[0] not in LETTER_TYPE
                   else "type_mismatch" if "mismatch" in tcs else "type_not_in_table")
        best = {k: v for k, v in best.items() if k != "tc"}
        out.append({**base, "level": lvl, "reason": why, "n_candidates": n_lic, "n_compat": len(compat),
                    "lic_type": license_type_label(best["license_no"]),
                    "type_check": type_check(r.code[0], best["license_no"]), **best})

    m = pd.DataFrame(out)
    m["ambiguous"] = (m.n_compat > 1).astype(int)       # 合格候選(字別相符)有多張才算歧義
    # 採用規則:Level 1;或 Level 2 且品名完全相同。字別已在候選階段篩過,不符的不會有 Level。
    exact = m.s_name.fillna(0) >= EXACT_NAME
    ok2 = (m.level == 2) & exact
    m["usable"] = ((m.level == 1) | ok2).astype(int)
    m["status"] = "unmatched"
    m.loc[m.level == 1, "status"] = "matched_L1"
    m.loc[ok2, "status"] = "matched_L2"
    m.loc[(m.level == 2) & ~ok2, "status"] = "rejected_low_similarity"
    m.loc[m.level == 3, "status"] = "rejected_collision"
    m.loc[m.reason == "type_mismatch", "status"] = "rejected_type_mismatch"
    return m


def build(nhi_paths, tfda_path, out_dir, db_name="pharma.db", make_reports=True, progress=print):
    """讀入健保檔與食藥署檔,串接並寫成 SQLite。回傳統計摘要(dict)。
    資料庫寫在 out_dir/db_name;若已存在會先刪除,所以呼叫端應寫到暫存位置,確認後再替換正式資料庫。"""
    t0 = time.time()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    nhi_paths = collect_files(nhi_paths, {".txt"})
    tfda_files = collect_files(tfda_path, {".csv"})
    if not nhi_paths:
        raise FileNotFoundError("找不到健保檔(.txt)")
    if len(tfda_files) != 1:
        raise ValueError(f"食藥署檔必須剛好一個 CSV,目前找到 {len(tfda_files)} 個")
    tfda_file = tfda_files[0]

    progress(f"讀取健保檔 {len(nhi_paths)} 個 ...")
    nhi_all, bad = read_nhi(nhi_paths)
    cur = nhi_all[nhi_all.is_current == 1].drop_duplicates("code").copy()
    cur["mid5"] = cur.code.str[2:7]

    progress("讀取食藥署檔 ...")
    t = pd.read_csv(tfda_file, encoding="utf-8-sig", dtype=str)
    t["serial5"] = t["許可證字號"].map(serial5)
    t["kind"] = t["許可證字號"].map(lic_kind)

    m = match_all(cur, t, progress)

    progress("寫入資料庫 ...")
    db = out_dir / db_name
    if db.exists():
        db.unlink()
    con = sqlite3.connect(db)
    cur[["code", "eng", "zh", "form", "atc", "mfr", "ingredient", "strength", "strength_unit", "price",
         "valid_from", "flag_3_5", "flag_14", "flag_767"]].to_sql("nhi_item", con, index=False)
    nhi_all[["code", "price", "valid_from", "valid_to", "is_current"]].to_sql("nhi_price_hist", con, index=False)
    t.drop(columns=["serial5"]).rename(columns={"kind": "license_kind"}).to_sql("tfda_license", con, index=False)
    m.to_sql("nhi_tfda_match", con, index=False)
    con.execute("CREATE INDEX ix_m_code ON nhi_tfda_match(code)")
    con.execute("CREATE INDEX ix_m_lic ON nhi_tfda_match(license_no)")
    # 建庫紀錄:用了哪些檔案(含雜湊值),之後可判斷資料庫是否與目前使用中的檔案同步
    sources = [{"name": p.name, "size": p.stat().st_size, "sha256": _sha256(p)} for p in [*nhi_paths, tfda_file]]
    con.execute("CREATE TABLE build_meta (key TEXT PRIMARY KEY, value TEXT)")
    con.executemany("INSERT INTO build_meta VALUES (?, ?)", [
        ("built_at", datetime.now().isoformat(timespec="seconds")),
        ("nhi_files", json.dumps(sources[:-1], ensure_ascii=False)),
        ("tfda_file", json.dumps(sources[-1], ensure_ascii=False)),
    ])
    con.commit()
    con.close()

    lv = m.level.value_counts().sort_index()
    summary = {
        "db": str(db), "seconds": round(time.time() - t0, 1), "nhi_rows": len(nhi_all), "nhi_codes": len(cur),
        "tfda_rows": len(t), "tfda_licenses": int(t["許可證字號"].nunique()), "undecodable_rows": bad,
        "levels": {int(k): int(v) for k, v in lv.items()}, "usable": int(m.usable.sum()),
        "status": {k: int(v) for k, v in m.status.value_counts().items()},
        "type_check": {str(k): int(v) for k, v in m.type_check.fillna("無證號").value_counts().items()},
    }
    if make_reports:
        _write_reports(out_dir, m, nhi_all, t, cur, bad)
    progress(f"完成,用時 {summary['seconds']} 秒")
    return summary


def _tbl(df):
    try:
        return df.to_markdown()
    except ImportError:          # 沒裝 tabulate 時退而求其次
        return df.to_string()


def _write_reports(out_dir, m, nhi_all, t, cur, bad):
    m.to_csv(out_dir / "match_result.csv", index=False, encoding="utf-8-sig")
    # 人工稽核抽樣表:每級 30 筆。已存在就不覆蓋,避免蓋掉已經標註的結果。
    audit = out_dir / "audit_sample.csv"
    if not audit.exists():
        s = pd.concat([g.sample(min(30, len(g)), random_state=42) for _, g in m.groupby("level")])
        s["human_label(correct/wrong/unsure)"] = ""
        s.to_csv(audit, index=False, encoding="utf-8-sig")

    n = len(m)
    lv = m.level.value_counts().sort_index()
    mm = m.assign(c1=m.code.str[0])
    ct = pd.crosstab(mm.c1, mm.level)
    ct["total"] = ct.sum(axis=1)
    ct["matched%(L1-3)"] = ((ct.total - ct.get(0, 0)) / ct.total * 100).round(1)
    top = ct.sort_values("total", ascending=False).head(8)
    rs = m.groupby(["level", "reason"]).size().rename("n").reset_index()
    matched_lic = m[m.usable == 1].license_no.nunique()
    tfda_lic = t["許可證字號"].nunique()
    rep = f"""# 健保 x 食藥署 串接報告

資料量:健保 **{n:,}** 個藥品代碼(原始 {len(nhi_all):,} 列含歷史價格);食藥署 {len(t):,} 列、{tfda_lic:,} 張不重複許可證。
健保檔 Big5 無法嚴格解碼的列數:{bad}(以 replace 處理,需人工留意)。

## 串接規則
- **主要對接條件(必要)**:健保碼首字母所對應的許可證字別(A=衛署藥製、B=衛署藥輸、N=內衛藥製 …)相符,**並且**許可證字號流水號後 5 碼 = 健保碼第 3~7 碼。不符合的不是候選,不論品名多像。
  對照表沒涵蓋的首字母(C、H)與許可證字別(藥陸輸、成製、成輸)無法對接。
- 在合格候選中,用廠商、劑型、品名決定信心等級:
  - **Level 1**:製造商/申請商相符 + 劑型類別相符(採用)
  - **Level 2**:品名相似度 >= 0.6 或 廠商相符,但不滿足 Level 1。**只採用品名完全相同者**(相似度 >= {EXACT_NAME})
  - **Level 3(不採用)**:合格候選僅 1 張,但廠商、劑型、品名皆不支持
  - **Level 0**:沒有合格候選、X 開頭專案進口,或合格候選有多張卻無佐證
- **Level 0**:找不到、有多張候選證號卻無佐證,或為 X 開頭專案進口(不串接)

## 結果
| Level | 筆數 | 比例 |
|---|---|---|
""" + "\n".join(f"| {k} | {v:,} | {v/n*100:.1f}% |" for k, v in lv.items()) + f"""

採用(usable=1)的串接:{int(m.usable.sum()):,} 筆,對應不重複許可證 {matched_lic:,} 張。

### 依健保碼首字母
{_tbl(top)}

### 字別檢查(沒有合格候選的,顯示的是「最像的那筆」的字別)
{_tbl(pd.crosstab(m.level, m.type_check.fillna("無證號")))}

### 各 Level 的判定原因
{_tbl(rs.set_index(['level','reason']))}

## 已知限制
- 廠商比對僅為字串啟發式(去除公司別後比前 5 字),輸入藥常因原廠/代工廠不同而誤判為不相符。
- 劑型以關鍵字粗分類(錠/膠囊/注射…),糖衣錠與膜衣錠視為同類。
- 首字母(A/B/N/K/X)與第 8~10 碼意義、flag_3_5 / flag_14 / flag_767 欄位意義尚未對照官方文件。
- **各 Level 的正確率尚未驗證**,請用 audit_sample.csv 人工標註後再計算。
"""
    (out_dir / "match_report.md").write_text(rep, encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--nhi", nargs="+", required=True, help="健保檔或其所在資料夾")
    ap.add_argument("--tfda", required=True, help="食藥署 CSV 或其所在資料夾")
    ap.add_argument("--out", required=True, help="輸出資料夾")
    ap.add_argument("--no-reports", action="store_true", help="只建資料庫,不產生報告與稽核抽樣表")
    a = ap.parse_args()
    s = build(a.nhi, a.tfda, a.out, make_reports=not a.no_reports)
    print(json.dumps(s, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
