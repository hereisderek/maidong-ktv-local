# Maidong KTV — Windows 播放端

> 給使用者看的版本請看 **[使用手冊.md](使用手冊.md)**；本文件偏技術細節與開發約定。

把 Android 電視盒那一套搬到 Windows：**後端 API + 手機點歌頁原封不動搬過來**，
播放交給電腦上的 **mpv**（本專案現在只支援 mpv）。

- 手機點歌頁：`http://<這台電腦的區網 IP>:8765/`
- 電腦畫面：**頂部一條狀態列 + 下面 16:9 影片區**
- 手機不需要裝任何 App，同一個 Wi-Fi 打開網址就能點歌

> **只支援 mpv。** 早期版本另有三條路徑：VLC 備援、瀏覽器 `<video>`、以及兩者的全螢幕模式。
> 這些程式碼還留著（`player: vlc|browser`），但**不再維護、不再測試、文件也不再更新** ——
> 需要調整時請一律以 mpv 為準。`.ts`（雲端曲庫下載的格式）只有 mpv / VLC 能播，
> 瀏覽器模式本來就播不了。

> 給使用者看的版本請看 **[使用手冊.md](使用手冊.md)**；本文件偏技術細節與開發約定。

---

## 一、系統需求

| 項目 | 需求 |
|---|---|
| 作業系統 | **Windows 10 1809（2018-10）以上／Windows 11**，**x64** |
| Node.js | **22 以上，需事先安裝**（官方安裝程式 <https://nodejs.org/> ，裝 LTS 版即可）。沒裝的話 `start.bat` 會提示並開啟官網下載頁 |
| 播放器 | **mpv**（唯一支援；VLC／瀏覽器模式的程式碼留著但不再維護、不測試） |
| 螢幕 | 建議 1920×1080；其他解析度會自動換算 |

### ⚠️ 平台限制

- **只支援 x64**：內附的 `node.exe` 與 `mpv.exe` 都是 x64。ARM64 的 Windows 要自己換成
  另外找 arm64 版（`mpv\mpv.exe` 換掉、裝 arm64 版 Node.js 即可，程式本身不用改）；x86 32 位元不支援。
- **Windows 10 可用**，只有兩處降級（都不影響功能）：
  - Win11 才有的 DWM 圓角／邊框色（`DwmSetWindowAttribute` 33/34）會被忽略 ——
    本來就沒依賴它，狀態列下面那條亮邊是靠「影片視窗置頂」蓋掉的
  - 其餘 `chcp 65001`、`fs.watch` recursive、`GetDpiForWindow`、Chromium 在
    Win10 1809+ 都支援
- Node 22+ 本身就不再支援 Windows 7 / 8.1，所以 1809 是硬底線。

### ⚠️ mpv 要選「baseline」版本

mpv 官方 Windows build（shinchiro）現在預設發的是 `x86_64-v3`，**需要 AVX2**。
像 **Intel Celeron N5105 / Jasper Lake（Tremont 核心）** 這種沒有 AVX 的 CPU，
一啟動就會 `0xC000001D`（STATUS_ILLEGAL_INSTRUCTION）直接閃退。

請下載**不帶 `-v3`** 的那個：

```
https://github.com/shinchiro/mpv-winbuild-cmake/releases
  → mpv-x86_64-<日期>-git-<hash>.7z        ✅  baseline（SSE2）
  → mpv-x86_64-v3-<日期>-git-<hash>.7z     ❌  要 AVX2，舊 CPU 會閃退
```

