"""健保藥品查詢瀏覽器 (Streamlit)。僅供學習研究,非臨床決策工具。
執行: streamlit run app.py   (不要用 python app.py)
資料庫預設為 app.py 同資料夾的 pharma.db,也可用環境變數 PHARMA_DB 指定
"""
import hmac
import math
import os
from datetime import date
from pathlib import Path
import streamlit as st
import queries as q
import upload_check
from db_swap import current_db_path

NHI_URL = "https://info.nhi.gov.tw/INAE3000/INAE3000S01"      # 健保署「藥品查詢」
TFDA_URL = "https://lmspiq.fda.gov.tw/web/DRPIQ/license-search"  # 食藥署「藥品查詢」
DB_PATH = current_db_path(
    override=os.environ.get("PHARMA_DB"),
    fallback=Path(__file__).parent / "pharma.db",
)
TODAY = date.today().isoformat()
PAGE_SIZES = [10, 25, 50, 100]
MODE_CUR, MODE_HIST = "只顯示給付中資料", "顯示歷次異動詳細資料"
LEVEL_LABEL = {1: "高(廠商+劑型+品名)", 2: "中(品名完全相同)"}

st.set_page_config(page_title="健保藥品查詢", layout="wide")


@st.cache_resource
def get_con(path):
    return q.connect(path)


try:
    con = get_con(DB_PATH)
    con.execute("SELECT 1 FROM nhi_item LIMIT 1")
except Exception as e:  # 資料庫不存在或表缺漏
    st.error(f"無法開啟資料庫:{DB_PATH}\n\n請把 pharma.db 放在 app.py 同一個資料夾,或設定環境變數 PHARMA_DB。\n\n{e}")
    st.stop()
    raise SystemExit(1)  # 無頁面模式(直接 python app.py)時 st.stop() 不會中止

FORM_KEYS = ["q_code", "q_name", "q_ing", "q_mfr", "q_atc", "q_forms", "q_pmin", "q_pmax", "q_matched"]


def do_query():
    st.session_state.searched = True
    st.session_state.pg = 1


def do_clear():
    for k in FORM_KEYS:
        st.session_state[k] = [] if k == "q_forms" else (False if k == "q_matched" else "")
    st.session_state.searched = False
    st.session_state.pg = 1


def to_num(s):
    try:
        return float(s) if str(s).strip() != "" else None
    except ValueError:
        return None


def pager(total, page_size, key):
    pages = max(1, math.ceil(total / page_size))
    st.session_state[key] = min(st.session_state.get(key, 1), pages)
    c1, c2 = st.columns([1, 3])
    c1.number_input(f"頁碼(共 {pages} 頁)", min_value=1, max_value=pages, key=key, step=1)
    c2.caption(f"共 {total:,} 筆")
    return st.session_state[key]


def show_detail(code):
    item, hist, m, tfda = q.item_detail(con, code)
    if item.empty:
        return
    r = item.iloc[0]
    st.subheader(f"{r.zh or r.eng}  ({code})")
    a, b = st.columns(2)
    a.markdown(f"**英文品名**:{r.eng}\n\n**成分**:{r.ingredient} {r.strength} {r.strength_unit}\n\n"
               f"**劑型**:{r.form}  \n**ATC**:{r.atc}")
    b.markdown(f"**廠牌**:{r.mfr}")
    st.markdown("**支付價歷程**(價格 0 的列推測為停止給付,請以健保署官方查詢為準)")
    h = hist.copy()
    h["狀態"] = [q.price_status(x, y if isinstance(y, str) else None, TODAY)
               for x, y in zip(h.valid_from, h.valid_to)]
    st.dataframe(h.rename(columns={"price": "支付價", "valid_from": "生效日", "valid_to": "迄日"}),
                 hide_index=True, width="stretch")
    st.markdown("**食藥署許可證對應**")
    if m.empty:
        st.info("沒有可信的許可證串接(可能是專案進口、已註銷證,或無法確認),不顯示仿單資訊。")
        return
    st.caption(f"串接信心:{LEVEL_LABEL.get(int(m.level.iloc[0]), '')};同後 5 碼候選證號 {int(m.n_candidates.iloc[0])} 張。"
               "串接為自動比對,尚未逐筆人工驗證。")
    for t in tfda.itertuples(index=False):
        ctrl = t.管制藥品分類級別 if isinstance(t.管制藥品分類級別, str) else "—"
        with st.expander(f"{t.許可證字號}｜{t.中文品名}", expanded=True):
            st.markdown(f"**主成分**:{t.主成分略述}\n\n**製造商**:{t.製造商名稱}({t.製造廠國別})  \n"
                        f"**管制級別**:{ctrl}  \n**證照有效至**:{t.有效日期}")
            st.markdown(f"**適應症**:{t.適應症}")
            st.markdown(f"**用法用量**:{t.用法用量 if isinstance(t.用法用量, str) else '(許可證資料未載明)'}")


