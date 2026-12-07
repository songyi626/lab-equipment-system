# 改用 Google 試算表存資料：詳細設定步驟

系統現在把所有資料（帳號、設備、預約、權限）存在一份 Google 試算表裡，不會再有資料庫過期的問題，
管理員也可以直接打開試算表查看紀錄。

整個流程大約 20 分鐘：

| 階段 | 做什麼 | 在哪裡 |
|---|---|---|
| A | 建立試算表 | Google 試算表 |
| B | 建立 Google Cloud 專案、啟用 Sheets API | Google Cloud Console |
| C | 建立服務帳戶、下載金鑰 | Google Cloud Console |
| D | 把試算表共用給服務帳戶 | Google 試算表 |
| E | 設定環境變數 | Render |
| F | 更新 GitHub 程式碼並確認 | GitHub / Render |

> ⚠️ **順序很重要：先做完 A–E，最後才更新 GitHub。**
> Render 偵測到 GitHub 有新程式碼就會自動重新部署；如果那時還沒設好環境變數，網站會啟動失敗。

> 💡 建議全程用**個人 Gmail 帳號**。學校帳號（例如 @gs.ncku.edu.tw）常被學校管理員禁止建立服務帳戶金鑰，
> 到階段 C 會出現錯誤。用個人帳號建立的試算表，之後一樣可以共用給實驗室其他人查看。

---

## 階段 A：建立試算表

1. 用個人 Gmail 登入，打開 <https://sheets.google.com>。
2. 點左上角「空白試算表」（大大的「＋」）。
3. 點左上角「未命名的試算表」，改名成例如 `實驗室預約系統資料`。
4. 看瀏覽器網址列，網址長這樣：

   ```
   https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcd/edit#gid=0
   ```

   `/d/` 和 `/edit` 中間那串（上例是 `1AbCdEf...abcd`）就是 **試算表 ID**。
   複製下來，貼到記事本暫存，命名為「試算表 ID」。

5. 試算表裡**什麼都不用填**，分頁也不用自己建。程式第一次啟動時會自動建立
   `users`、`equipments`、`bookings`、`user_equipment_permissions`、`user_equipment_superusers` 五個分頁。
   原本的「工作表1」留著或刪掉都可以。

---

## 階段 B：建立 Google Cloud 專案並啟用 Sheets API

### B-1 第一次進入 Google Cloud Console

1. 打開 <https://console.cloud.google.com/>（確認右上角頭像是剛剛那個 Gmail 帳號）。
2. 第一次進入會跳出服務條款視窗：「國家/地區」選台灣，勾選同意服務條款 →「同意並繼續」。
3. 如果畫面出現「開始免費試用」之類需要信用卡的提示，**直接關掉**，這次用不到付費功能，不需要綁卡。

### B-2 建立專案

1. 點畫面最上方藍色列、Google Cloud 標誌右邊的**專案選單**（可能顯示「選取專案」或某個專案名稱）。
2. 跳出的視窗右上角點「**新增專案**」。
3. 「專案名稱」填 `lab-reservation`；「位置」維持「無機構」→ 點「**建立**」。
4. 等約 10 秒，右上角的通知鈴鐺會顯示建立完成。
5. 再點一次上方的專案選單，**選取 `lab-reservation`**。確認上方專案名稱已經變成它，後面所有步驟都要在這個專案裡做。

### B-3 啟用 Google Sheets API

1. 點左上角「≡」選單 →「**API 和服務**」→「**程式庫**」。
   （找不到的話，直接在最上方搜尋列輸入 `Google Sheets API`。）
2. 在程式庫的搜尋框輸入 `Google Sheets API`，點進搜尋結果中的「Google Sheets API」。
3. 點藍色的「**啟用**」按鈕。
4. 頁面跳到 API 詳細資訊、按鈕變成「管理」就代表完成了。

> Drive API 不需要啟用，程式只用到 Sheets API。

---

## 階段 C：建立服務帳戶並下載金鑰

「服務帳戶」是給程式使用的機器人帳號，網站會用它的身分讀寫試算表。

### C-1 建立服務帳戶

1. 「≡」選單 →「**IAM 與管理**」→「**服務帳戶**」。
2. 上方點「**＋ 建立服務帳戶**」。
3. **第 1 步「服務帳戶詳細資料」**：
   - 服務帳戶名稱：`lab-reservation-bot`
   - 服務帳戶 ID 會自動帶出，不用改
   - 說明可留空
   - 點「**建立並繼續**」
4. **第 2 步「將專案存取權授予這個服務帳戶」（選用）**：**什麼都不要選**，直接點「**繼續**」。
   （它要存取的只有那一份試算表，會在階段 D 單獨共用，不需要給它整個專案的權限。）
5. **第 3 步「將這個服務帳戶的存取權授予使用者」（選用）**：直接點「**完成**」。

### C-2 下載 JSON 金鑰

