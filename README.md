# 台股低估值篩選器

每個交易日收盤後自動執行的**規則式低估值篩選**，結果發佈成 GitHub Pages 網頁（並附 CSV 下載）。
這是「縮小研究範圍」的工具，不是買賣建議，也不是目標價；便宜有時是有原因的，請看每檔的風險旗標。

## 運作方式（兩階段）

**階段一：全市場初篩**（證交所 TWSE ＋ 櫃買中心 TPEx 免費公開 OpenAPI，不需要 API key、不耗 FinMind 額度）

全市場普通股 → 流動性與市值 → 獲利為正 → 最新月營收年增率不衰退 → 估值夠便宜

- 估值夠便宜：本益比≤15、股價淨值比≤1.5、殖利率≥4% 三項至少兩項成立。
- 估值分數：本益比（0.4）、淨值比（0.3）、殖利率（0.3）在**同產業**內的便宜百分位加權平均（同業少於 8 檔改與全市場比），100 分＝群組內最便宜。

**階段二：深入檢核**（FinMind，只查初篩前 30 名＋你的自選股）

1. 本益比在自身近 3 年歷史的位階（≤30% 視為相對自己便宜）
2. 最新年度 ROCE 是否高於隱含借款利率（算不出來時對照 8% 保底門檻；借款利率只是資金成本的簡化近似，不是 WACC）
3. 近 4 季 EPS 合計是否大於 0

「資料不足」不算通過也不算失敗。另外附上價值陷阱旗標（本益比極低、殖利率過高、單月營收轉正但累計仍負、金融業、小市值等）。

## 部署（約 5 分鐘）

1. 建立新 repo（建議名稱 `taiwan-value-screener`），把這個資料夾的內容全部放進去。
2. **Settings → Pages → Build and deployment → Source** 選 **GitHub Actions**。
3. **Settings → Secrets and variables → Actions → New repository secret**：名稱 `FINMIND_TOKEN`，值填你的 FinMind token（沒填也能跑，只是額度較低）。
4. **Actions → 每日收盤後更新低估值篩選 → Run workflow** 手動跑第一次。之後平日台灣時間 19:30 自動執行。
5. 網址：`https://<你的帳號>.github.io/<repo 名稱>/`

## 調整

全部在 `config/config.yaml` 的 `screener:` 區塊：門檻（`max_pe`、`max_pb`、`min_dividend_yield_pct`、`min_cheap_signals`）、營收條件（`min_revenue_yoy_pct`）、流動性（`min_trade_value_ntd`、`min_market_cap_ntd`）、權重、深入檢核檔數（`deep_dive.top_n`）等，每項都有註解。`watchlist` 可以自由增減（只要代號與名稱）。想在頁首放回儀表板的連結，填 `screener.back_link_url`。

## 本機執行

```bash
pip install -r requirements.txt
export FINMIND_TOKEN=你的token          # 可省略
python scripts/value_screener.py --config config/config.yaml --output-dir output
python scripts/value_screener.py --demo                 # 不連網的示範資料
python scripts/value_screener.py --no-deep              # 只做階段一
python scripts/value_screener.py --max-pe 12 --min-yield 5 --top 30
python tests/test_value_screener.py                     # 單元測試
python tests/test_validate_output.py                    # 部署前產出驗證的測試
```

## 檔案結構

| 路徑 | 說明 |
|---|---|
| `scripts/value_screener.py` | 主程式：抓資料、欄位容錯比對、篩選評分、深入檢核、輸出 HTML／CSV |
| `scripts/capital_returns.py` | ROCE 與隱含借款利率計算（取自台股波段儀表板專案） |
| `scripts/finmind_client.py` | 精簡 FinMind 客戶端（本益比、損益表、資產負債表） |
| `scripts/validate_output.py` | 部署前產出驗證：資料日期、全市場檔數、降級提醒、CSV 一致性，異常時擋下部署 |
| `templates/value_screen_template.html` | 頁面樣板 |
| `config/config.yaml` | 設定檔 |
| `.github/workflows/daily_screen.yml` | 每日排程與 Pages 發佈 |
| `tests/test_value_screener.py` | 單元測試（合成資料；含與獨立實作的評分比對） |
| `tests/test_validate_output.py` | 產出驗證的單元測試（合成 HTML／CSV） |

## 資料與限制

- 官方 OpenAPI 的欄位名稱或網址可能改版。程式用「候選名稱＋關鍵字」容錯比對；仍比對不到時頁面頂端會出現黃色提醒，頁尾「資料診斷」列出各資料集的筆數與未比對到的欄位。網址可在 `screener.endpoints` 覆蓋，不必改程式碼。
- 若全市場估值資料一檔都抓不到，程式會**失敗結束、不輸出頁面**，因此排程不會用空白頁蓋掉上一次成功的結果（想強制輸出診斷頁可加 `--allow-empty`）。
- 排程部署前會先跑單元測試，再用 `scripts/validate_output.py` 驗證產出（資料日期是否為最近交易日、全市場檔數是否合理、頁面有無資料降級提醒、CSV 是否一致）；驗證不過就紅燈停止、不部署，保留上一次成功的頁面。候選 0 檔但資料抓取正常時視為「真的沒有股票通過」，照常部署。PR 只跑單元測試，不跑篩選、不部署。
- 流動性只用最近一個交易日的成交值，單日值容易受特殊事件影響，僅作粗篩。
- 當月營收年增率受基期與季節性影響大，僅作「沒有明顯衰退」的粗篩。
- 資料來自公開資料與 FinMind，可能有延遲或錯漏；請自行查證財報後再做決定。