解壓後把 `mpv.exe`（連同同目錄的 dll）放到 `windows\mpv\` 底下即可。
Windows 11 內建的 `tar` 可以直接解 `.7z`：

```powershell
tar -xf mpv-x86_64-20261204-git-*.7z -C windows\mpv
```

程式會依序找：`config.mpvPath` → `windows\mpv\mpv.exe` → `C:\Program Files\mpv\` →
`C:\Program Files\MPV Player\`（winget `shinchiro.mpv` 的安裝位置）。

---

## 二、快速開始

1. 把歌放進一個資料夾，例如 `H:\KTV\songs`（可再分子資料夾：`国语\`、`粤语\`…）
   - 不設定的話，預設是**程式資料夾下的 `songs\`**，不存在會自動建立，直接把歌丟進去即可
2. 雙擊 **`start.bat`**
3. 它會：
    - 找系統安裝的 `node`（PATH 裡）
   - 在**同一個視窗**啟動後端（關掉視窗 = 停止播放端）
   - 呼叫 `launch.ps1`：等後端就緒後，依播放模式開對應的視窗
     - **mpv / VLC 模式** → 螢幕頂部開一條狀態列（`control-bar.ps1`）
     - **browser 模式** → Edge 全螢幕開 `/tv`（`open-player.bat`）
4. 手機連同一個 Wi-Fi，打開視窗裡印出的網址

第一次啟動會自動產生 `config.json`（由 `config.example.json` 複製），
請把 `libraryRoots` 指向放歌的磁碟。

---

## 三、畫面版面

```
┌──────────────────────────────────────────────────────────┐
│ 歌手 - 歌名 0:31   ↻ Ⅱ ⏭  音量▬▬ 80  原唱 伴唱  佇列 0  手機點歌 http://192.168.1.135:8765/ │ ← 狀態列 48px
├──────────────────────────────────────────────────────────┤
│                                                          │
│                影片區（16:9，左右自動補黑邊）              │
│                                                          │
└──────────────────────────────────────────────────────────┘
   工作列（影片區只鋪「工作區」，不會蓋到工作列）