1. 回到服務帳戶列表，點剛建立那一列的**電子郵件**（`lab-reservation-bot@...`）。
2. 上方分頁點「**金鑰**」。
3. 點「**新增金鑰**」→「**建立新的金鑰**」。
4. 金鑰類型選「**JSON**」→「**建立**」。
5. 瀏覽器會自動下載一個檔名像 `lab-reservation-123456-a1b2c3d4e5f6.json` 的檔案。

> 🔒 **這個 JSON 檔等同於密碼**，拿到它的人就能讀寫你的試算表：
> - 不要上傳到 GitHub（新程式碼的 `.gitignore` 已經設定忽略所有 `.json` 檔）
> - 不要傳到群組或寄給別人
> - 萬一外流：回到 C-2 的「金鑰」分頁，把該金鑰刪除，再重新建立一把

> 如果點「建立」時出現「**已停用服務帳戶金鑰建立功能**」（`iam.disableServiceAccountKeyCreation`），
> 代表你用的是學校或公司帳號，請改用個人 Gmail 從階段 B 重來。

### C-3 找到服務帳戶的 Email

用記事本（Windows）或文字編輯（Mac）打開剛下載的 JSON 檔，內容大概長這樣：

```json
{
  "type": "service_account",
  "project_id": "lab-reservation-123456",
  "private_key_id": "a1b2c3...",
  "private_key": "-----BEGIN PRIVATE KEY-----\nMIIE...\n-----END PRIVATE KEY-----\n",
  "client_email": "lab-reservation-bot@lab-reservation-123456.iam.gserviceaccount.com",
  ...
}
```

複製 `"client_email"` 後面引號裡的值（`lab-reservation-bot@....iam.gserviceaccount.com`），貼到記事本暫存。

---

## 階段 D：把試算表共用給服務帳戶

1. 回到階段 A 的試算表。
2. 右上角點綠色的「**共用**」按鈕。
3. 「新增使用者、群組和日曆活動」欄位貼上 C-3 複製的 `client_email`。
4. 右邊的權限下拉選單確認是「**編輯者**」。
5. **取消勾選**「通知使用者」（服務帳戶收不到信，勾著會跳警告）。
6. 點「**共用**」。如果跳出「這個帳戶不屬於 Google 帳戶」之類的提醒，選「**仍要共用**」。

沒做這一步的話，網站啟動時會出現 `PERMISSION_DENIED` 或 `SpreadsheetNotFound`。

> 想讓指導教授或學長姐也能看資料：同樣用「共用」加入他們的 Gmail，權限給「檢視者」即可。
> 試算表裡的密碼欄位是加密過的雜湊值，別人看到也無法還原成密碼。

---

## 階段 E：在 Render 設定環境變數

### E-1 先準備好要貼的值

| 變數名稱 | 要填的值 | 怎麼取得 |
|---|---|---|
| `SPREADSHEET_ID` | 試算表 ID | 階段 A 第 4 步 |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | JSON 金鑰的**完整內容** | 用記事本打開 JSON 檔 → Ctrl+A 全選 → Ctrl+C 複製（從第一個 `{` 到最後一個 `}`，一個字都不能少） |
| `SECRET_KEY` | 一串隨機長字串 | 見下方說明 |
| `ADMIN_EMAIL` | 預設管理員帳號 | 自己決定，例如 `admin@lab.edu.tw` |
| `ADMIN_PASSWORD` | 預設管理員的初始密碼 | 自己設一組，**不要再用舊的 `Admin1234`** |

**產生 `SECRET_KEY`**：在自己電腦的終端機（Windows 用「命令提示字元」或 PowerShell）執行：

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

把印出來那串複製起來。沒有 Python 的話，隨便打 40 個以上的英文字母和數字也可以。
這個值是用來簽發登入憑證的，設定之後不要隨便改，改了所有人都會被登出。

### E-2 在 Render 填入

1. 打開 <https://dashboard.render.com>，點進這個預約系統的 **Web Service**（不是資料庫）。
2. 左側選單點「**Environment**」。
3. 在「Environment Variables」區塊點「**＋ Add Environment Variable**」（或「Edit」後新增），
   每個變數一列：左邊 **Key** 填變數名稱、右邊 **Value** 填值。
   - `GOOGLE_SERVICE_ACCOUNT_JSON` 的值是多行文字，直接整段貼進 Value 欄位就好，不用改成一行。
4. 找到舊的 `DATABASE_URL`，點旁邊的垃圾桶圖示刪除。
5. 點「**Save Changes**」。如果 Render 問要不要一起重新部署，選「**Save only**」或「Save and deploy」都可以；
   這時程式還是舊版，等階段 F 更新程式碼後才會真正切換到試算表。

> `ADMIN_EMAIL`、`ADMIN_PASSWORD` 只在**試算表裡還沒有任何使用者**時，用來建立第一個管理員。
> 之後修改這兩個變數不會影響已經存在的帳號；要改密碼請登入網站後用「修改密碼」。

