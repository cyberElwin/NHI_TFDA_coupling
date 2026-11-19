import math
import os
from datetime import date
from pathlib import Path
import pandas as pd
import streamlit as st
import queries as q
from checks import check_nhi, check_tfda, check_nhi_combined, compare_with_db, compare_tfda_with_db
from nhi_diff import parse_nhi, diff_nhi
from tfda_diff import parse_tfda, diff_tfda
from storage import archive_and_save, same_as_current, describe_current, list_history, digest
import rebuild as rebuild_db
import db_swap

SUBPAGES = ["健保資料庫維護", "食藥署資料庫維護", "對接結果查詢", "資料庫重建與下載"]

def _check_once(uploaded_file, checker):
    """將跑過的檔案存在session_state中並給予一個key, 同一個檔案只檢查一次,避免每次點畫面都重跑。"""
    key = f"chk_{checker.__name__}_{uploaded_file.name}_{uploaded_file.size}"
    if key not in st.session_state:
        with st.spinner(f"檢查 {uploaded_file.name} ..."):
            st.session_state[key] = checker(uploaded_file.getvalue())
    return st.session_state[key]

def _digest_once(uploaded_file):
    """每個檔案只算一次雜湊值(用來判斷新檔和目前使用中的檔案是否相同),避免每次點畫面都重算。"""
    key = f"dig_{uploaded_file.name}_{uploaded_file.size}"
    if key not in st.session_state:
        st.session_state[key] = digest(uploaded_file.getvalue())
    return st.session_state[key]

def _show_diff(diff, kind):
    """顯示差異報告:先是摘要表,再是各類差異的明細(可下載 CSV)。kind 是 "NHI" 或 "TFDA"。"""
    st.subheader("新舊資料差異")
    st.dataframe(diff["summary"], hide_index=True, width="stretch")
    for title, df, hint in diff["sections"]:
        if df.empty:
            continue
        with st.expander(f"{title}({len(df):,} 筆)"):
            st.caption(hint)
            st.dataframe(df, hide_index=True, width="stretch")
            st.download_button("下載 CSV", df.to_csv(index=False).encode("utf-8-sig"),
                               file_name=f"{kind}_{title}.csv", mime="text/csv", key=f"dl_{kind}_{title}")

def _diff_section(kind, files, build):
    """按鈕產生差異報告。build(files) 回傳差異結果,結果存進 session_state,畫面其他地方互動時不會消失。"""
    sig = tuple((f.name, f.size) for f in files)       # 用檔名與大小辨認「這批檔案」,換檔案時舊報告不會誤顯示
    if st.button("產生新舊差異報告", key=f"{kind}_diff_btn"):
        with st.spinner("解析新檔並比對中 ..."):
            st.session_state[f"{kind}_diff"] = (sig, build(files))
    saved = st.session_state.get(f"{kind}_diff")
    if saved and saved[0] == sig:
        _show_diff(saved[1], kind)

def _save_section(kind, uploaded_files):
    """儲存新檔:舊檔改名成「{kind}_上傳日期_原檔名」,移到歷史資料夾,再存入新檔。"""
    st.subheader("儲存新檔")
    with st.expander(f"目前使用中的 {kind} 檔與歷史資料檔"):
        cur, hist = describe_current(kind), list_history(kind)
        st.caption("使用中")
        if cur:
            st.dataframe(pd.DataFrame(cur), hide_index=True, width="stretch")
        else:
            st.write("目前沒有")
        st.caption("歷史資料檔")
        if hist:
            st.dataframe(pd.DataFrame(hist), hide_index=True, width="stretch")
        else:
            st.write("目前沒有")

    if same_as_current(kind, [_digest_once(f) for f in uploaded_files]):
        st.info("這批檔案與目前使用中的檔案內容完全相同,不需要儲存。")
        return

    st.caption(f"儲存時,目前使用中的檔案會改名為「{kind}_上傳日期_原檔名」,移到「{kind}歷史資料檔」資料夾。")
    confirm = st.checkbox("我已看過檢查與差異結果,確認用新檔取代目前使用中的檔案", key=f"{kind}_confirm")
    if st.button(f"儲存 {kind} 新檔", disabled=not confirm, key=f"{kind}_save"):
        try:
            with st.spinner("儲存中 ..."):
                res = archive_and_save(kind, {f.name: f.getvalue() for f in uploaded_files},
                                       date.today().isoformat())
        except Exception as e:
            st.error(f"儲存失敗,已還原:{e}")
            return
        st.success(f"已儲存 {len(res.saved)} 個檔案,舊檔 {len(res.archived)} 個已歸檔。")
        for old, new in res.archived:
            st.write(f"{old} → {Path(new).name}")
        st.warning("新檔已存好,但資料庫(pharma.db)還是舊的,要重建後查詢頁面才會看到新資料。")