```

- 狀態列是**獨立的小視窗**（Chromium app window）：無標題列、不進工作列與 Alt+Tab
- **置頂的是影片視窗（mpv `--ontop`），不是狀態列** —— 這樣影片會蓋住狀態列底部那
  7px 的非客戶區，不會露出一條亮邊（用 `SetWindowRgn`、DWM 邊框色都壓不住 Chromium 的合成層）
- 兩者**不重疊**：影片從狀態列下緣（arHeight）開始鋪，只在邊界處由影片蓋掉那 7px
- 影片視窗的位置/大小由 control-bar.ps1 用 Win32 SetWindowPos 擺（跟狀態列同一個 DPI 環境）；server.js 不自己算 —— Node 拿到的螢幕尺寸會被 DPI 虛擬化（1920x1020 變成 1536x816），算出來會只鋪 80%
- 狀態列高度由 `config.json` 的 `barHeight` 控制（CSS px）
  - `"barHeight": 48` → 預設
  - `"barHeight": 0` → 不要狀態列，影片鋪滿工作區
- 狀態列上的「手機點歌」網址來自 `/api/v1/server`，每 30 秒更新一次

### 狀態列上的控制

| 按鈕 | 動作 | API |
|---|---|---|
| ↻ | 重唱（回到 0 秒） | `POST /api/v1/player/actions {"action":"replay"}` |
| ▶ / Ⅱ | 播放 / 暫停 | `{"action":"resume"}` / `{"action":"pause"}` |
| ⏭ | 切歌 | `{"action":"next"}` |
| 音量滑桿 | 只改 App 輸出音量，不動系統音量 | `PATCH /api/v1/player/audio {"musicVolume":0-100}` |
| 原唱 / 伴唱 | 切換音軌（不會重播） | `PATCH /api/v1/player/audio {"vocalMode":"original"\|"accompany"}` |
| CC | 字幕開關（**預設關閉**，開著時按鈕藍底）。只有 mpv 模式有效 | `POST /api/v1/player/subtitle {"visible":true\|false}` |
| ⟳ | 重新掃描曲庫（按鈕上會顯示掃到幾首） | `POST /api/v1/library/rescan` |
| ⏻ EXIT | 關閉整個播放端（播放器＋狀態列＋後端）。**要按兩次**：第一次變成「確定關閉?」，3 秒內再按一次才真的關 | `POST /api/v1/shutdown` |

---

## 四、播放引擎

`config.json` 的 `player`：

| 值 | 行為 | 說明 |
|---|---|---|
| `"auto"`（預設） | 有 mpv 用 mpv → 否則 VLC → 都沒有退回瀏覽器 | 建議 |
| `"mpv"` | 只用 mpv | 功能最完整 |
| `"vlc"` | 只用 VLC | 老 CPU 卡在 mpv 啟動時可用 |
| `"browser"` | 不開外部播放器，`/tv` 用 HTML5 `<video>` | **不能切原唱／伴唱** |

| | mpv | VLC | 瀏覽器 |
|---|---|---|---|
| 切原唱／伴唱 | ✅（可疊外部 MP3 伴奏） | ✅（可疊，靠 `--input-slave`） | ❌ 沒 API |
| 換歌速度 | 快（常駐行程） | 較慢（每首歌一個行程） | 快 |
| 支援格式 | 幾乎全部 | 幾乎全部 | 看系統解碼器（H.264 mp4 最穩） |

mpv 用 **JSON IPC**（具名管道 `\\.\pipe\maidong-mpv`）控制，VLC 用它內建的
HTTP 介面（`127.0.0.1:8099`）。兩者都包成同一個介面，上層邏輯不分廠牌。

---

## 五、設定檔（`config.json`）

| 鍵 | 預設 | 說明 |
|---|---|---|
| `port` | `8765` | HTTP 埠 |
| `publicHost` | `""` | 指定要對外宣告的 IP；空白＝自動挑（見下） |
| `libraryRoots` | `["songs"]` | 曲庫根目錄，可多個（本機磁碟、外接硬碟、NAS 的 UNC 路徑） |
| `extraRoots` | `[]` | 次要根目錄（跟 `libraryRoots` 合併掃描） |
| `player` | `"auto"` | 播放引擎，見上一節 |
| `autoNext` | `true` | 自然播完是否自動續播；`false` = 手動模式（播完停在待機） |
| `barHeight` | `48` | 頂部狀態列高度（CSS px）；`0` = 不要狀態列 |
| `mpvPath` | `mpv\mpv.exe` | mpv 路徑（相對＝以程式目錄為基準） |
| `mpvFullscreen` | `true` | `true` = 由程式算好影片區大小；`false` = 交還 mpv 自己決定 |
| `mpvBorderless` | `true` | 無邊框 |
| `mpvOsc` | `false` | 是否顯示 mpv 內建控制列（平常不需要） |
| `vlcPath` | `vlc\vlc.exe` | VLC 路徑 |
| `vlcPort` | `8099` | VLC HTTP 介面埠 |
| `vlcPassword` | `"maidong"` | VLC HTTP 介面密碼 |
| `vlcFullscreen` | `true` | VLC 是否全螢幕 |
| `audioTrackOriginal` | `1` | 原唱音軌 id |
| `audioTrackAccompany` | `2` | 伴唱音軌 id |
| `dataDir` | `"data"` | 狀態檔目錄（`state.json`） |

### 自動挑 IP 的規則

`songs` / `publicHost` 空白時，程式會：

1. 排除名稱像虛擬網卡的（`vEthernet`、`WSL`、`Hyper-V`、`VMware`、`VirtualBox`、`Docker`、`Tailscale`…）
2. 排除 `169.254.*`（APIPA，代表沒拿到 DHCP）
3. 偏好 `192.168.x.x`（+50）→ `10.x.x.x`（+40）→ `172.16–31.x.x`（+10）

挑錯的話直接設 `"publicHost": "192.168.1.135"` 固定它。

---

## 六、曲庫與檔名規則

### 檔名

```
歌手 - 歌名.mp4
```

- 以 ` - `（空格、減號、空格）切開，前面是歌手、後面是歌名
- 沒有分隔符 → 整段當歌名、歌手留空（仍可搜尋）
- 支援：`.mp4 .mkv .avi .mov .m4v .mp3 .flac .wav`
- 子資料夾名稱含 `国语`/`粤语`/`英语`/`日语`/`韩语` 會自動標註語言

### 版本標記與伴奏（下載站常見命名）

```
周柏豪 - 純粹想哭_KTV_withMV.mp4     ← 主檔（影片）
周柏豪 - 純粹想哭_純伴奏.mp3          ← 同一首的伴奏
```

- 「`_`」之後視為版本標記：`KTV`、`withMV`、`noMV`、`aligned`、`trimmed`、`雙軌`、`1080p`…
  **不會**進歌名
- 同一資料夾、同歌手、同歌名的檔案會**分組**：影片優先當主檔，伴奏音軌掛上去
  → 不會出現「純伴奏」這種獨立歌曲
- 只有伴奏、沒有主檔時仍會列為一首（可以唱伴唱）

### 繁簡搜尋

繁→簡字表（`lib/zh_tw2s.txt`，OpenCC 精簡版，約 3,200 對）：
- 雲端關鍵字會先轉簡體再查
- 本地檔名做雙向寬鬆比對

### NAS / 多根目錄

```json
"libraryRoots": [
  "H:\\KTV\\songs",
  "\\\\192.168.1.129\\NAS\\Video\\Maidong"
]
```

> ⚠️ 掃描是同步的：NAS 離線時 Windows 解析 UNC 會卡約 20 秒才失敗，
> 這段時間服務還沒開始監聽。放 NAS 的話請確定機器常開。

新增／刪除檔案後**不用重開**：

- 程式會自動監看每個根目錄（`fs.watch`，2 秒去抖），一有變動就重掃
- 也可以按狀態列上的 **⟳** 手動重掃（按鈕會顯示掃到幾首），或
  `curl -X POST http://localhost:8765/api/v1/library/rescan`
