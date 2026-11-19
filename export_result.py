#!/usr/bin/env python3
"""從 pharma.db 匯出各 Level 的藥品清單成 Excel。

只做「匯出」,不重新比對;Level 完全來自 build_match.py 產生的 nhi_tfda_match 表。
用法:
    python export_result.py --db pharma.db --out level_drugs.xlsx
    python export_result.py --db pharma.db --out level_drugs.xlsx --date 2026-11-16
需要: pandas, openpyxl
"""
import argparse
import sqlite3
from datetime import date

import pandas as pd
from openpyxl import load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

FONT = "Arial"
LEVELS = [1, 2, 3, 0]                      # 分頁順序
SHEET = {1: "Level1", 2: "Level2", 3: "Level3", 0: "Level0"}
DESC = {1: "後5碼 + 廠商 + 劑型都相符(採用)",
        2: "後5碼 + 品名相似或廠商相符;僅品名完全相同者採用",
        3: "後5碼僅一張候選證,無任何佐證(疑似撞號,不採用)",
        0: "找不到、候選多張無佐證,或 X 開頭專案進口(不串接)"}

# build_match.py 的判定原因代碼 -> 中文
REASON = {"serial+mfr+form": "後5碼+廠商+劑型相符",
          "serial+name": "後5碼+品名相似(廠商不符)",
          "serial+mfr_only": "後5碼+廠商相符(品名不似)",
          "serial+name+mfr(form_mismatch)": "後5碼+品名+廠商相符(劑型不符)",
          "serial_unique_only": "僅後5碼唯一候選(無佐證)",
          "serial_ambiguous_no_support": "多張候選證且無佐證",
          "no_serial_match": "食藥署無此後5碼",
          "project_import_no_license": "X開頭專案進口(不串接)",
          "type_mismatch": "字別不符(首字母對應的字別與證號不同)",
          "type_not_in_table": "許可證字別不在首字母對照表",
          "letter_not_in_table": "健保碼首字母不在對照表"}

# 資料庫欄位 -> Excel 表頭(順序即欄位順序)
COLS = {"code": "健保碼", "zh": "中文品名", "eng": "英文品名", "ingredient": "成分", "strength": "含量",
        "form": "劑型", "mfr": "廠牌", "atc": "ATC", "price": "今日支付價", "status": "給付狀態",
        "adopt": "採用與否", "reason": "判定原因", "license_no": "許可證字號", "letter": "健保碼首字母", "lic_type": "許可證字別",
        "type_check": "字別檢查", "zh_tfda": "食藥署中文品名",
        "mfr_tfda": "食藥署製造商", "s_name": "品名相似度", "n_candidates": "同後5碼候選證數"}
WIDTHS = [13, 30, 34, 24, 12, 11, 24, 10, 11, 20, 22, 28, 22, 10, 12, 12, 30, 24, 10, 12]
COL_PRICE = list(COLS).index("price")       # 數字格式用
COL_SIM = list(COLS).index("s_name")
COL_STATUS = get_column_letter(list(COLS).index("status") + 1)  # 說明頁 COUNTIF 用

EXACT_NAME = 0.9   # Level 2 品名相似度 >= 此值視為「品名完全相同」才採用


def load(db, today):
    """讀出每個健保碼的串接結果與「today 當天有效」的支付價。"""
    date.fromisoformat(today)  # 驗證格式,因為會內嵌進 SQL
    sql = f"""
    WITH eff AS (SELECT code, price FROM nhi_price_hist
                 WHERE valid_from <= '{today}' AND (valid_to IS NULL OR valid_to >= '{today}'))
    SELECT m.level, i.code, i.zh, i.eng, i.ingredient,
           TRIM(COALESCE(i.strength,'') || ' ' || COALESCE(i.strength_unit,'')) AS strength,
           i.form, i.mfr, i.atc, e.price, m.reason, m.license_no, m.zh_tfda, m.mfr_tfda,
           m.s_name, m.n_candidates, m.letter, m.lic_type, m.type_check
    FROM nhi_tfda_match m
    JOIN nhi_item i ON i.code = m.code
    LEFT JOIN eff e ON e.code = m.code
    ORDER BY m.level, i.code"""
    con = sqlite3.connect(db)
    try:
        has_tc = "type_check" in {r[1] for r in con.execute("PRAGMA table_info(nhi_tfda_match)")}
        if not has_tc:   # 舊資料庫沒有字別檢查欄位
            sql = sql.replace("m.letter, m.lic_type, m.type_check",
                              "SUBSTR(m.code, 1, 1) AS letter, NULL AS lic_type, NULL AS type_check")
        df = pd.read_sql(sql, con)
    finally:
        con.close()

    # 給付中 = 當天有效且支付價 > 0 (價格 0 為推論的停止給付,非官方定義)
    df["status"] = df.price.map(lambda p: "給付中" if pd.notna(p) and p > 0 else "價格0(推測停止給付)")
    df["reason"] = df.reason.map(REASON).fillna(df.reason)
    mism = df.type_check == "mismatch"
    df["type_check"] = df.type_check.map({"ok": "相符", "mismatch": "不符", "unknown": "對照表未涵蓋"}).fillna("—")
    df["adopt"] = ""
    df.loc[df.level == 1, "adopt"] = "採用"
    df.loc[(df.level == 2) & (df.s_name >= EXACT_NAME), "adopt"] = "採用"
    df.loc[(df.level == 2) & (df.s_name < EXACT_NAME), "adopt"] = "不採用(品名不完全相同)"
    df.loc[df.level == 3, "adopt"] = "不採用(疑似撞號)"
    df.loc[df.level == 0, "adopt"] = "不串接"
    df.loc[(df.level == 0) & mism, "adopt"] = "不採用(字別不符)"
    return df


