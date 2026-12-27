# 台股低估值篩選器

觸發式自動執行的**規則式低估值篩選**（平日 15:10 輕量檢查，大盤急跌或每月保底才跑全量），結果發佈成 GitHub Pages 網頁（並附 CSV 下載）。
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
4. **Actions → 觸發式更新低估值篩選 → Run workflow** 手動跑第一次。之後平日台灣時間 15:10 自動檢查觸發條件（見下），符合才跑全量；手動觸發永遠跑全量。
5. 網址：`https://<你的帳號>.github.io/<repo 名稱>/`

## 觸發式排程

平日台灣時間 15:10 只跑輕量檢查（抓加權指數與美股 VIX，不耗 FinMind 額度），符合任一條件才跑全量篩選＋驗證＋部署：

- **崩盤觸發**：加權指數收盤較 5 個交易日前跌幅 ≥8%。
- **VIX 恐慌觸發**：美股 VIX 最近一個已收盤交易日 ≥40，或 VIX ≥30 且加權指數 5 個交易日跌幅 ≥5%。全球恐慌時提前掃描，不必等台股跌滿 8% 才動。
- 上述兩種觸發共用 10 個交易日冷卻（避免跌勢／恐慌中天天全量）。
- **每月保底**：距上次成功執行 ≥30 天（含首次無紀錄），避免資料舊到沒參考價值、也驗證程式還活著。

狀態（上次執行日、上次崩盤／VIX 觸發日）存在 `trigger_state.json`，全量成功部署後由 workflow commit 更新——篩選結果本身仍只走 Pages artifact，狀態檔是唯一新增的 commit。加權指數抓 Yahoo ^TWII、失敗 fallback 證交所 FMTQIK；VIX 抓 Yahoo ^VIX、失敗 fallback CBOE 官方 CSV，抓不到或超過 7 天未更新就忽略 VIX 條件、其餘規則照常。加權指數兩源都抓不到時，保底到期仍跑，否則跳過並在 log 警告。

VIX 門檻的依據（2026-12-27 回測，Yahoo 日資料）：VIX 首次衝破 40 的事件（1990 年後 17 次、間隔 20 交易日以上）之後，標普 500 未來 12 個月中位數 +26.1%、88% 為正；台股口徑（2000 年後、前一美股交易日 VIX）衝破 40 後 12 個月中位數 +31.2%。VIX 衝破 30 的後續報酬也偏高但較弱，且單獨出現太頻繁（台股口徑冷卻後約每年 3.3 次），故 30 須搭配台股已跌 5%。反之「VIX 跌到 14 賣出」不成立：VIX 跌破 14 後標普未來 12 個月中位數仍 +10.5%、91% 為正，照「30 買、14 賣」全程進出 1990 年後年化約 4.4%，大幅落後買進持有約 8.5%（價格指數、未計股息）。所以 VIX 在這裡只用來決定「要不要提前掃描」，不產生買賣訊號；恐慌後仍可能再跌（VIX 衝破 30 後 6 個月內約三成事件標普曾再跌逾 10%），掃描結果仍須看個股風險旗標。注意 15:10 證交所估值資料可能尚未更新至當日，頁面「估值資料日期」為準；平常（未觸發）頁面會停在上次執行結果。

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
python tests/test_check_trigger.py                      # 觸發檢查的測試
```

## 檔案結構

| 路徑 | 說明 |
|---|---|
| `scripts/value_screener.py` | 主程式：抓資料、欄位容錯比對、篩選評分、深入檢核、輸出 HTML／CSV |
| `scripts/capital_returns.py` | ROCE 與隱含借款利率計算（取自台股波段儀表板專案） |
| `scripts/finmind_client.py` | 精簡 FinMind 客戶端（本益比、損益表、資產負債表） |
| `scripts/validate_output.py` | 部署前產出驗證：資料日期、全市場檔數、降級提醒、CSV 一致性，異常時擋下部署 |
| `scripts/check_trigger.py` | 觸發式排程檢查：大盤 5 交易日跌 ≥8%、VIX 恐慌（≥40，或 ≥30 且大盤跌 ≥5%），共用冷卻 10 交易日，或 30 天保底才跑全量 |
| `trigger_state.json` | 觸發狀態（上次執行日、上次崩盤觸發日），部署成功後由 workflow 更新 |
| `templates/value_screen_template.html` | 頁面樣板 |
| `config/config.yaml` | 設定檔 |
| `.github/workflows/daily_screen.yml` | 平日 15:10 觸發檢查、全量篩選與 Pages 發佈 |
| `tests/test_value_screener.py` | 單元測試（合成資料；含與獨立實作的評分比對） |
| `tests/test_validate_output.py` | 產出驗證的單元測試（合成 HTML／CSV） |
| `tests/test_check_trigger.py` | 觸發檢查的單元測試（合成指數序列、網路 mock） |

## 資料與限制

- 官方 OpenAPI 的欄位名稱或網址可能改版。程式用「候選名稱＋關鍵字」容錯比對；仍比對不到時頁面頂端會出現黃色提醒，頁尾「資料診斷」列出各資料集的筆數與未比對到的欄位。網址可在 `screener.endpoints` 覆蓋，不必改程式碼。
- 若全市場估值資料一檔都抓不到，程式會**失敗結束、不輸出頁面**，因此排程不會用空白頁蓋掉上一次成功的結果（想強制輸出診斷頁可加 `--allow-empty`）。
- 排程部署前會先跑單元測試，再用 `scripts/validate_output.py` 驗證產出（資料日期是否為最近交易日、全市場檔數是否合理、頁面有無資料降級提醒、CSV 是否一致）；驗證不過就紅燈停止、不部署，保留上一次成功的頁面。候選 0 檔但資料抓取正常時視為「真的沒有股票通過」，照常部署。PR 只跑單元測試，不跑篩選、不部署。
- 流動性只用最近一個交易日的成交值，單日值容易受特殊事件影響，僅作粗篩。
- 當月營收年增率受基期與季節性影響大，僅作「沒有明顯衰退」的粗篩。
- 資料來自公開資料與 FinMind，可能有延遲或錯漏；請自行查證財報後再做決定。
