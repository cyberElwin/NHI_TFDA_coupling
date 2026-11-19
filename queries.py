"""資料存取層:只做查詢,不含任何 UI。換成 SQL Server 時只需改 connect() 與少數語法。"""
import unicodedata
from datetime import date
from pathlib import Path
import sqlite3
import pandas as pd

# 串接採用規則:Level 1,或 Level 2 且品名完全相同(相似度 >= 0.9)。Level 3 一律不採用。
MATCH_OK = "(level = 1 OR (level = 2 AND s_name >= 0.9))"
ESC = " ESCAPE '\\'"


def nfkc(s):
    """全形轉半形並轉大寫,讓「５公絲」「mg」「MG」都能被搜尋到。"""
    return unicodedata.normalize("NFKC", s).upper() if isinstance(s, str) else ""


def connect(path):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, check_same_thread=False)
    con.create_function("nfkc", 1, nfkc, deterministic=True)
    return con


def _like(term):
    t = nfkc(term).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{t}%"


def _ctes(today):
    d = date.fromisoformat(today).isoformat()  # 驗證格式後才內嵌
    return (
        f"WITH eff AS (SELECT code, price, valid_from, valid_to FROM nhi_price_hist "
        f"WHERE valid_from <= '{d}' AND (valid_to IS NULL OR valid_to >= '{d}')), "
        f"ok AS (SELECT code, license_no, level FROM nhi_tfda_match WHERE {MATCH_OK}) "
    )


def data_date(con, today):
    r = con.execute("SELECT MAX(valid_from) FROM nhi_price_hist WHERE valid_from <= ?", (today,)).fetchone()
    return r[0]


def list_forms(con):
    return [r[0] for r in con.execute(
        "SELECT form FROM nhi_item WHERE form <> '' GROUP BY form ORDER BY COUNT(*) DESC")]


def price_status(valid_from, valid_to, today):
    if valid_from and valid_from > today:
        return "未來生效"
    if valid_to is None or (isinstance(valid_to, float)) or valid_to >= today:
        return "目前有效"
    return "已過期"


def search_items(con, today, f, history=False, page=1, page_size=10):
    """f: code, name, ingredient, forms[list], atc, mfr, pmin, pmax, matched_only"""
    if history:
        src = "FROM nhi_item i JOIN nhi_price_hist h ON h.code = i.code LEFT JOIN ok ON ok.code = i.code"
        price_col = "h.price"
        price_sel = "h.price AS price, h.valid_from AS price_from, h.valid_to AS price_to"
        where, params = [], []
        order = "ORDER BY i.code, h.valid_from DESC"
    else:
        src = "FROM nhi_item i JOIN eff e ON e.code = i.code LEFT JOIN ok ON ok.code = i.code"
        price_col = "e.price"
        price_sel = "e.price AS price, e.valid_from AS price_from, e.valid_to AS price_to"
        where, params = ["e.price > 0"], []  # 給付中 = 今天有效且支付價 > 0
        order = "ORDER BY i.code"

    code = (f.get("code") or "").strip()
    if code:
        where.append(f"nfkc(i.code) LIKE ?{ESC}"); params.append(_like(code))
    for term in (f.get("name") or "").split():
        where.append(f"nfkc(COALESCE(i.zh,'') || ' ' || COALESCE(i.eng,'')) LIKE ?{ESC}"); params.append(_like(term))
    for term in (f.get("ingredient") or "").split():
        where.append(f"nfkc(COALESCE(i.ingredient,'')) LIKE ?{ESC}"); params.append(_like(term))
    for term in (f.get("mfr") or "").split():
        where.append(f"nfkc(COALESCE(i.mfr,'')) LIKE ?{ESC}"); params.append(_like(term))
    forms = f.get("forms") or []
    if forms:
        where.append(f"i.form IN ({','.join('?' * len(forms))})"); params += list(forms)
    atc = (f.get("atc") or "").strip()
    if atc:
        where.append(f"UPPER(i.atc) LIKE ?{ESC}"); params.append(_like(atc)[1:])  # ATC 用前綴比對
    if f.get("pmin") is not None:
        where.append(f"{price_col} >= ?"); params.append(f["pmin"])
    if f.get("pmax") is not None:
        where.append(f"{price_col} <= ?"); params.append(f["pmax"])
    if f.get("matched_only"):
        where.append("ok.license_no IS NOT NULL")

    w = ("WHERE " + " AND ".join(where)) if where else ""
    cte = _ctes(today)
    total = con.execute(f"{cte} SELECT COUNT(*) {src} {w}", params).fetchone()[0]
    sql = (f"{cte} SELECT i.code, i.zh, i.eng, i.ingredient, i.strength, i.strength_unit, i.form, "
           f"i.mfr, i.atc, {price_sel}, ok.license_no, ok.level {src} {w} {order} LIMIT ? OFFSET ?")
    df = pd.read_sql(sql, con, params=params + [page_size, (page - 1) * page_size])
    if history:
        df["status"] = [price_status(a, b if isinstance(b, str) else None, today)
                        for a, b in zip(df.price_from, df.price_to)]
    return df, total