- 網路磁碟（UNC）若不支援監看，console 會印 `[library] cannot watch ...`，手動重掃仍可用


---

## 七、切歌與公放（與 Android 版一致）

| 情況 | 行為 |
|---|---|
| **啟動時**（清單空 + `autoNext`） | 直接進**公放**，隨機播一首本地歌 |
| 已點清單還有歌 | 播下一首 |
| 在**最後一首**按切歌 | 進**公放**：隨機播一首本地歌 |
| 自然播完、清單空了 | 進公放 |
| 公放中按切歌 | 換下一首隨機歌 |
| 公放中有人點歌 | **立刻打斷**，切到剛點的那首 |
| `autoNext: false`（手動模式） | 自然播完 → 停在待機 |

- **公放歌曲不進已點清單**（`queueSize` 不會增加），跟點歌清單完全獨立
- **已點清單不跨重啟保留**：每次啟動都是乾淨的清單，只還原音量／原伴唱／均衡器等設定
- `state.json` 會記住上次的已點清單，重開後還在（但不會自動播放）
- 隨機挑歌會盡量避開剛播完的那首

---

## 八、原唱 / 伴唱

有兩種檔案可以切：

1. **雙音軌影片**（同一個 mp4 裡兩條音軌）→ 直接切音軌
2. **影片 + 旁邊同檔名的 `_純伴奏.mp3`** → 伴奏當第 3 條音軌載入，再切過去

**切換不會重播**（不會回到 0 秒）。實作方式：
- 開檔時**一律**把伴奏載進來（mpv 用 `audio-add`、VLC 用 `--input-slave`）
- 切換只送「選哪條音軌」的指令
- 音軌 id 可用 `audioTrackOriginal` / `audioTrackAccompany` 覆蓋預設的 1 / 2

> 檔案既沒有第二音軌、旁邊也沒有伴奏 mp3 時，切換不會有變化（檔案裡真的只有一條聲音）。

---

## 八點五、字幕（CC）

**預設關閉**，按狀態列的 **CC** 開啟（開著時按鈕藍底）。設定會存進 `state.json`，下一首沿用。

字幕來源有兩種：

1. **影片內嵌字幕軌**（有些 KTV 檔會帶，常見是拼音或簡體）
2. **同資料夾的外掛字幕檔**：`.srt` / `.ass` / `.ssa` / `.vtt`

外掛字幕的檔名**不必跟影片完全一樣**。程式會自己做寬鬆比對
（去掉 `_KTV`、`_noMV`、`_aligned`、`伴奏` 這類標記與標點後，允許「包含」或 edit distance ≤ 2）：

