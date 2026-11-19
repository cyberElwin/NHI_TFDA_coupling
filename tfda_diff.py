"""新舊食藥署許可證資料的逐項差異比較。純 Python,不依賴 Streamlit。

舊 = 目前資料庫 pharma.db 的 tfda_license;新 = 剛上傳的 CSV(parse_tfda 解析)。
同一張許可證可能有多列(多個製造廠),所以每個欄位都先「依許可證合併」再比較。
"""
import io

import pandas as pd

from queries import MATCH_OK

KEY = "許可證字號"
SEP = "｜"
CONTENT = ["適應症", "用法用量"]                                   # 仿單內容
OTHER = ["中文品名", "英文品名", "劑型", "主成分略述", "申請商名稱", "製造商名稱", "製造廠國別", "藥品類別", "許可證種類"]
CONTROL = "管制藥品分類級別"
NEED = [KEY, "註銷狀態", "註銷日期", "註銷理由", "有效日期", CONTROL] + CONTENT + OTHER


def parse_tfda(data: bytes) -> pd.DataFrame:
    for enc in ("utf-8-sig", "cp950"):
        try:
            return pd.read_csv(io.StringIO(data.decode(enc)), dtype=str)
        except UnicodeDecodeError:
            continue
    raise ValueError("無法解碼食藥署檔")


def _agg_text(df, col):
    """每張許可證該欄位的所有不同值,排序後以 ｜ 串起來。"""
    s = df[[KEY, col]].dropna().copy()
    s[col] = s[col].str.strip()
    s = s[s[col] != ""].drop_duplicates().sort_values([KEY, col])
    return s.groupby(KEY)[col].agg(SEP.join)


def _first(df):
    return df.drop_duplicates(KEY).set_index(KEY)


def _nhi_impact(con, today):
    """每張許可證對應到幾個健保碼、其中幾個今天仍在給付中(依目前採用的串接規則)。"""
    sql = (f"WITH eff AS (SELECT code, price FROM nhi_price_hist WHERE valid_from <= '{today}' "
           f"AND (valid_to IS NULL OR valid_to >= '{today}')), "
           f"ok AS (SELECT code, license_no FROM nhi_tfda_match WHERE {MATCH_OK}) "
           f"SELECT ok.license_no AS lic, COUNT(*) AS n_codes, SUM(CASE WHEN e.price > 0 THEN 1 ELSE 0 END) AS n_paid "
           f"FROM ok LEFT JOIN eff e ON e.code = ok.code GROUP BY ok.license_no")
    try:
        return pd.read_sql(sql, con).set_index("lic")
    except Exception:
        return pd.DataFrame(columns=["n_codes", "n_paid"])