def page_nhi():
    st.title("健保資料庫查詢")
    with st.container(border=True):
        mode = st.radio("健保目前給付", [MODE_CUR, MODE_HIST], horizontal=True, key="mode")
        st.text_input("藥品代碼", key="q_code", placeholder="請輸入部分藥品代碼(健保碼)")
        st.text_input("藥品名稱(中英文)", key="q_name", placeholder="請輸入部分中英文名稱(空白分隔多個關鍵字)")
        st.text_input("成分名稱", key="q_ing", placeholder="請輸入部分成分名稱")
        page_size = st.selectbox("每頁顯示筆數", PAGE_SIZES, format_func=lambda n: f"{n}筆", key="page_size")
        with st.expander("進階查詢"):
            c1, c2 = st.columns(2)
            c1.multiselect("劑型", q.list_forms(con), key="q_forms")
            c2.text_input("ATC 碼開頭(如 N05A)", key="q_atc")
            c1.text_input("廠牌關鍵字", key="q_mfr")
            p1, p2 = c2.columns(2)
            p1.text_input("支付價下限", key="q_pmin")
            p2.text_input("支付價上限", key="q_pmax")
            st.checkbox("只顯示已串接食藥署許可證者", key="q_matched")
        b1, b2, _ = st.columns([1, 1, 2])
        b1.button("查詢", type="primary", on_click=do_query, width="stretch")
        b2.button("清除", on_click=do_clear, width="stretch")

    if not st.session_state.get("searched"):
        st.info("請輸入條件後按「查詢」。資料庫裡的健保品項很多,所以沒有條件時不列出全部。")
        return
    ss = st.session_state
    f = dict(code=ss.q_code, name=ss.q_name, ingredient=ss.q_ing, mfr=ss.q_mfr, atc=ss.q_atc,
             forms=ss.q_forms, pmin=to_num(ss.q_pmin), pmax=to_num(ss.q_pmax), matched_only=ss.q_matched)
    history = mode == MODE_HIST
    _, total = q.search_items(con, TODAY, f, history, 1, 1)
    if total == 0:
        st.warning("查無資料。可以放寬條件,或改選「顯示歷次異動詳細資料」(已停止給付的品項只出現在歷程中)。")
        return
    page = pager(total, page_size, "pg")
    df, _ = q.search_items(con, TODAY, f, history, page, page_size)
    df["規格含量"] = (df.strength.fillna("") + " " + df.strength_unit.fillna("")).str.strip()
    df["許可證(信心)"] = [f"{a}({LEVEL_LABEL[int(b)].split('(')[0]})" if isinstance(a, str) else "—"
                       for a, b in zip(df.license_no, df.level)]
    cols = {"code": "藥品代碼", "zh": "中文品名", "eng": "英文品名", "ingredient": "成分", "規格含量": "含量",
            "form": "劑型", "mfr": "廠牌", "atc": "ATC", "price": "支付價", "price_from": "生效日"}
    if history:
        cols.update({"price_to": "迄日", "status": "狀態"})
    view = df[[*cols.keys(), "許可證(信心)"]].rename(columns=cols)
    ev = st.dataframe(view, hide_index=True, width="stretch", on_select="rerun",
                      selection_mode="single-row", key="tbl")
    rows = ev.selection.rows if ev is not None else []
    if rows and rows[0] < len(df):
        show_detail(df.iloc[rows[0]].code)
    else:
        st.caption("點選表格左側的列可查看詳細資料與仿單資訊。")