| 影片 | 字幕檔 | 結果 |
|---|---|---|
| `張天賦 - 至少相擁沒錯_KTV_noMV.mp4` | `張天賦 - 至少相擁**不**錯.srt` | ✅ 差一個字也配得上 |
| `周柏豪 - 純粹想哭_KTV_withMV.mp4` | `周柏豪 - 純粹想哭_aligned.srt` | ✅ |
| 任何影片 | `xxx.lrc` | ❌ 不支援（LRC 是時間軸歌詞，mpv 吃不了，要先轉 SRT） |

實作：mpv 以 `--sub-auto=no` 啟動（避免它自己配錯），由 `server.js` 的
`findSubtitleFor()` 找檔後用 `sub-add` 掛上去；CC 開關對應 mpv 的 `sub-visibility`。

> VLC 備援模式沒有字幕開關（它的 HTTP 介面沒有這個指令）。

---

## 八點六、雲端歌曲點歌

手機「歌手」分頁可以瀏覽雲端曲庫並直接點歌，流程是：

```
點「点歌」 → 取址（多源自動重試）→ 下載（約 20~60 秒，按鈕顯示百分比）
          → 解密（THUNDERCRYP3 / HHCMUSECRYP1-2）→ 存成 songs\歌手 - 歌名.ts
          → 重新掃描曲庫 → 自動加進已點清單
```

- 存放位置由 `cloudDownloadDir` 控制，**預設 `songs`**（程式資料夾下），
  會自動加進曲庫根目錄；`config.json` 裡原本的 `libraryRoots` 不受影響