def item_detail(con, code):
    item = pd.read_sql("SELECT * FROM nhi_item WHERE code = ?", con, params=[code])
    hist = pd.read_sql("SELECT price, valid_from, valid_to FROM nhi_price_hist WHERE code = ? "
                       "ORDER BY valid_from DESC", con, params=[code])
    m = pd.read_sql(f"SELECT license_no, level, s_name, reason, n_candidates FROM nhi_tfda_match "
                    f"WHERE code = ? AND {MATCH_OK}", con, params=[code])
    tfda = pd.DataFrame()
    if len(m):
        tfda = pd.read_sql(
            "SELECT 許可證字號, 中文品名, 英文品名, 劑型, 主成分略述, 適應症, 用法用量, 申請商名稱, "
            "製造商名稱, 製造廠國別, 管制藥品分類級別, 有效日期, 異動日期 FROM tfda_license "
            "WHERE 許可證字號 = ?", con, params=[m.license_no.iloc[0]])
    return item, hist, m, tfda


def search_controlled(con, name="", levels=None, page=1, page_size=10):
    where, params = ["管制藥品分類級別 IS NOT NULL"], []
    for term in (name or "").split():
        where.append(f"nfkc(COALESCE(中文品名,'') || ' ' || COALESCE(英文品名,'') || ' ' || "
                     f"COALESCE(主成分略述,'')) LIKE ?{ESC}"); params.append(_like(term))
    if levels:
        where.append(f"管制藥品分類級別 IN ({','.join('?' * len(levels))})"); params += list(levels)
    w = "WHERE " + " AND ".join(where)
    total = con.execute(f"SELECT COUNT(*) FROM tfda_license {w}", params).fetchone()[0]
    df = pd.read_sql(f"SELECT 許可證字號, 中文品名, 英文品名, 主成分略述, 劑型, 管制藥品分類級別, "
                     f"申請商名稱, 製造商名稱, 有效日期 FROM tfda_license {w} ORDER BY 許可證字號 LIMIT ? OFFSET ?",
                     con, params=params + [page_size, (page - 1) * page_size])
    return df, total


def list_control_levels(con):
    return [r[0] for r in con.execute(
        "SELECT DISTINCT 管制藥品分類級別 FROM tfda_license WHERE 管制藥品分類級別 IS NOT NULL ORDER BY 1")]


# ── 對接結果查詢(供人工驗證自動比對)────────────────────────────────
MATCH_STATUS_LABEL = {
    "matched_L1": "高信心串接",
    "matched_L2": "中信心串接",
    "rejected_low_similarity": "品名相似度不足(已拒絕)",
    "rejected_type_mismatch": "字別不符(已拒絕)",
    "rejected_collision": "證號碰撞(已拒絕)",
    "unmatched": "未串接",
}


def match_summary(con):
    """各串接狀態的筆數,以及其中實際被查詢頁採用(MATCH_OK)的筆數。"""
    df = pd.read_sql(f"SELECT status, COUNT(*) AS n, SUM({MATCH_OK}) AS adopted "
                     f"FROM nhi_tfda_match GROUP BY status ORDER BY n DESC", con)
    df["adopted"] = df["adopted"].fillna(0).astype(int)
    return df


def _has_col(con, table, col):
    return col in {r[1] for r in con.execute(f"PRAGMA table_info({table})")}


def search_matches(con, f, page=1, page_size=25):
    """f: statuses[list], code, name, license, min_cand, ambiguous_only, excluded_only, type_mismatch_only
    excluded_only = 有候選證號、但沒被 MATCH_OK 採用(最需要人工複查)
    type_mismatch_only = 健保碼首字母與許可證字別對不上(舊資料庫沒有這個欄位時,結果為空)"""
    has_tc = _has_col(con, "nhi_tfda_match", "type_check")
    where, params = [], []
    statuses = f.get("statuses") or []
    if statuses:
        where.append(f"status IN ({','.join('?' * len(statuses))})"); params += list(statuses)
    code = (f.get("code") or "").strip()
    if code:
        where.append(f"nfkc(code) LIKE ?{ESC}"); params.append(_like(code))
    for term in (f.get("name") or "").split():
        where.append(f"nfkc(COALESCE(zh_nhi,'') || ' ' || COALESCE(zh_tfda,'')) LIKE ?{ESC}")
        params.append(_like(term))
    lic = (f.get("license") or "").strip()
    if lic:
        where.append(f"license_no LIKE ?{ESC}"); params.append(_like(lic))
    if f.get("min_cand"):
        where.append("n_candidates >= ?"); params.append(int(f["min_cand"]))
    if f.get("ambiguous_only"):
        where.append("ambiguous = 1")
    if f.get("excluded_only"):
        where.append(f"license_no IS NOT NULL AND NOT {MATCH_OK}")
    if f.get("type_mismatch_only"):
        where.append("type_check = 'mismatch'" if has_tc else "1 = 0")

    w = ("WHERE " + " AND ".join(where)) if where else ""
    total = con.execute(f"SELECT COUNT(*) FROM nhi_tfda_match {w}", params).fetchone()[0]
    sql = (f"SELECT code, zh_nhi, mfr_nhi, form_nhi, status, level, reason, n_candidates, ambiguous, "
           f"license_no, zh_tfda, mfr_tfda, form_tfda, s_name, m_mfr, m_form, "
           + ("letter, lic_type, type_check, " if has_tc else "SUBSTR(code, 1, 1) AS letter, NULL AS lic_type, NULL AS type_check, ")
           + f"CASE WHEN {MATCH_OK} THEN 1 ELSE 0 END AS adopted "
           f"FROM nhi_tfda_match {w} ORDER BY s_name IS NULL, s_name, code LIMIT ? OFFSET ?")
    df = pd.read_sql(sql, con, params=params + [page_size, (page - 1) * page_size])
    return df, total
