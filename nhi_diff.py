"""新舊健保資料的逐項差異比較。純 Python,不依賴 Streamlit。

比較對象:
    舊 = 目前資料庫 pharma.db(nhi_price_hist、nhi_item)
    新 = 剛上傳的健保檔(用 parse_nhi 解析成表格)

用法:
    new = parse_nhi([bytes1, bytes2])
    result = diff_nhi(new, con, "2026-11-16")
    result["summary"]          # 各類差異的筆數
    result["sections"]         # [(標題, DataFrame, 說明), ...]
"""
import numpy as np
import pandas as pd

from checks import NHI_ENCODING, NHI_LINE_LEN, _roc_iso, _roc_valid

# 欄位位置(byte,從 0 起算),與 build_match.py 相同
SPANS = dict(code=(17, 27), price=(28, 37), vfrom=(38, 45), vto=(46, 53), eng=(54, 175),
             ingredient=(236, 291), form=(358, 376), zh=(771, 838), mfr=(1806, 1848), atc=(1849, 1856))
OPEN_END = "9991231"
FAR = "9999-12-31"

S_PAID, S_ZERO, S_NONE, S_FUTURE, S_ENDED = "給付中", "價格0(推測停止給付)", "無價格(-)", "尚未生效", "已無有效價格列"
FIELD_LABEL = {"zh": "中文品名", "eng": "英文品名", "form": "劑型", "ingredient": "成分", "mfr": "廠牌", "atc": "ATC"}


def parse_nhi(datas):
    """把健保檔(可多個)解析成表格。每列一筆價格紀錄。"""
    rows = []
    for data in datas:
        for ln in data.split(b"\r\n"):
            if len(ln) == NHI_LINE_LEN:
                rows.append(tuple(ln[a:b].decode(NHI_ENCODING, "replace").strip() for a, b in SPANS.values()))
    df = pd.DataFrame(rows, columns=list(SPANS))
    df["price"] = pd.to_numeric(df.price, errors="coerce")           # 「-」會變成空值
    df["valid_from"] = df.vfrom.map(lambda s: _roc_iso(s) if _roc_valid(s) else None)
    df["valid_to"] = df.vto.map(lambda s: None if s == OPEN_END else (_roc_iso(s) if _roc_valid(s) else None))
    return df.drop(columns=["vfrom", "vto"])


def _status(p):
    if pd.isna(p):
        return S_NONE
    return S_PAID if p > 0 else S_ZERO


def _effective(hist, today):
    """每個藥品代碼「今天有效」的那一列(價格、給付狀態)。"""
    to = hist.valid_to.fillna(FAR)
    e = hist[(hist.valid_from <= today) & (to >= today)]
    e = e.sort_values("valid_from").drop_duplicates("code", keep="last").set_index("code")[["price"]]
    e["status"] = e.price.map(_status)
    return e


def _status_of(eff, hist, today, codes):
    """指定藥品代碼的給付狀態。今天沒有有效價格列時,區分「尚未生效」與「已無有效價格列」。"""
    s = eff.status.reindex(codes)
    miss = list(s[s.isna()].index)
    if miss:
        first = hist[hist.code.isin(miss)].groupby("code").valid_from.min()
        s.loc[miss] = [S_FUTURE if first.get(c, "") > today else S_ENDED for c in miss]
    return s


def _current_rows(df):
    """每個藥品代碼最新一列(迄日為無期限),當作品項主檔。"""
    return df[df.valid_to.isna()].sort_values("valid_from").drop_duplicates("code", keep="last").set_index("code")