def _show_result(name, res):
    with st.expander(f"{name}:{'通過' if res.ok else '不通過'}", expanded=True):
        if res.ok:
            st.success("格式檢查通過")
        for msg in res.errors:
            st.error(msg)
        for msg in res.warnings:
            st.warning(msg)
        if res.stats:
            st.dataframe(
                pd.DataFrame({"項目": list(res.stats), "數值": [str(v) for v in res.stats.values()]}),
                hide_index=True, width="stretch")

# ════════════════════════════════════════════════════════════════
# 1. 健保局資料上傳
# ════════════════════════════════════════════════════════════════

def _NHI_upload(con):
    st.subheader("健保資料庫維護")
    st.caption("連結 https://www.nhi.gov.tw/ch/lp-2466-1.html")
    NHI_files = st.file_uploader("上傳健保藥品品項檔(可一次選多個檔案)", type=["txt"], accept_multiple_files=True, key="nhi_files")
    results = {}
    for uploaded_file in NHI_files:
        res = _check_once(uploaded_file, check_nhi)
        results[uploaded_file.name] = res
        _show_result(uploaded_file.name, res)

    if results:
        st.divider()
        combined = check_nhi_combined(results)
        _show_result("合併檢查", combined)
        if combined.ok:
            st.divider()
            _show_result("與目前資料庫比較", compare_with_db(combined, con))
            _diff_section("NHI", NHI_files,
                          lambda fs: diff_nhi(parse_nhi([f.getvalue() for f in fs]), con, date.today().isoformat()))
            st.divider()
            _save_section("NHI", NHI_files)

# ════════════════════════════════════════════════════════════════
# 2. 食藥署管制藥資料上傳
# ════════════════════════════════════════════════════════════════

def _TFDA_upload(con):
    st.subheader("食藥署資料庫維護")
    st.caption("連結 https://data.gov.tw/dataset/9123")
    TFDA_file = st.file_uploader("上傳食藥署許可證檔(CSV)", type=["csv"], accept_multiple_files=False, key="tfda_file")
    if TFDA_file is None:          # 單一檔案時,沒上傳是 None,有上傳是一個檔案(不是 list,所以不能用 for 迴圈)
        return
    res = _check_once(TFDA_file, check_tfda)
    _show_result(TFDA_file.name, res)
    if not res.ok:
        return

    st.divider()
    _show_result("與目前資料庫比較", compare_tfda_with_db(res, con))
    _diff_section("TFDA", [TFDA_file],
                  lambda fs: diff_tfda(parse_tfda(fs[0].getvalue()), con, date.today().isoformat()))
    st.divider()
    _save_section("TFDA", [TFDA_file])

MR_PAGE_SIZES = [25, 50, 100, 200]