- 下載過的歌會留在 `data\cloud-song\` 快取，再點同一首直接複製、不用重新下載
- 進度：`GET /api/v1/cloud/jobs`（手機頁每 1.5 秒輪詢）
- `.ts` 檔已加進曲庫支援的副檔名（mpv／VLC 都能播）

> ⚠️ 瀏覽器模式（`player: browser`）播不了 `.ts`，雲端歌請用 mpv 或 VLC 模式。

## 八點七、云点播（YouTube 資料源，可開關）

手機頁底部的「云点播」分頁：搜尋 YouTube → 點歌 → 電腦用 **yt-dlp** 下載到 `songs\` → 自動進已點清單，
之後跟本地歌曲一樣由 mpv 播放（下載過的歌之後就是本地歌，重點不會重抓）。

- **開關**：分頁最上面的開關即時生效，並寫回 `config.json` 的 `youtube.enabled`（預設 **關**）。
  關閉時所有 `/api/v1/youtube/*` 回 403（`status`、`enabled` 除外）。
- **yt-dlp**：放到 `windows\yt-dlp\yt-dlp.exe`，或裝在 PATH 裡。要合併 1080p 以下的影音分離串流還需要 **ffmpeg**
  （同樣放 PATH）；沒有 ffmpeg 時 yt-dlp 會退回單檔格式（畫質較低），照樣能播。
- 設定（`config.json` → `youtube`）：`enabled`、`ytDlpPath`、`maxResults`（搜尋筆數）、
  `maxHeight`（最大畫面高度，預設 720）、`format`（自訂 `-f`，設了就蓋過 maxHeight）、
  `searchSuffix`（搜尋時自動附加的字，預設 `KTV`，想搜原版 MV 就清空）。
- 檔名：`<頻道> - <標題>.mp4`；影片 id → 檔名對照存在 `data\youtube-index.json`。
- API：`GET /api/v1/youtube/status`、`POST /api/v1/youtube/enabled {enabled}`、
  `GET /api/v1/youtube/search?q=`、`POST /api/v1/youtube/order {id,title,channel}`、`GET /api/v1/youtube/jobs`。
- 目前只有 Windows 播放端有這個分頁，Android 版沒有。

## 九、HTTP API

播放端刻意跟 Android 版的 `LocalRemoteServer` 對齊，所以手機頁可以直接共用。

| 方法 | 路徑 | 說明 |
|---|---|---|
| GET | `/api/v1/state` | 目前狀態：`playing` / `position` / `current` / `next` / `queueSize` / `random` / `restartToken` / `musicVolume` / `vocalMode` / `equalizer` / `mode` |
| GET | `/api/v1/server` | 這台機器是誰：`host` / `address` / `phoneUrl` / `mode` / `interfaces` |
| GET | `/api/v1/songs?q=&page=&pageSize=` | 搜尋本地曲庫 |
| GET | `/api/v1/hot?page=&pageSize=` | 首頁列表 |
| GET/POST | `/api/v1/queue` | 取已點清單 / 點歌（`{"songId":"..."}`） |
| DELETE | `/api/v1/queue/:id` | 從清單移除 |
| PATCH | `/api/v1/queue/:id` | 置頂 |
| POST | `/api/v1/player/actions` | `pause` / `resume` / `next` / `prev` / `replay` / `stop` |
| PATCH | `/api/v1/player/audio` | `musicVolume` / `vocalMode` |
| PATCH | `/api/v1/player/equalizer` | `enabled` / `preset` / `levels` |
| POST | `/api/v1/library/rescan` | 重新掃描曲庫 |
| POST | `/api/v1/shutdown` | 關閉播放端：停播放器 → 關狀態列視窗（依 `bar.pid`）→ 後端結束 |
| POST | `/api/v1/player/events` | `/tv` 回報 `ended` / `time`（瀏覽器模式用） |
| GET | `/media/:id` | 影片串流（支援 Range） |
| GET | `/` | 手機點歌頁 |
| GET | `/tv` | 播放頁（瀏覽器模式） |
| GET | `/bar` | 頂部狀態列頁面 |

**沒有任何認證**，只適合家用內網。

---

## 十、疑難排解

| 現象 | 原因 / 處理 |
|---|---|
| 手機連不上、電腦可以 | 手機跟電腦不同網段；或路由器開「AP 隔離／訪客網路」。狀態列上的 IP 必須是手機打得開的那個 |
| 手機連不上（同網段也一樣） | **Windows 防火牆擋住 node.exe** —— 見下方說明，先跑 `allow-firewall.ps1` |
| 狀態列顯示「未取得區網 IP」 | 這台電腦沒拿到 DHCP；或 `publicHost` 設錯 |
| 8765 被佔用 | 舊的播放端還開著；`netstat -ano \| findstr :8765` 找 PID 後關掉 |

### 手機點歌視窗（狀態列上的黃色網址）

按狀態列上的**黃色手機網址** → 用 Edge/Chrome 開一個**手機大小**的視窗（預設 480×960）放在
**螢幕右上角**，可以直接在電腦上點歌，不必拿手機。

```json
"phoneWidth": 480,
"phoneHeight": 960
```

- 由 `open-phone.ps1` 執行：開 `--app` 視窗後用 `SetWindowPos` 擺位置（Edge 的
  `--window-size/--window-position` 吃 DIP，125% 縮放下會對不上）
- 每次用獨立暫存 profile，不會併進既有視窗

### 視窗模式：full / mini

`config.json` 的 `windowMode` 控制畫面大小：

| 值 | 行為 |
|---|---|
| `"full"` | 狀態列貼螢幕頂端，影片鋪滿整個工作區（電視用法） |
| `"mini"`（**預設**） | 固定大小的視窗（640×480），不置頂，可跟其他程式並排（桌面用法） |

```json
"windowMode": "mini",
"miniWidth": 640,
"miniHeight": 480,
"miniX": 40,
"miniY": 40
```

- `miniX` / `miniY` 留空 = 自動擺在左上角往內 40px
- mini 模式下狀態列會自動精簡（隱藏手機網址、佇列、分隔線，字級縮小）
- mini 模式下 mpv **不置頂**，狀態列也不置頂，不會擋住別的視窗
- 執行中可按狀態列的 **⛶ / ▣** 隨時切換，模式會記回 `config.json`

### 雲端下載回 `code=400`（沒有 msg）

先檢查**系統時鐘**。取址請求裡的 `time`（Unix 秒）是 `sign` 的一部分：

```
sign = md5("appid=…&device=…&…&time=<timestamp>&token=…" + SDK_KEY)
```

時鐘偏差太大 → 服務端算出來的簽名對不上 → 回 **`code=400` 且 msg 是空的**（跟授權失敗長得一樣，很容易誤判）。

```
w32tm /resync
```

同步後再試。若同步過仍是 400、而**另一台機器可以**，那就是出口 IP 的授權問題（服務端綁「出口 IP + device」）。

### 手機連不上：Windows 防火牆

Windows 的允許規則是**綁執行檔路徑**的。用安裝版 Node.js 時安裝程式會自動建好規則
（`C:\Program Files\nodejs\node.exe` → Node.js JavaScript Runtime，TCP/UDP Allow）；
若臨時換成別的 node.exe（例如免安裝版），就等於一個新程式，**沒有規則 → 內網連線被擋**，
而本機 `http://localhost:8765` 照樣能開，很容易誤判成「程式沒問題」。

兩條路：
1. 用**系統安裝的 Node.js**（安裝程式已建好規則），`start.bat` 直接用它
   （所以本專案改成**只支援系統安裝的 Node.js**，不再內附 node.exe）
2. 若用的是免安裝版 node（沒有規則）→ 用**系統管理員**執行 `allow-firewall.ps1`
   （新增「TCP 8765 允許連入」，用連接埠而不是程式路徑，以後換 node 也不用重加）

> 也可以手動確認：`reg query "HKLM\SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy\FirewallRules"` 裡
> 搜 `node.exe`，看得到哪個路徑就有規則

| mpv 一閃就退 | 抓到 `v3` 版本了，換 baseline build（見第一節） |
| mpv 起來很慢 | 低階 CPU 冷啟動 100MB+ 的 mpv 要十幾秒，程式最多等 30 秒 |
| 狀態列被遮住 / 有白框 | 狀態列會強制置頂並關掉 Win11 圓角與邊框；若被其他置頂程式蓋住，先關掉那個程式 |
| 切歌沒反應（音樂繼續播） | 舊版 bug，已修；請確認跑的是最新版 |
| 點歌後沒聲音 | `player` 是 `"browser"` 時要靠 `/tv` 頁面播放，Edge 需要允許自動播放 |
| 曲庫少歌 | 檔名不是 `歌手 - 歌名`；或檔案格式不在支援清單；或根目錄填錯 |

---

## 十一、檔案結構

```
windows/
├─ start.bat            # 啟動器（檢查 node → launch.ps1 → 這裡跑後端）
├─ launch.ps1           # 等後端就緒，依播放模式開狀態列或全螢幕頁
├─ control-bar.ps1      # 把 /bar 開成「頂部、置頂、無邊框」的小視窗
├─ open-player.bat      # 瀏覽器模式用：Edge kiosk 開 /tv
├─ screen-size.ps1      # 問 Windows 主螢幕工作區與 DPI
├─ server.js            # HTTP 服務：靜態頁 + API + 影片串流(Range) + 播放編排
├─ config.example.json  # 設定範本（首次啟動複製成 config.json）
├─ cloud-cli.js         # 雲端曲庫 CLI（sync / stat / search / singer / hot / fetch）
├─ lib/
│  ├─ library.js        # 本地曲庫：掃描、檔名解析、繁簡搜尋、路徑邊界檢查
│  ├─ player-mpv.js     # mpv（JSON IPC over named pipe）
│  ├─ player-vlc.js     # VLC（每首歌一個行程 + 內建 HTTP 介面）
│  ├─ cloud.js          # 雲端曲庫：muse.db 同步 / 取址 / TS 解密
│  └─ zh_tw2s.txt       # OpenCC 繁→簡單字表
├─ public/
│  ├─ mobile/           # 手機點歌頁（與 Android 版同一份）
│  ├─ tv.html           # 播放頁 / 狀態看板（瀏覽器模式實際播放）
│  └─ bar.html          # 頂部狀態列頁面
└─ mpv/                 # （自備）mpv.exe，建議放 baseline build
```

---

## 十一點五、程式碼慣例

- **程式碼裡的字串一律英文**（console.log、錯誤訊息、API 回應、內部標籤），因為 Windows 主控台
  遇到中文會變亂碼；只有**註解**與**介面顯示文字**（public/ 底下的 HTML）可以是中文。
- 例外（保留中文當資料用）：lib/library.js 的檔名比對詞表、language 標籤、
  qualizer.preset 的預設名稱 —— 這些是跟手機頁共用的協議值。

## 十二、雲端曲庫（實驗性，已在 Windows 實測）

`lib/cloud.js` 是 Android 版那條鏈的完整複刻，每個環節都跑通過：

| 環節 | 做法 | 實測 |
|---|---|---|
| 曲庫同步 | `mconn.cherryonline.cn` login（RSA 加密 `device_id`）→ `sqlite/sync` → 簽名 URL | 200 / `authorized:true`，**440MB** gz |
| 曲庫安裝 | md5 校驗 → gunzip → `data\muse.db` | **1,036MB**，711,270 首歌 / 138,647 位歌手 |
| 查詢 | Node 內建 `node:sqlite`（不需要任何原生模組） | 中文 LIKE ~0.9s（71 萬行）、拼音 GLOB **2ms**、歌手兩段式 0.1s |
| 取址 | `GET {host}/i.php` 換 token → `GET {host}/music/do.php` 換網址，`sign=md5(參數+KEY)` | ~1.2s，回單一 `.ts`（`video/MP2T`） |
| 解密 | 512-byte header + 分段 **AES-256-ECB**（`THUNDERCRYP3` / `HHC…`） | 18.8–45.9MB，TS 同步字 100% 命中，PMT = H.264 + MP3 |

先 `cd windows`，再用附帶的 CLI 驗證：

```
node cloud-cli.js sync             # 下載/更新曲庫（440MB → 1GB）※ 手動執行，程式不會自動同步
node cloud-cli.js stat
node cloud-cli.js search 告白气球
node cloud-cli.js singer 周杰伦
node cloud-cli.js hot
node cloud-cli.js fetch 7338267    # 取址→下載→解密，成品在 data\cloud-song\
node cloud-cli.js counts           # 產生歌手歌曲數統計（3.8MB，約 15 秒，排序用）
node cloud-cli.js slim             # 瘦身 muse.db：砍掉用不到的索引/表 + VACUUM（1GB → 約 420MB）
```

想一次做完（下載最新曲庫 → 瘦身 → 重算歌手統計），**雙擊 `update-library.bat`** 就好：

- 依序執行 `sync` → `slim` → `counts`
- 任何一步失敗就停下來並提示原因（網路、磁碟空間…）
- 跑完重開 `start.bat` 即生效

注意事項：

- **同步只有手動**：程式啟動不會去連服務端更新曲庫；要更新就自己跑 `sync`
  （它會整份換掉，瘦身過的檔案會變回 1GB，跑完再 `slim` 一次即可）
- **曲庫可以瘦身**：`muse.db` 的 1GB 裡約 700MB 是 Muse App 建的複合索引，本專案用不到；
  `slim` 會丟掉它們、只留查詢需要的幾個並 `VACUUM` → **1GB → 約 420MB**，
  瘦身前會自動備份成 `muse.db.bak`
- 曲庫**只存簡體**，繁中要先過 OpenCC（`lib/zh_tw2s.txt`），否則查不到。
- 每首歌 20–75MB，解密後留在 `data\cloud-song\`，重播不再下載；
  下載到 `songs\` 的檔案與快取是**硬連結**，不會佔兩份空間。
- 授權門控在服務端（`device_id`），這裡只是複刻 App 的請求協議。
- key 與 `device_id` 來自上游公開 repo 的 `ktv_api.js` / `MuseDbSync.kt`；自行分發前請確認授權範圍。

---

## 十三、目前限制

- **雲端曲庫還沒接進 UI**：取址／解密已有（見第十二節），但手機點歌頁不會列雲端歌曲、佇列也不會自動抓
- 麥克風混音、硬體等化器屬電視盒端功能；Windows 版用系統音量
- 瀏覽器模式不能切原唱／伴唱
- 狀態列是瀏覽器視窗，第一次啟動會多花 1～2 秒
- 沒有帳號驗證，請只在內網使用














