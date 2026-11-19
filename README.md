# 健保藥品查詢瀏覽器

僅供學習研究,**非臨床決策工具**。資料來源:健保署、食藥署開放資料。

## 執行
Windows 直接雙擊 `run.bat`(會自動找或建立 `.venv`、檢查套件、啟動)。手動啟動:
```
pip install -r requirements.txt
streamlit run app.py        # 不是 python app.py
```
資料庫依序讀取:環境變數 `PHARMA_DB` → `data/db/current.json` 指向的版本 → 同資料夾的 `pharma.db`。

## 管理者功能
複製 `.streamlit/secrets.toml.example` 成 `.streamlit/secrets.toml`,設定 `ADMIN_PASSWORD`,
即可在側邊欄登入管理者:上傳健保 / 食藥署新檔、比對新舊差異、重建資料庫。
沒有設定密碼時,訪客只能使用查詢與「對接結果查詢」。

## 資料庫
`pharma.db` 有五張表:`nhi_item`、`nhi_price_hist`、`tfda_license`、`nhi_tfda_match`、`build_meta`(建庫紀錄)。
由 `build_match.py` 產生,平常不用手動執行:管理者頁面「資料庫重建與下載」會用目前使用中的 `data/NHI`、`data/TFDA` 檔重建,
通過檢查後以版本方式切換(`data/db/pharma_日期_時間.db`,保留舊版可還原,不覆蓋正在使用的檔案)。

### 每月更新資料
1. 管理者登入 → 上傳並儲存新的健保檔與食藥署檔(上傳時會檢查格式、比對新舊差異)
2. 「資料庫重建與下載」→ 重建(約 1~2 分鐘)
3. 要放上 GitHub 時:把使用中的版本複製成專案根目錄的 `pharma.db`(或在該頁下載),再 commit、push

## 檔案
| 檔案 | 用途 |
|---|---|
| `app.py` | 主程式、查詢頁、管理者登入 |
| `upload_check.py` | 上傳 / 比對 / 重建 / 對接結果頁面 |
| `queries.py` | 資料存取層(查詢邏輯都在這,換 SQL Server 只改這裡) |
| `checks.py`, `nhi_diff.py`, `tfda_diff.py` | 上傳檔案的檢查與新舊差異 |
| `storage.py` | 上傳檔案的儲存與歷史歸檔 |
| `build_match.py` | 健保碼 × 食藥署許可證串接,產生 SQLite 資料庫 |
| `rebuild.py`, `db_swap.py` | 重建、驗證、版本化切換資料庫 |
| `export_result.py` | 把各 Level 清單匯出成 Excel |
| `run.bat` | Windows 啟動檔 |

## 重要定義
- **給付中** = 今天有效的支付價列,且支付價 > 0。價格 0 推測為停止給付(依資料歷程推論,未對照官方文件)。
- **價格**以「今天」計算,未來生效的價格不會被當成現行價格。
- **食藥署許可證對應**:
  - 必要條件:健保碼首字母所對應的許可證字別相符(對照表見 `build_match.py` 的 `LETTER_TYPE`),且許可證字號後 5 碼 = 健保碼第 3~7 碼。字別不符的不是候選,不論品名多像。
  - 在合格候選中,用廠商、劑型、品名決定信心:Level 1 = 廠商與劑型相符;Level 2 = 品名相似或廠商相符,**只採用品名完全相同者**(相似度 ≥ 0.9);Level 3 不採用。
  - 對照表沒涵蓋的首字母與字別,以及 X 開頭的專案進口,不做對接。
  - 串接為自動比對,**各 Level 的正確率尚未人工驗證**。可在「對接結果查詢」頁抽查。

## 部署注意
- `.gitignore` 已擋住 `secrets.toml`、`data/` 與原始檔,不要把它們上傳。
- Streamlit Community Cloud 資源有限、重啟後上傳的檔案通常不會保留,上傳與重建建議在自己的電腦做,再把新的 `pharma.db` 推上去。

## 尚未實作
替代藥品查詢、多品項比較、缺藥紀錄(側邊欄為佔位)。