def _upload_result(con):
    """對接結果查詢:檢視健保碼 ↔ 食藥署許可證的自動比對結果,方便人工抽查。"""
    st.subheader("對接結果查詢")
    st.caption("這裡列的是自動比對的原始結果。「是否採用」代表查詢頁面實際會不會顯示該許可證"
               "(高信心,或中信心且品名相似度 ≥ 0.9)。")

    summ = q.match_summary(con)
    total_all = int(summ["n"].sum())
    cols = st.columns(len(summ) + 1)
    cols[0].metric("健保品項總數", f"{total_all:,}")
    for c, r in zip(cols[1:], summ.itertuples(index=False)):
        c.metric(q.MATCH_STATUS_LABEL.get(r.status, r.status), f"{r.n:,}",
                 help=f"其中實際採用 {r.adopted:,} 筆" if r.adopted != r.n else None)

    with st.container(border=True):
        c1, c2, c3 = st.columns(3)
        c1.multiselect("串接狀態", list(q.MATCH_STATUS_LABEL), format_func=q.MATCH_STATUS_LABEL.get, key="mr_status")
        c2.text_input("藥品代碼", key="mr_code")
        c3.text_input("品名(健保或食藥署,空白分隔多個關鍵字)", key="mr_name")
        c4, c5, c6 = st.columns(3)
        c4.text_input("許可證字號", key="mr_lic")
        c5.selectbox("候選證號數至少", [0, 2, 3, 4, 5], key="mr_cand",
                     format_func=lambda n: "不限" if n == 0 else f"{n} 張以上")
        c6.selectbox("每頁顯示筆數", MR_PAGE_SIZES, key="mr_size", format_func=lambda n: f"{n}筆")
        c7, c8, c9 = st.columns(3)
        c7.checkbox("只看有候選證號但未被採用者(最需要複查)", key="mr_excl")
        c8.checkbox("只看比對有歧義者", key="mr_amb")
        c9.checkbox("只看字別不符者(健保碼首字母與許可證字別對不上)", key="mr_tm")

    ss = st.session_state
    f = dict(statuses=ss.mr_status, code=ss.mr_code, name=ss.mr_name, license=ss.mr_lic,
             min_cand=ss.mr_cand, ambiguous_only=ss.mr_amb, excluded_only=ss.mr_excl,
             type_mismatch_only=ss.mr_tm)
    size = ss.mr_size

    # 條件一換,頁碼就回到第 1 頁
    sig = (tuple(f["statuses"]), f["code"], f["name"], f["license"], f["min_cand"],
           f["ambiguous_only"], f["excluded_only"], f["type_mismatch_only"], size)
    if ss.get("mr_sig") != sig:
        ss.mr_sig, ss.mr_page = sig, 1

    _, total = q.search_matches(con, f, 1, 1)
    if total == 0:
        st.warning("查無符合條件的資料。")
        return
    pages = max(1, math.ceil(total / size))
    ss.mr_page = min(ss.get("mr_page", 1), pages)
    p1, p2 = st.columns([1, 3])
    p1.number_input(f"頁碼(共 {pages} 頁)", min_value=1, max_value=pages, step=1, key="mr_page")
    p2.caption(f"共 {total:,} 筆,依品名相似度由低到高排序(最可疑的在前面)")

    df, _ = q.search_matches(con, f, ss.mr_page, size)
    df["狀態"] = df["status"].map(q.MATCH_STATUS_LABEL).fillna(df["status"])
    df["是否採用"] = df["adopted"].map({1: "採用", 0: "不採用"})
    df["品名相似度"] = df["s_name"]
    df["廠牌一致"] = df["m_mfr"].map({1: "是", 0: "否"})
    df["劑型一致"] = df["m_form"].map({1: "是", 0: "否"})
    df["首字母"] = df["letter"]
    df["許可證字別"] = df["lic_type"]
    df["字別檢查"] = df["type_check"].map({"ok": "相符", "mismatch": "不符", "unknown": "對照表未涵蓋"}).fillna("—")
    view = df[["code", "zh_nhi", "mfr_nhi", "form_nhi", "狀態", "是否採用", "reason", "n_candidates",
               "license_no", "首字母", "許可證字別", "字別檢查", "zh_tfda", "mfr_tfda", "form_tfda", "品名相似度", "廠牌一致", "劑型一致"]].rename(
        columns={"code": "藥品代碼", "zh_nhi": "健保品名", "mfr_nhi": "健保廠牌", "form_nhi": "健保劑型",
                 "reason": "比對依據", "n_candidates": "候選證號數", "license_no": "許可證字號",
                 "zh_tfda": "食藥署品名", "mfr_tfda": "食藥署廠商", "form_tfda": "食藥署劑型"})
    st.dataframe(view, hide_index=True, width="stretch")

    if st.checkbox(f"準備下載目前篩選的全部 {total:,} 筆(CSV)", key="mr_dl_ready"):
        full, _ = q.search_matches(con, f, 1, total)
        st.download_button("下載 CSV", full.to_csv(index=False).encode("utf-8-sig"),
                           file_name="對接結果.csv", mime="text/csv", key="mr_dl")


# ════════════════════════════════════════════════════════════════
# 4. 資料庫重建與下載
# ════════════════════════════════════════════════════════════════