def diff_nhi(new, con, today):
    old_hist = pd.read_sql("SELECT code, price, valid_from, valid_to FROM nhi_price_hist", con)
    old_item = pd.read_sql("SELECT code, zh, eng, form, ingredient, mfr, atc FROM nhi_item", con).set_index("code")
    new_hist = new[["code", "price", "valid_from", "valid_to"]]
    new_item = _current_rows(new)

    old_eff, new_eff = _effective(old_hist, today), _effective(new_hist, today)
    old_codes, new_codes = set(old_hist.code), set(new_hist.code)
    added, removed = sorted(new_codes - old_codes), sorted(old_codes - new_codes)
    both = sorted(old_codes & new_codes)

    def info(item, code_index):
        return item.reindex(code_index)

    # 1. 新增藥品
    n = info(new_item, added)
    n["price"] = new_eff.price.reindex(added)
    n["status"] = _status_of(new_eff, new_hist, today, added)
    new_items = n.reset_index()[["code", "zh", "eng", "form", "mfr", "atc", "price", "status"]]
    new_items.columns = ["健保碼", "中文品名", "英文品名", "劑型", "廠牌", "ATC", "今日價格", "給付狀態"]

    # 2. 消失的藥品
    r = info(old_item, removed)
    r["price"] = old_eff.price.reindex(removed)
    r["status"] = _status_of(old_eff, old_hist, today, removed)
    removed_items = r.reset_index()[["code", "zh", "eng", "form", "mfr", "price", "status"]]
    removed_items.columns = ["健保碼", "中文品名", "英文品名", "劑型", "廠牌", "舊價格", "舊給付狀態"]

    # 3. 給付狀態改變 / 4. 給付中品項的價格調整
    c = pd.DataFrame(index=both)
    c["舊價格"], c["新價格"] = old_eff.price.reindex(both), new_eff.price.reindex(both)
    c["舊狀態"] = _status_of(old_eff, old_hist, today, both)
    c["新狀態"] = _status_of(new_eff, new_hist, today, both)
    c["中文品名"] = new_item.zh.reindex(both)
    c.index.name = "健保碼"
    status_changes = c[c.舊狀態 != c.新狀態].reset_index()[["健保碼", "中文品名", "舊狀態", "新狀態", "舊價格", "新價格"]]
    pc = c[(c.舊狀態 == S_PAID) & (c.新狀態 == S_PAID) & ((c.新價格 - c.舊價格).abs() >= 0.005)].copy()
    pc["變動金額"] = (pc.新價格 - pc.舊價格).round(2)
    pc["變動%"] = ((pc.新價格 / pc.舊價格 - 1) * 100).round(1)
    price_changes = pc.reset_index()[["健保碼", "中文品名", "舊價格", "新價格", "變動金額", "變動%"]]

    # 5. 新增的未來生效價格(預告調整)
    key = lambda d: d.code + "|" + d.valid_from
    old_keys = set(key(old_hist))
    fut = new_hist[(new_hist.valid_from > today) & ~key(new_hist).isin(old_keys)].copy()
    fut["中文品名"] = new_item.zh.reindex(fut.code).values
    fut["目前價格"] = new_eff.price.reindex(fut.code).values
    fut["預告狀態"] = fut.price.map(_status)
    scheduled = fut.sort_values(["valid_from", "code"])[["code", "中文品名", "valid_from", "目前價格", "price", "預告狀態"]]
    scheduled.columns = ["健保碼", "中文品名", "生效日", "目前價格", "預告價格", "預告狀態"]

    # 6. 歷史價格列:被改價 / 迄日被改 / 消失
    oh = old_hist.drop_duplicates(["code", "valid_from"], keep="last")
    nh = new_hist.drop_duplicates(["code", "valid_from"], keep="last")
    m = oh.merge(nh, on=["code", "valid_from"], suffixes=("_舊", "_新"))
    price_diff = (m.price_舊.fillna(-1) - m.price_新.fillna(-1)).abs() >= 0.005
    history_price = m[price_diff][["code", "valid_from", "price_舊", "price_新"]]
    history_price.columns = ["健保碼", "生效日", "舊價格", "新價格"]
    old_to, new_to = m.valid_to_舊.fillna(FAR), m.valid_to_新.fillna(FAR)
    normal_close = (old_to == FAR) & (new_to != FAR)                  # 原本無期限,現在補上迄日:價格結束,正常
    odd_end = (old_to != new_to) & ~normal_close
    history_end = m[odd_end][["code", "valid_from", "valid_to_舊", "valid_to_新"]]
    history_end.columns = ["健保碼", "生效日", "舊迄日", "新迄日"]
    gone = oh[oh.code.isin(new_codes) & ~key(oh).isin(set(key(nh)))][["code", "valid_from", "valid_to", "price"]]
    history_gone = gone.rename(columns={"code": "健保碼", "valid_from": "生效日", "valid_to": "迄日", "price": "價格"})

    # 7. 品名、成分等欄位變動(只比各藥品最新一列)
    rows = []
    for col, label in FIELD_LABEL.items():
        o = old_item[col].reindex(both).fillna("")
        nw = new_item[col].reindex(both).fillna("")
        d = o != nw
        rows.append(pd.DataFrame({"健保碼": o.index[d], "欄位": label, "舊值": o[d].values, "新值": nw[d].values}))
    field_changes = pd.concat(rows, ignore_index=True).sort_values(["健保碼", "欄位"]) if rows else pd.DataFrame()

    sections = [
        ("給付狀態改變", status_changes, "今天有效的價格列,在舊資料與新資料中的給付狀態不同(例如給付中變成價格0)。"),
        ("給付中品項的價格調整", price_changes, "兩邊都是給付中,但今天有效的支付價不同。"),
        ("預告調整(新增的未來生效價格)", scheduled, "新檔多出的、生效日在今天之後的價格列。"),
        ("新增藥品", new_items, "新檔有、目前資料庫沒有的藥品代碼。"),
        ("消失的藥品", removed_items, "目前資料庫有、新檔沒有的藥品代碼,請確認。"),
        ("歷史價格被修改", history_price, "同一藥品、同一生效日,價格卻和舊資料不同。正常調價會新增一列,不會改舊列,所以這類(含目前仍有效的列被直接改價)請確認。"),
        ("歷史迄日被修改", history_end, "同一筆價格的迄日改變,且不是「無期限補上迄日」的正常情形,請確認。"),
        ("歷史價格列消失", history_gone, "舊資料有、新檔沒有的歷史價格列(該藥品仍在新檔中),請確認。"),
        ("品名/成分等欄位變動", field_changes, "同一藥品最新一列的品名、劑型、成分、廠牌、ATC 有變動。"),
    ]
    check = {"消失的藥品", "歷史價格被修改", "歷史迄日被修改", "歷史價格列消失"}
    summary = pd.DataFrame({
        "項目": [t for t, _, _ in sections],
        "筆數": [len(d) for _, d, _ in sections],
        "提示": ["請檢查" if (t in check and len(d)) else ("無" if not len(d) else "資訊") for t, d, _ in sections],
    })
    summary.loc[len(summary)] = ["歷史價格列補上迄日(正常結束)", int(normal_close.sum()), "資訊"]
    return {"summary": summary, "sections": sections, "today": today}