### E-3 刪除舊的資料庫

Render 左側的服務列表如果還有那個過期的 PostgreSQL，已經用不到了：
點進該資料庫 →「Settings」→ 最下方「Delete Database」。

---

## 階段 F：更新 GitHub 並確認

### F-1 更新程式碼

需要更新的檔案：

| 檔案 | 動作 |
|---|---|
| `main.py` | 取代 |
| `requirements.txt` | 取代 |
| `sheets_db.py` | 新增 |
| `SETUP_GOOGLE_SHEETS.md` | 新增 |
| `.gitignore` | 新增 |
| `templates/` 資料夾 | 不用動 |

用 GitHub 網頁上傳的方法：打開 repo 頁面 → 右上方「**Add file**」→「**Upload files**」→
把上面五個檔案一起拖進去（同名檔會自動取代）→ 最下方填寫說明（例如「改用 Google 試算表存資料」）→「**Commit changes**」。

> 小提醒：`.gitignore` 在 Windows 檔案總管裡可能看不到（以「.」開頭的檔案），
> 可以在 GitHub 上用「Add file」→「Create new file」，檔名打 `.gitignore`，內容貼上檔案內容。

### F-2 確認部署成功

1. 回到 Render 的 Web Service，上方會出現新的部署（Deploy），點進去看「**Logs**」。
2. 看到類似 `Application startup complete.` 和 `Uvicorn running on ...` 就代表成功。
3. 打開你的試算表，應該會看到五個新分頁：
   - `users`：一筆管理員資料
   - `equipments`：兩台範例設備（PL 光譜儀、低溫電性量測系統）
   - 其他三個分頁只有第一列的欄位名稱
4. 打開網站，用 `ADMIN_EMAIL` / `ADMIN_PASSWORD` 登入，試著預約一個時段，
   再回試算表看 `bookings` 分頁是否多了一列。

### F-3 Render 免費方案的小提醒

Render 免費的 Web Service 閒置一段時間會休眠，下次有人打開網站時需要等幾十秒喚醒，這是正常的。
資料都存在試算表裡，休眠不會造成任何資料遺失。

---

## 在自己電腦上執行網站（選用）

```bash
pip install -r requirements.txt
```

Mac / Linux：
```bash
export SPREADSHEET_ID="你的試算表ID"
export GOOGLE_SERVICE_ACCOUNT_FILE="/完整路徑/金鑰檔名.json"
export SECRET_KEY="隨便一串字"
export ADMIN_PASSWORD="自己設的密碼"
python main.py
```

Windows PowerShell 把 `export X="..."` 換成 `$env:X="..."`，然後打開 <http://localhost:8000>。

---

## 直接編輯試算表的注意事項

- ✅ 可以直接改：姓名、設備名稱與位置、預約的目的說明。
- ✅ 取消某筆預約：把 `bookings` 分頁該列的 `status` 改成 `CANCELLED`。
- ✅ 停用某個帳號：把 `users` 分頁該列的 `is_active` 改成 `FALSE`。
- ❌ 不要改：第一列的欄位名稱、分頁名稱、`id` 欄位、`hashed_password` 欄位。
- ❌ 不要在中間插入空白列或調整欄位順序。
- 時間必須是 `2026-12-07 14:00` 這種格式，格式錯誤的那一列會被系統略過（不會讓網站壞掉）。
- 網站有約 5 秒的快取，手動修改試算表後，網頁最多 5 秒內會更新。

---

## 常見錯誤對照

在 Render 的「Logs」看到以下訊息時：

| 錯誤訊息 | 原因與解法 |
|---|---|
| `尚未設定環境變數 SPREADSHEET_ID` | 階段 E 漏設變數，或變數名稱拼錯（要全大寫） |
| `尚未設定 GOOGLE_SERVICE_ACCOUNT_JSON 或 GOOGLE_SERVICE_ACCOUNT_FILE` | 同上 |
| `JSONDecodeError` | `GOOGLE_SERVICE_ACCOUNT_JSON` 沒貼完整，重新全選複製一次 |
| `SpreadsheetNotFound` | 試算表 ID 複製錯，或沒做階段 D 的共用 |
| `PERMISSION_DENIED` / `The caller does not have permission` | 階段 D 沒共用，或權限給成「檢視者」 |
| `Google Sheets API has not been used in project ... or it is disabled` | 階段 B-3 沒啟用，或啟用在別的專案（確認上方專案名稱） |
| `Quota exceeded` / `429` | 短時間內讀寫太多次，稍等一分鐘即可恢復 |
| 建立金鑰時出現「已停用服務帳戶金鑰建立功能」 | 用了學校／組織帳號，改用個人 Gmail |
| 登入後每隔一段時間就被登出 | 沒設定 `SECRET_KEY`，每次伺服器重啟就會產生新的 |