def page_controlled():
    st.title("食藥署管制藥查詢")
    name = st.text_input("藥品名稱或成分", key="c_name")
    levels = st.multiselect("管制級別", q.list_control_levels(con), key="c_levels")
    size = st.selectbox("每頁顯示筆數", PAGE_SIZES, format_func=lambda n: f"{n}筆", key="c_size")
    sig = (name, tuple(levels), size)
    if st.session_state.get("c_sig") != sig:
        st.session_state.c_sig, st.session_state.pg_c = sig, 1
    total = q.search_controlled(con, name, levels, 1, 1)[1]
    page = pager(total, size, "pg_c")
    df, _ = q.search_controlled(con, name, levels, page, size)
    st.dataframe(df, hide_index=True, width="stretch")


def admin_login():
    """以 Streamlit Secrets 中的 ADMIN_PASSWORD 控制管理者功能。"""
    if "is_admin" not in st.session_state:
        st.session_state.is_admin = False

    with st.sidebar:
        st.success("已連線資料庫")
        if st.session_state.is_admin:
            st.success("管理者模式已開啟")
            if st.button("管理者登出", width="stretch"):
                st.session_state.is_admin = False
                st.session_state.pop("mt_sub", None)
                st.rerun()
        else:
            with st.expander("管理者登入"):
                password = st.text_input("管理者密碼", type="password", key="admin_password_input")
                if st.button("登入", key="admin_login_button", width="stretch"):
                    try:
                        expected = st.secrets["ADMIN_PASSWORD"]
                    except Exception:
                        st.error("尚未設定管理者密碼，請在部署平台的 Secrets 設定 ADMIN_PASSWORD。")
                    else:
                        if hmac.compare_digest(password.encode("utf-8"), str(expected).encode("utf-8")):
                            st.session_state.is_admin = True
                            st.session_state.pop("mt_sub", None)
                            st.rerun()
                        else:
                            st.error("管理者密碼錯誤。")
    return bool(st.session_state.is_admin)


is_admin = admin_login()
public_modes = ["藥品資料庫查詢", "對接結果查詢"]
mode_options = public_modes + (["管理者頁面"] if is_admin else [])
if st.session_state.get("main_mode") not in mode_options:
    st.session_state["main_mode"] = mode_options[0]
select_function = st.selectbox("選擇使用類型", mode_options, key="main_mode")
dd = q.data_date(con, TODAY)
ago = (date.fromisoformat(TODAY) - date.fromisoformat(dd)).days if dd else None
st.caption(f"健保資料日期:{dd}({ago} 天前)。價格以今天有效的期間計算。")
b_nhi, b_tfda, _ = st.columns([1, 1, 4])
b_nhi.link_button("到健保署官方查詢", NHI_URL, width="stretch")
b_tfda.link_button("到食藥署官方查詢", TFDA_URL, width="stretch")
if select_function == "藥品資料庫查詢":
    with st.sidebar:
        st.header("藥品資料庫查詢")
        func = st.radio("功能", ["健保資料庫查詢", "食藥署管制藥查詢", "替代藥品查詢", "多品項比較", "缺藥紀錄"])
    if func == "健保資料庫查詢":
        page_nhi()
    elif func == "食藥署管制藥查詢":
        page_controlled()
    else:
        st.info(f"「{func}」尚在開發中。")

    st.divider()
    st.caption("資料來源:衛福部健保署、食藥署開放資料。許可證串接為自動比對結果。僅供學習研究,非臨床決策工具。")

elif select_function == "對接結果查詢":
    upload_check.render(con, db_path=DB_PATH, is_admin=False)
else:
    upload_check.render(con, db_path=DB_PATH, is_admin=True)