def _rebuild_page(db_path):
    """從目前使用中的來源檔重建、驗證並切換資料庫，提供目前版本下載。"""
    st.subheader("資料庫重建與下載")
    st.caption(
        "重建會使用「目前使用中」的健保 TXT 與食藥署 CSV。"
        "新資料庫先在暫存區建置並通過檢查，再以版本指標切換；舊版本會保留供還原。"
    )

    if os.environ.get("PHARMA_DB"):
        st.error(
            "目前設定了環境變數 PHARMA_DB，查詢頁會固定使用該路徑，"
            "不會自動切換到版本資料夾。請先移除 PHARMA_DB 設定，再執行網頁重建。"
        )
        return

    nhi_files, tfda_file, problems = rebuild_db.input_files()
    if problems:
        for msg in problems:
            st.warning(msg)
    else:
        st.write(f"健保來源檔：{len(nhi_files)} 個")
        for path in nhi_files:
            st.caption(f"・{path.name}")
        st.write(f"食藥署來源檔：{tfda_file.name}")

    notice = st.session_state.pop("rebuild_notice", None)
    if notice:
        st.success(notice)

    if st.button(
        "重建資料庫",
        type="primary",
        disabled=bool(problems),
        width="content",
        key="run_database_rebuild",
    ):
        try:
            with st.spinner("重新檢查來源檔、建置及驗證資料庫中；大型資料可能需要數分鐘……"):
                # 在真正建庫前重新檢查磁碟上的來源檔。
                checks = rebuild_db.preflight(nhi_files, tfda_file)
                failed = []
                for name, result in checks.items():
                    _show_result(name, result)
                    if not result.ok:
                        failed.append(name)
                if failed:
                    st.error("來源檔檢查未通過，未重建也未切換資料庫。")
                    return

                sig = rebuild_db.inputs_signature(nhi_files, tfda_file)
                built = rebuild_db.build(nhi_files, tfda_file)
                if not built.ok:
                    st.error(f"資料庫建置失敗：{built.error}")
                    return

                validation = rebuild_db.validate(built.db, db_path)
                _show_result("新資料庫驗證", validation)
                if not validation.ok:
                    st.error("新資料庫未通過驗證，原本使用中的資料庫保持不變。")
                    return

                # 使用 db_swap 的版本化切換，避免覆寫正在被 Streamlit 開啟的 SQLite 檔案。
                activated = db_swap.activate(
                    built.db,
                    live_path=db_path,
                )
                rebuild_db._write_last_build(
                    rebuild_db.storage.DATA_DIR,
                    sig,
                    None,
                )
                st.session_state["rebuild_notice"] = (
                    f"資料庫重建並切換成功：{activated['activated']}。"
                    "查詢頁將重新連線到新版本。"
                )
                for warning in activated.get("warnings", []):
                    st.session_state["rebuild_notice"] += f" 提醒：{warning}"
                # 清除舊的 SQLite 連線快取；rerun 後 app.py 會讀取 current.json 的新版本。
                st.cache_resource.clear()
                st.rerun()
        except Exception as exc:
            st.error(f"重建或切換失敗；目前資料庫未被主動覆寫。錯誤：{exc}")

    st.divider()
    st.markdown("**目前使用中的資料庫**")
    active_path = Path(db_swap.current_db_path(fallback=Path(__file__).parent / "pharma.db"))
    if active_path.is_file():
        st.caption(f"版本檔：{active_path.name}｜大小：{active_path.stat().st_size / 1024 / 1024:.1f} MB")
        if st.checkbox("準備下載(會先把資料庫讀進記憶體)", key="download_ready_pharma_db"):
            st.download_button(
                "下載更新後的 pharma.db",
                data=active_path.read_bytes(),
                file_name="pharma.db",
                mime="application/vnd.sqlite3",
                key="download_active_pharma_db",
            )
    else:
        st.warning(f"找不到目前使用中的資料庫：{active_path}")

    versions = db_swap.list_versions()
    if versions:
        with st.expander("資料庫版本紀錄"):
            st.dataframe(pd.DataFrame(versions), hide_index=True, width="stretch")


def render(con, db_path=None, is_admin=False):
    """訪客只能看對接結果；健保、食藥署維護及重建功能僅管理者可見。"""
    st.sidebar.title("資料庫維護")
    visible_pages = SUBPAGES if is_admin else [SUBPAGES[2]]
    # 權限變更或登出後，避免 radio 保留已無權限的舊選項。
    if st.session_state.get("mt_sub") not in visible_pages:
        st.session_state["mt_sub"] = visible_pages[0]
    page = st.sidebar.radio("功能", visible_pages, key="mt_sub")
    if page == SUBPAGES[0] and is_admin:
        _NHI_upload(con)
    elif page == SUBPAGES[1] and is_admin:
        _TFDA_upload(con)
    elif page == SUBPAGES[2]:
        _upload_result(con)
    elif page == SUBPAGES[3] and is_admin:
        _rebuild_page(db_path or rebuild_db.db_path_of(con))
    elif page in (SUBPAGES[0], SUBPAGES[1], SUBPAGES[3]):
        st.error("此功能僅限管理者使用。")