def write_sheets(df, out):
    with pd.ExcelWriter(out, engine="openpyxl") as xw:
        pd.DataFrame().to_excel(xw, sheet_name="說明")   # 先佔位,稍後填內容
        for lv in LEVELS:
            d = df[df.level == lv][list(COLS)].rename(columns=COLS)
            d.to_excel(xw, sheet_name=SHEET[lv], index=False)


def style_workbook(out, today):
    wb = load_workbook(out)
    hdr_fill = PatternFill("solid", fgColor="1F4E78")
    thin = Side(style="thin", color="BFBFBF")

    for lv in LEVELS:
        ws = wb[SHEET[lv]]
        for c in ws[1]:
            c.font = Font(name=FONT, bold=True, color="FFFFFF")
            c.fill = hdr_fill
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        for row in ws.iter_rows(min_row=2):
            for c in row:
                c.font = Font(name=FONT, size=10)
            row[COL_PRICE].number_format = "#,##0.00"
            row[COL_SIM].number_format = "0.00"
        for i, w in enumerate(WIDTHS, 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        ws.freeze_panes = "C2"
        ws.auto_filter.ref = ws.dimensions
        ws.row_dimensions[1].height = 30

    # 說明頁:藥品數、佔比、給付中數量都用公式,從各分頁計算
    s = wb["說明"]
    s.delete_rows(1, s.max_row)
    s["A1"] = "各 Level 藥品清單"
    s["A1"].font = Font(name=FONT, size=14, bold=True)
    s["A2"] = f"資料基準:健保檔;支付價以 {today} 有效的期間計算。僅供學習研究,非臨床決策工具。"
    s["A2"].font = Font(name=FONT, size=10, italic=True)

    for j, h in enumerate(["Level", "說明", "分頁", "藥品數", "佔比", "其中給付中"], 1):
        c = s.cell(row=4, column=j, value=h)
        c.font = Font(name=FONT, bold=True, color="FFFFFF")
        c.fill = hdr_fill
        c.alignment = Alignment(horizontal="center")

    first = 5
    last = first + len(LEVELS) - 1
    total = last + 1
    for r, lv in enumerate(LEVELS, start=first):
        sh = SHEET[lv]
        s.cell(row=r, column=1, value=lv)
        s.cell(row=r, column=2, value=DESC[lv])
        s.cell(row=r, column=3, value=sh)
        s.cell(row=r, column=4, value=f"=COUNTA({sh}!A:A)-1")
        s.cell(row=r, column=5, value=f"=D{r}/$D${total}")
        s.cell(row=r, column=6, value=f'=COUNTIF({sh}!{COL_STATUS}:{COL_STATUS},"給付中")')
    s.cell(row=total, column=1, value="合計")
    for col in "DEF":
        s[f"{col}{total}"] = f"=SUM({col}{first}:{col}{last})"
    for r in range(first, total + 1):
        for c in range(1, 7):
            cell = s.cell(row=r, column=c)
            cell.font = Font(name=FONT, size=10, bold=(r == total))
            cell.border = Border(top=thin, bottom=thin, left=thin, right=thin)
        s.cell(row=r, column=4).number_format = "#,##0"
        s.cell(row=r, column=5).number_format = "0.0%"
        s.cell(row=r, column=6).number_format = "#,##0"

    notes = ["備註:",
             "1. 藥品數基準為健保檔全部藥品代碼,含已停止給付的品項,所以 Level 0 偏高。",
             "2. 「給付中」= 當天有效的支付價列且支付價大於 0。價格 0 推測為停止給付,依資料歷程推論,"
             "非官方定義,請以健保署官方查詢為準。",
             f"3. Level 2 的「採用與否」欄:品名相似度 >= {EXACT_NAME}(品名完全相同)且字別沒有不符才採用。",
             "4. 串接為自動比對(廠商、劑型、品名皆為字串啟發式),各 Level 的正確率尚未人工驗證。",
             "5. Level 3 與 Level 0 的食藥署欄位只是比對時的最佳候選,Level 3 已判定多為誤配,請勿當作對應結果。",
             "6. 對接的必要條件:健保碼首字母所對應的許可證字別相符,且後 5 碼相符;不符的不是候選,不論品名多像。"
             "Level 0 裡「字別不符」的,食藥署欄位是最像的那一筆,僅供稽核。對照表沒涵蓋的首字母或字別(C、H、藥陸輸、成製、成輸)無法對接。"]
    for k, t in enumerate(notes):
        s.cell(row=total + 2 + k, column=1, value=t).font = Font(name=FONT, size=10, bold=(k == 0))
    for col, w in zip("ABCDEF", [10, 58, 10, 12, 10, 14]):
        s.column_dimensions[col].width = w

    wb.move_sheet("說明", offset=-wb.index(wb["說明"]))
    wb.save(out)


def main():
    ap = argparse.ArgumentParser(description="匯出各 Level 藥品清單 (Excel)")
    ap.add_argument("--db", default="pharma.db", help="build_match.py 產生的 SQLite 資料庫")
    ap.add_argument("--out", default="level_drugs.xlsx", help="輸出的 Excel 檔")
    ap.add_argument("--date", default=date.today().isoformat(), help="計算支付價的基準日 YYYY-MM-DD,預設今天")
    a = ap.parse_args()

    df = load(a.db, a.date)
    write_sheets(df, a.out)
    style_workbook(a.out, a.date)
    print(f"完成:{a.out}(支付價基準日 {a.date})")
    print(df.level.value_counts().sort_index().to_string())


if __name__ == "__main__":
    main()