def diff_tfda(new, con, today):
    cols = ", ".join(NEED)
    old = pd.read_sql(f"SELECT {cols} FROM tfda_license", con)
    new = new[[c for c in NEED if c in new.columns]]
    impact = _nhi_impact(con, today)

    old_lic, new_lic = set(old[KEY]), set(new[KEY])
    added, removed, both = sorted(new_lic - old_lic), sorted(old_lic - new_lic), sorted(old_lic & new_lic)
    o1, n1 = _first(old), _first(new)

    def with_impact(df):
        df = df.copy()
        df["對應健保碼數"] = impact.n_codes.reindex(df[KEY]).fillna(0).astype(int).values
        df["其中給付中"] = impact.n_paid.reindex(df[KEY]).fillna(0).astype(int).values
        return df

    # 1. 新增許可證
    a = n1.reindex(added)
    a["製造商名稱"] = _agg_text(new, "製造商名稱").reindex(added)
    new_lic_df = a.reset_index()[[KEY, "中文品名", "英文品名", "劑型", "主成分略述", "申請商名稱", "製造商名稱", "製造廠國別", CONTROL, "有效日期"]]

    # 2. 消失的許可證(同時看它對應多少給付中的健保藥品)
    r = o1.reindex(removed).reset_index()[[KEY, "中文品名", "劑型", "主成分略述", "申請商名稱", "有效日期"]]
    removed_df = with_impact(r)

    # 3. 新出現的註銷狀態
    old_cancel, new_cancel = _agg_text(old, "註銷狀態"), _agg_text(new, "註銷狀態")
    nc = new_cancel[new_cancel.index.isin(new_lic) & (new_cancel.reindex(new_cancel.index) != old_cancel.reindex(new_cancel.index).fillna(""))]
    nc_rows = new[new[KEY].isin(nc.index) & new["註銷狀態"].notna()].drop_duplicates(KEY)
    cancel_df = with_impact(nc_rows[[KEY, "中文品名", "註銷狀態", "註銷日期", "註銷理由"]]) if len(nc) else \
        pd.DataFrame(columns=[KEY, "中文品名", "註銷狀態", "註銷日期", "註銷理由", "對應健保碼數", "其中給付中"])

    # 4. 有效日期變動
    od = old.groupby(KEY)["有效日期"].max().reindex(both)
    nd = new.groupby(KEY)["有效日期"].max().reindex(both)
    m = od.fillna("") != nd.fillna("")
    dates = pd.DataFrame({KEY: od.index[m], "中文品名": n1["中文品名"].reindex(od.index[m]).values,
                          "舊有效日期": od[m].values, "新有效日期": nd[m].values})
    dates["變動"] = ["延長" if (b or "") > (a or "") else "縮短" for a, b in zip(dates.舊有效日期, dates.新有效日期)]

    # 5. 欄位變動(管制級別、仿單內容、其他)
    def changes(fields):
        rows = []
        for col in fields:
            o = _agg_text(old, col).reindex(both).fillna("")
            n = _agg_text(new, col).reindex(both).fillna("")
            d = o != n
            rows.append(pd.DataFrame({KEY: o.index[d], "欄位": col, "舊值": o[d].values, "新值": n[d].values}))
        out = pd.concat(rows, ignore_index=True)
        out.insert(1, "中文品名", n1["中文品名"].reindex(out[KEY]).values)
        return out.sort_values([KEY, "欄位"]).reset_index(drop=True)

    control_df, content_df, other_df = changes([CONTROL]), changes(CONTENT), changes(OTHER)

    n_removed_paid = int((removed_df["其中給付中"] > 0).sum())
    n_cancel_paid = int((cancel_df["其中給付中"] > 0).sum()) if len(cancel_df) else 0
    sections = [
        ("新增許可證", new_lic_df, "新檔有、目前資料庫沒有的許可證。"),
        ("消失的許可證", removed_df, "目前資料庫有、新檔沒有的許可證(可能已註銷、到期或不再收錄)。「其中給付中」大於 0 的,表示仍有給付中的健保藥品對應到它,請確認。"),
        ("新出現的註銷狀態", cancel_df, "新檔中註銷狀態不是空白,而舊資料不是。"),
        ("管制級別變動", control_df, "管制藥品分類級別有變動。"),
        ("仿單內容變動(適應症、用法用量)", content_df, "適應症或用法用量的文字有變動。"),
        ("有效日期變動", dates, "同一張許可證的有效日期不同(展延或縮短)。"),
        ("其他欄位變動", other_df, "品名、劑型、主成分、申請商、製造商、國別等有變動。製造商欄位變動多半是增減了製造廠。"),
    ]
    flags = {"消失的許可證": n_removed_paid, "新出現的註銷狀態": n_cancel_paid}
    hint = []
    for t, d, _ in sections:
        if t in flags and flags[t]:
            hint.append(f"請檢查:{flags[t]} 張對應給付中的健保藥品")
        elif t == "管制級別變動" and len(d):
            hint.append("請檢查")
        else:
            hint.append("無" if not len(d) else "資訊")
    summary = pd.DataFrame({"項目": [t for t, _, _ in sections], "筆數": [len(d) for _, d, _ in sections], "提示": hint})
    return {"summary": summary, "sections": sections, "today": today}
