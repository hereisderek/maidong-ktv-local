'use strict';
/**
 * Maidong KTV — Windows 播放端。
 *
 * 只做「後端 + 播放器」：HTTP 介面與 Android 版 LocalRemoteServer 相同，
 * 所以原本的手機點歌頁（/）完全不用改，重新整理就能控制這台電腦。
 *
 * 播放交給瀏覽器頁面 /tv（HTML5 <video>），不需要 mpv / VLC 之類的外部程式。
 */
const http = require('node:http');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync, spawn } = require('node:child_process');
const { URL } = require('node:url');
const { Library, loadT2S, isInside } = require('./lib/library');
const { VlcPlayer } = require('./lib/player-vlc');
const { MpvPlayer } = require('./lib/player-mpv');
const { YouTube } = require('./lib/youtube');
// 雲端曲庫需要 node:sqlite（Node 23.4+ 內建）。舊版 Node 上就整個功能停用，
// 但本機播放照常 —— 不可以因為這個模組載入失敗就讓後端起不來。
let CloudLibrary = null;
try {
  ({ CloudLibrary } = require('./lib/cloud'));
} catch (error) {
  console.error('[cloud] disabled: node:sqlite unavailable —', error.message);
  console.error('[cloud] upgrade to Node.js 24 LTS to use the cloud library');
}

const ROOT = __dirname;
const CONFIG_FILE = path.join(ROOT, 'config.json');
const EXAMPLE_FILE = path.join(ROOT, 'config.example.json');

/** 讀設定；第一次啟動時自動由 config.example.json 產生一份。 */
function loadConfig() {
  if (!fs.existsSync(CONFIG_FILE)) {
    if (fs.existsSync(EXAMPLE_FILE)) fs.copyFileSync(EXAMPLE_FILE, CONFIG_FILE);
    else fs.writeFileSync(CONFIG_FILE, JSON.stringify({ port: 8765, libraryRoots: [] }, null, 2));
    console.log('[config] created config.json — edit libraryRoots to point at your songs folder');
  }
  const cfg = JSON.parse(fs.readFileSync(CONFIG_FILE, 'utf8'));
  // 相對路徑一律以程式所在目錄為基準（雙擊 start.bat 時的工作目錄不一定是這裡）
  const abs = (p) => (path.isAbsolute(p) ? p : path.resolve(ROOT, p));
  cfg.libraryRoots = (cfg.libraryRoots || []).map(abs);
  cfg.extraRoots = (cfg.extraRoots || []).map(abs);
  // 預設的 songs\ 不存在就自動建立。只針對這個預設名稱：
  // 使用者自己填的路徑（外接硬碟、NAS）不主動建立，避免在網路磁碟上亂建目錄。
  const defaultSongs = path.join(ROOT, 'songs');
  const usesDefaultSongs = cfg.libraryRoots.length === 0 || cfg.libraryRoots.includes(defaultSongs);
  if (usesDefaultSongs && !fs.existsSync(defaultSongs)) {
    try {
      fs.mkdirSync(defaultSongs, { recursive: true });
      console.log(`[config] created ${defaultSongs} — drop songs there`);
    } catch (error) {
      console.error('[config] cannot create songs folder:', error.message);
    }
  }
  if (cfg.libraryRoots.length === 0) {
    cfg.libraryRoots = [defaultSongs];
    console.log(`[config] libraryRoots empty; using ${defaultSongs}`);
  }
  return cfg;
}

const CONFIG = loadConfig();
const PUBLIC_DIR = path.join(ROOT, 'public');
const DATA_DIR = path.resolve(ROOT, CONFIG.dataDir || 'data');
const STATE_FILE = path.join(DATA_DIR, 'state.json');

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
  '.svg': 'image/svg+xml', '.ico': 'image/x-icon', '.json': 'application/json; charset=utf-8',
  '.mp4': 'video/mp4', '.m4v': 'video/mp4', '.mkv': 'video/x-matroska',
  '.avi': 'video/x-msvideo', '.mov': 'video/quicktime',
  '.mp3': 'audio/mpeg', '.flac': 'audio/flac', '.wav': 'audio/wav',
};

// ── 區網位址 ────────────────────────────────────────────────────────────
/**
 * 虛擬網卡名稱特徵。Windows 上 vEthernet（Hyper-V 預設交換器）、WSL、Docker、
 * VMware 這些會被排在真正的網卡前面，直接取第一個位址會印出 172.20.x.x 這種
 * 只有本機能用的網段，手機掃了連不上。
 */
const VIRTUAL_ADAPTER = /(vethernet|wsl|hyper-?v|virtualbox|vmware|vmnet|docker|container|tailscale|zerotier|wireguard|loopback|bluetooth|hamachi|radmin|npcap)/i;

/**
 * 有「預設路由」的那張網卡的本機位址（= 真正有對外網路的網卡）。
 * 一台機器可能同時有 Wi-Fi 和有線、兩個都是 192.168.1.x，
 * 光看 IP 長相分不出哪個才是手機該連的，用路由表最準。
 */
let defaultRouteCache;
function defaultRouteAddress() {
  if (defaultRouteCache !== undefined) return defaultRouteCache;
  defaultRouteCache = null;
  try {
    const out = execFileSync('route', ['print', '-4'], { encoding: 'utf8', windowsHide: true, timeout: 5000 });
    for (const line of out.split(/\r?\n/)) {
      const parts = line.trim().split(/\s+/);
      // 0.0.0.0  0.0.0.0  192.168.1.1  192.168.1.138  25
      if (parts.length >= 5 && parts[0] === '0.0.0.0' && parts[1] === '0.0.0.0'
        && /^\d+\.\d+\.\d+\.\d+$/.test(parts[3])) {
        defaultRouteCache = parts[3];
        break;
      }
    }
  } catch (_) { /* 沒有 route 指令就算了，退回原本的啟發式 */ }
  return defaultRouteCache;
}

function lanScore(name, address) {
  const [a, b] = address.split('.').map(Number);
  let score = 0;
  if (VIRTUAL_ADAPTER.test(name)) score -= 100;
  if (address === defaultRouteAddress()) score += 200;        // 有對外網路的那張優先
  if (a === 192 && b === 168) score += 50;                    // 家用／小型辦公室最常見
  else if (a === 10) score += 40;
  else if (a === 172 && b >= 16 && b <= 31) score += 10;      // 私有網段，但常被 WSL/Docker 佔用
  else score += 5;
  return score;
}

/** 依「比較像真的區網」排序後的 IPv4 位址清單，第一筆用來顯示手機點歌網址。 */
function lanAddresses() {
  const found = [];
  const pinned = (CONFIG.publicHost || '').trim();       // config 可指定要對外宣告哪個 IP
  for (const [name, list] of Object.entries(os.networkInterfaces())) {
    for (const info of list || []) {
      if (info.family !== 'IPv4' || info.internal) continue;
      if (info.address.startsWith('169.254.')) continue;      // APIPA＝沒拿到 DHCP
      found.push({ name, address: info.address, score: lanScore(name, info.address) });
    }
  }
  if (pinned) {
    const match = found.find((x) => x.address === pinned);
    if (match) match.score += 1000;
  }
  return found.sort((x, y) => y.score - x.score);
}

/**
 * 手機該連的那一個位址（單一、確定的）。
 * 手機會在別的裝置上，**絕不能是 localhost / 127.0.0.1**；
 * 取不到區網 IP 時寧可回 null 讓畫面顯示警告，也不要給一個連不上的位址。
 */
function phoneAddress() {
  const pinned = (CONFIG.publicHost || '').trim();
  if (pinned) return pinned;
  const lan = lanAddresses();
  return lan.length ? lan[0].address : null;
}

// ── 曲庫 ────────────────────────────────────────────────────────────────
const t2s = loadT2S(path.join(ROOT, 'lib', 'zh_tw2s.txt'));

// 雲端曲庫（data\muse.db）：沒有這個檔案、或 Node 版本不支援 node:sqlite 時，
// 整個功能停用，不影響本機播放。
const cloud = CloudLibrary
  ? new CloudLibrary({ dbPath: path.join(DATA_DIR, 'muse.db'), cacheDir: path.join(DATA_DIR, 'cloud-song') })
  : {
    available: false,
    version: () => '',
    countsReady: () => false,
    categories: () => [],
    singersInCategory: () => [],
    countSingersInCategory: () => 0,
    songsBySinger: () => [],
    countSongsBySinger: () => 0,
    getSongById: () => null,
    ensurePlayable: async () => { throw new Error('cloud library disabled (Node.js too old)'); },
  };

// 雲端下載回來的歌放在這個資料夾（預設程式資料夾下的 songs\），並自動加進曲庫根目錄，
// 使用者在 config 裡設定的其他位置不受影響。
const CLOUD_DOWNLOAD_DIR = path.resolve(ROOT, CONFIG.cloudDownloadDir || 'songs');
const libraryRoots = CONFIG.libraryRoots.concat(CONFIG.extraRoots || []);
// songs\ 一律當曲庫根目錄（不管雲端曲庫可不可用）—— 「預設把歌放這裡」就是這個約定
if (!libraryRoots.includes(CLOUD_DOWNLOAD_DIR)) {
  try {
    fs.mkdirSync(CLOUD_DOWNLOAD_DIR, { recursive: true });
    libraryRoots.push(CLOUD_DOWNLOAD_DIR);
    console.log(`[library] songs dir: ${CLOUD_DOWNLOAD_DIR}`);
  } catch (error) {
    console.error('[library] cannot create songs dir:', error.message);
  }
}
const library = new Library(libraryRoots, t2s);

if (cloud.available) {
  console.log('[cloud] muse.db found, cloud library enabled');
  // 歌手歌曲數統計要掃 78 萬筆關聯（約 20 秒），沒檔案就在背景跑一次，跑完存檔重用
  if (!cloud.countsReady()) {
    try {
      console.log('[cloud] building singer song counts in background...');
      spawn(process.execPath, [path.join(ROOT, 'cloud-cli.js'), 'counts'], {
        cwd: ROOT, stdio: 'ignore', windowsHide: true, detached: true,
      }).unref();
    } catch (error) {
      console.error('[cloud] cannot start counts job:', error.message);
    }
  }
}
const scanned = library.scan();
console.log(`[library] ${scanned} songs, roots: ${library.roots.join(' | ')}`);
if (scanned === 0) console.log('[library] no songs found — check libraryRoots in config.json');

/**
 * 監看曲庫資料夾：新增／刪除檔案後自動重掃，不用重開或手動打 rescan。
 * fs.watch 的 recursive 在 Windows / macOS 支援；失敗（例如網路磁碟）就跳過，
 * 仍然可以用狀態列上的 ⟳ 或 POST /api/v1/library/rescan 手動重掃。
 */
function watchLibrary() {
  let timer = null;
  const schedule = () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      try {
        const count = library.scan();
        console.log(`[library] rescan: ${count} songs`);
      } catch (error) {
        console.error('[library] rescan failed:', error.message);
      }
    }, 2000);   // 複製一整批檔案時只掃一次
  };
  for (const root of library.roots) {
    try {
      fs.watch(root, { recursive: true }, schedule);
      console.log(`[library] watching ${root}`);
    } catch (error) {
      console.error(`[library] cannot watch ${root}:`, error.message);
    }
  }
}
watchLibrary();

// ── 播放引擎：mpv（首選）→ VLC（備援）→ 瀏覽器 ─────────────────────────
const PLAYER_MODE = String(CONFIG.player || 'auto').toLowerCase();   // auto | mpv | vlc | browser
const MPV_EXE = (() => {
  const candidates = [];
  if (CONFIG.mpvPath) candidates.push(path.resolve(ROOT, CONFIG.mpvPath));
  candidates.push(
    path.join(ROOT, 'mpv', 'mpv.exe'),
    'C:\\Program Files\\mpv\\mpv.exe',
    'C:\\Program Files (x86)\\mpv\\mpv.exe',
    'C:\\Program Files\\MPV Player\\mpv.exe',      // winget（shinchiro.mpv）的安裝位置
  );
  return candidates.find((p) => fs.existsSync(p)) || candidates[0];
})();
const VLC_EXE = (() => {
  const candidates = [];
  if (CONFIG.vlcPath) candidates.push(path.resolve(ROOT, CONFIG.vlcPath));
  candidates.push(
    path.join(ROOT, 'vlc', 'vlc.exe'),
    'C:\\Program Files\\VideoLAN\\VLC\\vlc.exe',
    'C:\\Program Files (x86)\\VideoLAN\\VLC\\vlc.exe',
  );
  return candidates.find((p) => fs.existsSync(p)) || candidates[0];
})();

const onTrackEnd = () => { advancePlayback(true).catch((e) => console.error('[player] advance failed', e.message)); };

// ── 畫面版面：頂部狀態列 + 影片區（兩者不重疊）──────────────────────────
// BAR_HEIGHT 用 CSS px（跟 bar.html 的版面一致），實際像素要再乘 DPI 比例。
// barHeight: 0 是「不要狀態列」，所以不能寫成 Number(x) || 48（0 會被當成沒設定）
const BAR_HEIGHT = CONFIG.barHeight === undefined || CONFIG.barHeight === null
  ? 60
  : Math.max(0, Number(CONFIG.barHeight) || 0);

/** 問 PowerShell 主螢幕的實體像素範圍與 DPI（Node 沒有內建 API）。 */
let cachedScreen = undefined;
function screenBounds() {
  if (cachedScreen !== undefined) return cachedScreen;
  cachedScreen = null;
  try {
    const out = execFileSync('powershell', [
      '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', path.join(ROOT, 'screen-size.ps1'),
    ], { encoding: 'utf8', timeout: 10000, windowsHide: true });
    const m = /(-?\d+),(-?\d+),(\d+),(\d+),(\d+)/.exec(out);
    if (m) cachedScreen = { x: +m[1], y: +m[2], width: +m[3], height: +m[4], dpi: +m[5] || 96 };
  } catch (_) { /* 拿不到就退回 --fullscreen */ }
  return cachedScreen;
}

/** 狀態列高度（狀態列視窗用 --force-device-scale-factor=1，所以 CSS px = 實體 px）。 */
function barHeightPx() {
  return BAR_HEIGHT;
}

/** 影片要鋪的矩形：狀態列佔螢幕最上面一條，影片鋪下面那塊（16:9 由 mpv 自己補黑邊）。 */
function mpvWindowRect() {
  if (CONFIG.mpvFullscreen === false) return null;
  if (CONFIG.barHeight === 0) return null;          // 想全螢幕就把 barHeight 設 0
  const b = screenBounds();
  if (!b) return null;
  const bar = barHeightPx();
  return { x: b.x, y: b.y + bar, width: b.width, height: Math.max(240, b.height - bar) };
}

const mpv = new MpvPlayer({
  exe: MPV_EXE,
  onEnd: onTrackEnd,
  // 電視用法：無邊框、不自己算 geometry —— 視窗位置交給 control-bar.ps1，
  // 它跟狀態列在同一個 DPI 環境裡，擺出來的座標才會準（Node 這邊拿到的螢幕尺寸會被 DPI 虛擬化）。
  fullscreen: false,
  borderless: CONFIG.mpvBorderless !== false,
  osc: CONFIG.mpvOsc === true,
  windowRect: null,
  // mini 模式（小視窗）不要置頂，不然會蓋住桌面其他程式
  onTop: String(CONFIG.windowMode || 'mini').toLowerCase() !== 'mini',
});
const vlc = new VlcPlayer({
  exe: VLC_EXE,
  port: CONFIG.vlcPort || 8099,
  password: CONFIG.vlcPassword || 'maidong',
  onEnd: onTrackEnd,
  // VLC 是備援：讓它自己全螢幕，頂部狀態列是置頂視窗會蓋在上面
  fullscreen: CONFIG.vlcFullscreen !== false,
});

/** 兩種播放器統一介面：{kind, play, pause, resume, seek, setVolume, setAudioTrack, setSubtitleVisible, status, stop, shutdown} */
const engines = {
  mpv: {
    kind: 'mpv',
    play: (file, options) => mpv.play(file, options),
    pause: () => mpv.pause(),
    resume: () => mpv.resume(),
    seek: (s) => mpv.seek(s),
    setVolume: (v) => mpv.setVolume(v),
    setAudioTrack: (id) => mpv.setAudioTrack(id),
    setSubtitleVisible: (visible) => mpv.setSubtitleVisible(visible),
    setOntop: (on) => mpv.setOntop(on),
    addSubtitle: (file) => mpv.addSubtitle(file),
    status: () => mpv.status(),
    stop: () => mpv.stop(),
    shutdown: () => mpv.shutdown(),
  },
  vlc: {
    kind: 'vlc',
    play: (file, options) => vlc.play(file, options),
    pause: () => vlc.pause(),
    resume: () => vlc.resume(),
    seek: (s) => vlc.seek(s),
    setVolume: (v) => vlc.setVolume(v),
    setAudioTrack: (id) => vlc.setAudioTrack(id),
    // VLC 的 HTTP 介面沒有單純的字幕開關；記在 state 裡但不生效（mpv 才有）
    setSubtitleVisible: async () => {},
    addSubtitle: async () => {},
    setOntop: async () => {},
    status: async () => {
      const st = await vlc.status();
      if (!st) return null;
      return {
        state: st.state,
        time: typeof st.time === 'number' ? st.time : 0,
        length: typeof st.length === 'number' ? st.length : 0,
        audioTracks: VlcPlayer.audioTracks(st),
      };
    },
    stop: () => vlc.stop(),
    shutdown: () => vlc.shutdown(),
  },
};

let engine = null;          // null = 瀏覽器模式
let engineKind = 'browser';

async function initEngine() {
  if (PLAYER_MODE === 'browser') { engineKind = 'browser'; return; }
  if (PLAYER_MODE === 'mpv' || PLAYER_MODE === 'auto') {
    if (mpv.available) {
      try {
        await mpv.start();
        engine = engines.mpv;
        engineKind = 'mpv';
        // mpv 的 sub-visibility 預設是 true，這裡先關掉，等使用者按 CC 才開
        await mpv.setSubtitleVisible(state.subtitleVisible).catch(() => {});
        console.log(`[player] mode: mpv (${MPV_EXE})`);
        return;
      } catch (error) { console.log(`[player] mpv unavailable: ${error.message}`); }
    } else {
      console.log(`[player] mpv not found: ${MPV_EXE}`);
    }
    if (PLAYER_MODE === 'mpv') { engineKind = 'browser'; console.log('[player] mpv requested but failed to start; using browser'); return; }
  }
  if (vlc.available) { engine = engines.vlc; engineKind = 'vlc'; console.log(`[player] mode: VLC (${VLC_EXE})`); return; }
  engineKind = 'browser';
  console.log(`[player] mode: browser (no mpv / ${VLC_EXE})`);
}

// ── 播放狀態（持久化到 data/state.json）──────────────────────────────────
const DEFAULT_EQ = {
  enabled: false,
  preset: '标准',
  globalMix: false,
  minDb: -12,
  maxDb: 12,
  presets: ['标准', '流行', '摇滚', '人声', '关闭'],
  bands: [
    { label: '60', level: 0 }, { label: '230', level: 0 }, { label: '910', level: 0 },
    { label: '3600', level: 0 }, { label: '14000', level: 0 },
  ],
};

const state = {
  queue: [],          // 已點清單，queue[0] 為正在播放的點播歌曲
  randomId: null,     // 正在播放的公放（隨機）歌曲 id —— 隨機歌曲不進 queue
  playing: false,
  position: 0,
  autoNext: CONFIG.autoNext !== false,   // 自然播完後自動接下一首／進公放
  musicVolume: 85,
  micVolume: 70,
  vocalMode: 'accompany',
  subtitleVisible: false,  // CC 字幕開關（mpv 的 sub-visibility），預設關閉
  equalizer: JSON.parse(JSON.stringify(DEFAULT_EQ)),
};

/** 從本地曲庫隨機挑一首（盡量不要跟剛播完的那首重複）。 */
function pickRandomSong(avoidId = null) {
  const songs = library.songs;
  if (!songs.length) return null;
  const pool = songs.filter((song) => song.id !== avoidId);
  const list = pool.length ? pool : songs;
  return list[Math.floor(Math.random() * list.length)];
}

/**
 * 只有「設定」會被記住；播放 session（已點清單、正在播的公放歌）每次啟動都從乾淨的狀態開始。
 * 這樣重開之後不會出現「上一輪的歌還掛在狀態列、但那首其實沒在播」的假象。
 */
// CC 不放進持久化：每次啟動都回到「關閉」，要開自己按 CC
const PERSISTED_KEYS = ['musicVolume', 'micVolume', 'vocalMode', 'autoNext', 'equalizer'];

function loadState() {
  state.queue = [];
  state.randomId = null;
  state.playing = false;
  state.position = 0;
  try {
    const saved = JSON.parse(fs.readFileSync(STATE_FILE, 'utf8'));
    for (const key of PERSISTED_KEYS) {
      if (saved[key] !== undefined) state[key] = saved[key];
    }
    state.equalizer = { ...DEFAULT_EQ, ...(saved.equalizer || {}) };
  } catch (_) { /* 第一次啟動 */ }
}

function saveState() {
  try {
    fs.mkdirSync(DATA_DIR, { recursive: true });
    const snapshot = {};
    for (const key of PERSISTED_KEYS) snapshot[key] = state[key];
    fs.writeFileSync(STATE_FILE, JSON.stringify(snapshot, null, 2), 'utf8');
  } catch (error) { console.error('[state] save failed', error.message); }
}

function publicSong(song) {
  if (!song) return null;
  const { id, title, singer, language, category, remote } = song;
  return { id, title, singer, language: language || '', category: category || 'local', remote: !!remote };
}

/**
 * 目前正在播的歌。
 * 公放曲目優先於已點清單——公放在播時即使使用者已經點歌，
 * 也要等這首播完才切進點歌（與 Android 一致）。
 */
function currentSong() {
  if (state.randomId) return library.get(state.randomId);
  return state.queue[0] || null;
}

// ── 播放控制（原生模式由 mpv／VLC 執行，瀏覽器模式交給 /tv 頁面）────────
async function startCurrent() {
  const song = currentSong();
  state.position = 0;
  if (!song) { state.playing = false; return; }
  if (!engine) { state.playing = true; return; }
  const full = library.get(song.id);
  if (!full) { state.playing = false; return; }
  // 外部 MP3 伴奏**一律**載入（VLC 用 --input-slave、mpv 用 audio-add），
  // 之後用音軌切換決定要聽原唱還是伴奏 —— 這樣切換不用重開檔案、不會重播。
  const accompaniment = full.accompanimentPath || null;
  try {
    await engine.play(full.path, { accompaniment, volume: state.musicVolume });
    state.playing = true;
    await applyAudioMode(song);
    const subFile = findSubtitleFor(full.path, song.title);
    if (subFile) await engine.addSubtitle(subFile).catch(() => {});
    await engine.setSubtitleVisible(state.subtitleVisible).catch(() => {});
  } catch (error) {
    console.error('[player] playback failed', error.message);
    state.playing = false;
  }
}

// ── 字幕檔比對 ──────────────────────────────────────────────────────────
// 檔名常常跟影片不完全一樣（`至少相擁不錯.srt` vs `至少相擁沒錯.mp4`、
// `..._aligned.srt` vs `..._KTV_withMV.mp4`），mpv 內建的 sub-auto 配不上，
// 所以自己比對：去掉版本標記與標點後，做「包含」或 edit distance <= 2 的寬鬆比對。
const SUB_EXT = new Set(['.srt', '.ass', '.ssa', '.vtt']);

function normForMatch(text) {
  return String(text || '')
    .replace(/\.[^.]+$/, '')
    .replace(/(ktv|withmv|nomv|aligned|trimmed|伴奏|純伴奏|纯伴奏|原唱|人聲|人声|雙軌|双轨)/gi, '')
    .replace(/[^\p{L}\p{N}]/gu, '')
    .toLowerCase();
}

function editDistance(a, b) {
  const m = a.length; const n = b.length;
  if (!m) return n; if (!n) return m;
  let prev = Array.from({ length: n + 1 }, (_, j) => j);
  for (let i = 1; i <= m; i++) {
    const cur = [i];
    for (let j = 1; j <= n; j++) {
      cur[j] = Math.min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1));
    }
    prev = cur;
  }
  return prev[n];
}

/** 找同一資料夾裡最像這首歌的字幕檔，找不到回 null。 */
function findSubtitleFor(videoPath, title) {
  try {
    const dir = path.dirname(videoPath);
    const wants = [normForMatch(title), normForMatch(path.basename(videoPath))].filter(Boolean);
    if (!wants.length) return null;
    let best = null;
    let bestDistance = Infinity;
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      if (!entry.isFile()) continue;
      const ext = path.extname(entry.name).toLowerCase();
      if (!SUB_EXT.has(ext)) continue;
      const candidate = normForMatch(entry.name);
      if (!candidate) continue;
      for (const want of wants) {
        if (candidate === want || candidate.includes(want) || want.includes(candidate)) {
          return path.join(dir, entry.name);
        }
        const distance = editDistance(candidate, want);
        if (distance <= 2 && distance < bestDistance) {
          bestDistance = distance;
          best = path.join(dir, entry.name);
        }
      }
    }
    return best;
  } catch (_) { return null; }
}

// ── 切歌／續播（對齊 Android 版 advancePlayback 的語意）─────────────────
/**
 * 切歌與續播的統一入口。`fromCompletion` 表示是不是「自然播完」：
 *   - 點歌清單還有歌            → 播下一首
 *   - 點歌清單空了（最後一首）  → 進公放：隨機播一首本地歌
 *   - 公放在播                  → 接著下一首隨機歌
 *   - 手動模式（autoNext=false）自然播完 → 停在待機
 * 公放歌曲**不進**已點清單；點歌會立刻打斷公放、切到已點的那首（見 POST /api/v1/queue）。
 */
async function advancePlayback(fromCompletion) {
  const previous = currentSong();

  // 1) 公放曲目在播
  if (state.randomId) {
    if (fromCompletion && !state.autoNext) { await stopPlayback(); return; }
    if (state.queue.length) {                 // 邊界情況：已點清單有歌就直接接過去
      state.randomId = null;
      await startCurrent();
      saveState();
      return;
    }
    await playRandom({ avoidId: state.randomId });
    return;
  }

  // 2) 什麼都沒在播
  if (!state.queue.length) {
    if (fromCompletion && state.autoNext) { await playRandom(); return; }
    await stopPlayback();
    return;
  }

  // 3) 點播中：這首離開已點清單（不管是播完還是被切掉）
  state.queue.shift();
  state.position = 0;

  if ((!fromCompletion || state.autoNext) && state.queue.length) {
    await startCurrent();
    saveState();
    return;
  }
  if (fromCompletion && state.autoNext) {     // 最後一首自然播完 → 進公放
    await playRandom({ avoidId: previous && previous.id });
    saveState();
    return;
  }
  if (!fromCompletion) {                      // 在最後一首按切歌 → 進公放
    await playRandom({ avoidId: previous && previous.id });
    saveState();
    return;
  }
  // 手動模式自然播完：停在待機
  await stopPlayback();
}

/** 播一首隨機本地歌（公放）。 */
async function playRandom({ avoidId = null } = {}) {
  const pick = pickRandomSong(avoidId);
  if (!pick) { await stopPlayback(); return false; }
  state.randomId = pick.id;
  console.log(`[random] public-play ${pick.singer ? pick.singer + ' - ' : ''}${pick.title}`);
  await startCurrent();
  saveState();
  return true;
}

/** 停止播放並回到待機（一定要真的把播放器停掉，不能只改狀態）。 */
async function stopPlayback() {
  state.randomId = null;
  state.playing = false;
  state.position = 0;
  if (engine) await engine.stop().catch(() => {});
  saveState();
}

/** 原生模式：每秒同步播放器狀態（時間／播放中）。播完由播放器的結束事件處理。 */
async function syncPlayer() {
  if (!engine) return;
  if (!state.queue.length && !state.randomId) return;
  const st = await engine.status();
  if (!st) return;
  state.position = typeof st.time === 'number' ? st.time : 0;
  state.duration = typeof st.length === 'number' ? st.length : 0;
  if (st.state === 'playing') state.playing = true;
  else if (st.state === 'paused') state.playing = false;
}
setInterval(() => { syncPlayer().catch(() => {}); }, 1000);

/**
 * 依 vocalMode 切換音軌 —— **不重開檔案、不重播**。
 *
 * 檔案可能有兩種情況：
 *   1. 雙音軌影片（原唱／伴奏各一條 AAC）：直接切 audio_track
 *   2. 單音軌影片 + 旁邊一個 _純伴奏.mp3：mp3 當 slave 載入後會排在最後一條音軌
 * 開檔時一律把伴奏載進來，這裡只負責選對那一條。
 */
async function applyAudioMode(song) {
  if (!engine || !song) return;
  const full = library.get(song.id);
  if (!full) return;

  let status = await engine.status();
  let tracks = status?.audioTracks || [];
  // 剛開檔的瞬間音軌清單可能還沒就緒，等一下子
  for (let i = 0; i < 10 && tracks.length === 0; i++) {
    await new Promise((resolve) => setTimeout(resolve, 300));
    status = await engine.status();
    tracks = status?.audioTracks || [];
  }
  if (!tracks.length) return;                     // 完全沒有音軌就沒得切

  const wantAccompany = state.vocalMode === 'accompany';
  // 外部伴奏的 codec 在 VLC 是「MPEG Audio layer 3」、在 mpv 是「mp3」
  const slaveTrack = full.accompanimentPath
    ? tracks.find((t) => /mp3|mpeg audio layer 3|mpeg-1 layer 3/i.test(String(t.codec || '')))
    : null;

  let target;
  if (wantAccompany) {
    target = slaveTrack ? slaveTrack.id
      : (CONFIG.audioTrackAccompany || (tracks.length > 1 ? tracks[1].id : tracks[0].id));
  } else {
    target = CONFIG.audioTrackOriginal || tracks[0].id;
  }
  if (target === undefined || target === null) return;
  await engine.setAudioTrack(target).catch(() => {});
}

/**
 * 把一首本機曲庫的歌加進已點清單（點歌 / 雲端下載完成後共用）。
 * 回傳 queueSize（不含正在播的那首）。
 */
async function enqueueSong(song) {
  const idle = !state.randomId && !state.playing && state.queue.length === 0;
  if (!state.queue.some((s) => s.id === song.id)) state.queue.push(publicSong(song));
  if (state.randomId) {
    // 點歌打斷公放中的隨機歌：直接切到已點的那首
    state.randomId = null;
    state.position = 0;
    await startCurrent();
  } else if (idle) {
    await startCurrent();
  }
  saveState();
  return state.randomId ? state.queue.length : Math.max(state.queue.length - 1, 0);
}

// ── 雲端歌曲下載（取址 → 下載 → 解密 → 存進 songs\ → 進佇列）─────────────
const cloudJobs = new Map();
let cloudJobSeq = 0;

function startCloudOrder(song) {
  const id = `j${++cloudJobSeq}`;
  const job = {
    id, songId: song.id, title: song.name, singer: song.singer_names || '',
    status: 'downloading', progress: 0, startedAt: Date.now(),
  };
  cloudJobs.set(id, job);
  // 只留最近 20 筆
  while (cloudJobs.size > 20) cloudJobs.delete(cloudJobs.keys().next().value);

  (async () => {
    try {
      const cached = await cloud.ensurePlayable(song, {
        onProgress: (pct, phase) => { job.progress = Number(pct) || 0; if (phase) job.phase = phase; },
      });
      const ext = path.extname(cached.path) || '.ts';
      const base = `${song.singer_names || '未知歌手'} - ${song.name}`
        .replace(/[\\/:*?"<>|\r\n]/g, '_').slice(0, 120);
      const dest = path.join(CLOUD_DOWNLOAD_DIR, base + ext);
      // 優先用硬連結：快取與曲庫指向同一份資料，不會佔兩倍空間（同一個磁碟才行）。
      // 跨磁碟或不支援硬連結時才退回複製。
      if (!fs.existsSync(dest)) {
        try {
          fs.linkSync(cached.path, dest);
        } catch (_) {
          fs.copyFileSync(cached.path, dest);
        }
      }
      library.scan();
      const rel = path.relative(CLOUD_DOWNLOAD_DIR, dest).split(path.sep).join('/');
      const local = library.get('local:' + rel);
      if (!local) throw new Error('downloaded file not indexed');
      job.progress = 100;
      job.queueSize = await enqueueSong(local);
      job.status = 'done';
      job.file = rel;
      console.log(`[cloud] ordered ${base}${ext}`);
    } catch (error) {
      job.status = 'failed';
      job.error = error.message;
      console.error('[cloud] order failed:', error.message);
    } finally {
      job.finishedAt = Date.now();
    }
  })();

  return job;
}

// ── YouTube 資料源（yt-dlp 搜尋 → 下載 → 存進 songs\ → 進佇列）──────────
// 開關存在 config.json 的 youtube.enabled，手機「云点播」頁可以直接切換（即時生效、不用重開）。
const YT_CONFIG = CONFIG.youtube || {};
const youtube = new YouTube({
  root: ROOT, ytDlpPath: YT_CONFIG.ytDlpPath || 'yt-dlp\\yt-dlp.exe',
  maxHeight: YT_CONFIG.maxHeight || 720, format: YT_CONFIG.format || '',
});
let youtubeEnabled = YT_CONFIG.enabled === true;
console.log(`[youtube] ${youtubeEnabled ? 'enabled' : 'disabled'}, yt-dlp ${youtube.available ? 'found' : 'NOT found'}`);

function setYoutubeEnabled(enabled) {
  youtubeEnabled = !!enabled;
  try {
    const raw = JSON.parse(fs.readFileSync(CONFIG_FILE, 'utf8'));
    raw.youtube = { ...(raw.youtube || {}), enabled: youtubeEnabled };
    fs.writeFileSync(CONFIG_FILE, JSON.stringify(raw, null, 2), 'utf8');
  } catch (error) {
    console.error('[youtube] cannot persist setting:', error.message);
  }
}

// 影片 id → 已下載的檔名（相對 songs\），點第二次直接進佇列、不重抓
const YT_INDEX_FILE = path.join(DATA_DIR, 'youtube-index.json');
function loadYtIndex() {
  try { return JSON.parse(fs.readFileSync(YT_INDEX_FILE, 'utf8')); } catch (_) { return {}; }
}
function saveYtIndex(index) {
  try {
    fs.mkdirSync(DATA_DIR, { recursive: true });
    fs.writeFileSync(YT_INDEX_FILE, JSON.stringify(index, null, 2), 'utf8');
  } catch (error) { console.error('[youtube] cannot save index:', error.message); }
}

const youtubeJobs = new Map();
let youtubeJobSeq = 0;

function startYoutubeOrder({ id, title, channel }) {
  const job = {
    id: `y${++youtubeJobSeq}`, videoId: id, title, singer: channel || 'YouTube',
    status: 'downloading', progress: 0, startedAt: Date.now(),
  };
  youtubeJobs.set(job.id, job);
  while (youtubeJobs.size > 20) youtubeJobs.delete(youtubeJobs.keys().next().value);

  (async () => {
    try {
      const index = loadYtIndex();
      let local = null;
      if (index[id]) {
        library.scan();
        local = library.get('local:' + index[id]);
      }
      if (!local) {
        // 先用 yt-<id> 這個暫名下載，完成後改成「頻道 - 標題」（檔名裡的「_」會被曲庫當版本標記，要換掉）
        const tmpBase = `yt-${id}`;
        const downloaded = await youtube.download(id, CLOUD_DOWNLOAD_DIR, tmpBase, {
          onProgress: (pct) => { job.progress = pct; },
        });
        const clean = (text) => String(text || '').replace(/[\\/:*?"<>|\r\n_]/g, ' ').replace(/\s+/g, ' ').trim();
        const base = `${clean(channel) || 'YouTube'} - ${clean(title) || id}`.slice(0, 120).trim();
        const ext = path.extname(downloaded);
        let dest = path.join(CLOUD_DOWNLOAD_DIR, base + ext);
        for (let n = 2; fs.existsSync(dest) && dest !== downloaded; n++) {
          dest = path.join(CLOUD_DOWNLOAD_DIR, `${base} (${n})${ext}`);
        }
        if (dest !== downloaded) fs.renameSync(downloaded, dest);
        library.scan();
        const rel = path.relative(CLOUD_DOWNLOAD_DIR, dest).split(path.sep).join('/');
        local = library.get('local:' + rel);
        if (!local) throw new Error('downloaded file not indexed');
        index[id] = rel;
        saveYtIndex(index);
      }
      job.progress = 100;
      job.queueSize = await enqueueSong(local);
      job.status = 'done';
      console.log(`[youtube] ordered ${local.title}`);
    } catch (error) {
      job.status = 'failed';
      job.error = error.message;
      console.error('[youtube] order failed:', error.message);
    } finally {
      job.finishedAt = Date.now();
    }
  })();
  return job;
}

// ── HTTP ────────────────────────────────────────────────────────────────
function json(res, data, status = 200) {
  const body = JSON.stringify(data);
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
    'Content-Length': Buffer.byteLength(body),
  });
  res.end(body);
}

function readBody(req) {
  return new Promise((resolve) => {
    let raw = '';
    req.on('data', (chunk) => { raw += chunk; if (raw.length > 1e6) req.destroy(); });
    req.on('end', () => {
      if (!raw) return resolve({});
      try { resolve(JSON.parse(raw)); } catch (_) { resolve({}); }
    });
  });
}

function serveStatic(res, filePath) {
  fs.stat(filePath, (err, stat) => {
    if (err || !stat.isFile()) { res.writeHead(404); res.end('Not found'); return; }
    res.writeHead(200, {
      'Content-Type': MIME[path.extname(filePath).toLowerCase()] || 'application/octet-stream',
      'Content-Length': stat.size,
      'Cache-Control': 'no-store',   // 手機頁改版要立刻生效，別讓瀏覽器留舊版
    });
    fs.createReadStream(filePath).pipe(res);
  });
}

/** 影片串流，支援 Range（拖動進度條要用）。 */
function serveMedia(req, res, filePath) {
  fs.stat(filePath, (err, stat) => {
    if (err || !stat.isFile()) { json(res, { ok: false, error: 'file not found' }, 404); return; }
    const type = MIME[path.extname(filePath).toLowerCase()] || 'application/octet-stream';
    const range = req.headers.range;
    if (!range) {
      res.writeHead(200, { 'Content-Type': type, 'Content-Length': stat.size, 'Accept-Ranges': 'bytes' });
      fs.createReadStream(filePath).pipe(res);
      return;
    }
    const m = /bytes=(\d*)-(\d*)/.exec(range);
    let start = m && m[1] ? parseInt(m[1], 10) : 0;
    let end = m && m[2] ? parseInt(m[2], 10) : stat.size - 1;
    if (Number.isNaN(start) || Number.isNaN(end) || start > end || start >= stat.size) {
      res.writeHead(416, { 'Content-Range': `bytes */${stat.size}` });
      res.end();
      return;
    }
    end = Math.min(end, stat.size - 1);
    res.writeHead(206, {
      'Content-Type': type,
      'Content-Range': `bytes ${start}-${end}/${stat.size}`,
      'Accept-Ranges': 'bytes',
      'Content-Length': end - start + 1,
    });
    fs.createReadStream(filePath, { start, end }).pipe(res);
  });
}

async function handleApi(req, res, url) {
  const { pathname } = url;
  const q = url.searchParams;

  if (pathname === '/api/v1/state' && req.method === 'GET') {
    const cur = currentSong();
    const random = !!state.randomId;
    return json(res, {
      ok: true,
      playing: state.playing,
      position: state.position,
      current: publicSong(cur),
      // 公放在播時，整個已點清單都還沒開始播
      next: publicSong(random ? state.queue[0] : state.queue[1]),
      queueSize: random ? state.queue.length : Math.max(state.queue.length - 1, 0),
      random,
      autoNext: state.autoNext,
      musicVolume: state.musicVolume,
      micVolume: state.micVolume,
      vocalMode: state.vocalMode,
      equalizer: state.equalizer,
      mode: engineKind,
      restartToken: state.restartToken || 0,
      subtitleVisible: state.subtitleVisible !== false,
      windowMode: String(CONFIG.windowMode || 'mini').toLowerCase(),
      server: 'windows',
    });
  }

  // 這台播放端自己是誰：讓 /tv 與手機頁可以明示「這個 IP 控制這台」
  if (pathname === '/api/v1/server' && req.method === 'GET') {
    const address = phoneAddress();
    return json(res, {
      ok: true,
      host: os.hostname(),
      port: CONFIG.port,
      address,                                             // 手機該連的唯一位址（取不到就是 null）
      primary: address,                                    // 舊欄位，保留相容
      phoneUrl: address ? `http://${address}:${CONFIG.port}/` : null,
      mode: engineKind,
      interfaces: lanAddresses().map((x) => ({ address: x.address, name: x.name })),
    });
  }

  // ── 雲端曲庫：分類 → 歌手 → 歌曲（唯讀瀏覽）──────────────────────────
  if (pathname === '/api/v1/cloud/status' && req.method === 'GET') {
    if (!cloud.available) return json(res, { ok: true, available: false });
    try {
      return json(res, { ok: true, available: true, version: cloud.version() });
    } catch (error) {
      return json(res, { ok: false, available: true, error: error.message }, 500);
    }
  }

  if (pathname === '/api/v1/cloud/categories' && req.method === 'GET') {
    if (!cloud.available) return json(res, { ok: false, error: 'cloud library not available' }, 404);
    try {
      const rows = cloud.categories();
      const categories = rows
        .filter((row) => row.area || row.type)
        .map((row) => ({
          area: row.area || '',
          type: row.type || '',
          label: `${row.area || ''}${row.type || ''}`,
          count: row.n,
        }));
      return json(res, { ok: true, categories });
    } catch (error) {
      console.error('[cloud] categories failed:', error.message);
      return json(res, { ok: false, error: error.message }, 500);
    }
  }

  if (pathname === '/api/v1/cloud/singers' && req.method === 'GET') {
    if (!cloud.available) return json(res, { ok: false, error: 'cloud library not available' }, 404);
    try {
      const area = url.searchParams.get('area') || '';
      const type = url.searchParams.get('type') || '';
      const page = Math.max(1, Number(url.searchParams.get('page')) || 1);
      const pageSize = Math.min(60, Math.max(1, Number(url.searchParams.get('pageSize')) || 30));
      const rawSort = url.searchParams.get('sort') || 'hot';
      const countsReady = cloud.countsReady();
      const wanted = ['hot', 'songs', 'name'].includes(rawSort) ? rawSort : 'hot';
      const sort = (wanted === 'songs' && !countsReady) ? 'hot' : wanted;
      const keyword = (url.searchParams.get('q') || '').trim();
      const total = cloud.countSingersInCategory({ area, type, keyword });
      const singers = cloud.singersInCategory({ area, type, sort, keyword, offset: (page - 1) * pageSize, limit: pageSize });
      return json(res, { ok: true, page, pageSize, sort, countsReady, keyword, total, singers });
    } catch (error) {
      console.error('[cloud] singers failed:', error.message);
      return json(res, { ok: false, error: error.message }, 500);
    }
  }

  const singerSongsMatch = pathname.match(/^\/api\/v1\/cloud\/singers\/([^/]+)\/songs$/);
  if (singerSongsMatch && req.method === 'GET') {
    if (!cloud.available) return json(res, { ok: false, error: 'cloud library not available' }, 404);
    try {
      const singerId = decodeURIComponent(singerSongsMatch[1]);
      const page = Math.max(1, Number(url.searchParams.get('page')) || 1);
      const pageSize = Math.min(60, Math.max(1, Number(url.searchParams.get('pageSize')) || 30));
      const total = cloud.countSongsBySinger(singerId);
      const songs = cloud.songsBySinger(singerId, { offset: (page - 1) * pageSize, limit: pageSize });
      return json(res, { ok: true, page, pageSize, total, songs });
    } catch (error) {
      console.error('[cloud] singer songs failed:', error.message);
      return json(res, { ok: false, error: error.message }, 500);
    }
  }

  // 雲端歌曲點歌：背景取址→下載→解密→存進 songs\→進佇列
  const cloudOrderMatch = pathname.match(/^\/api\/v1\/cloud\/songs\/([^/]+)\/order$/);
  if (cloudOrderMatch && req.method === 'POST') {
    if (!cloud.available) return json(res, { ok: false, error: 'cloud library not available' }, 404);
    const song = cloud.getSongById(decodeURIComponent(cloudOrderMatch[1]));
    if (!song) return json(res, { ok: false, error: 'song not found' }, 404);
    const job = startCloudOrder(song);
    return json(res, { ok: true, job });
  }

  // ── YouTube（云点播）──────────────────────────────────────────────────
  if (pathname === '/api/v1/youtube/status' && req.method === 'GET') {
    return json(res, { ok: true, enabled: youtubeEnabled, available: youtube.available });
  }
  if (pathname === '/api/v1/youtube/enabled' && req.method === 'POST') {
    const body = await readBody(req);
    setYoutubeEnabled(body.enabled === true);
    console.log(`[youtube] ${youtubeEnabled ? 'enabled' : 'disabled'} by remote`);
    return json(res, { ok: true, enabled: youtubeEnabled, available: youtube.available });
  }
  if (pathname.startsWith('/api/v1/youtube/') && !youtubeEnabled) {
    return json(res, { ok: false, error: 'YouTube 云点播已关闭' }, 403);
  }
  if (pathname === '/api/v1/youtube/search' && req.method === 'GET') {
    const keyword = (q.get('q') || '').trim();
    if (!keyword) return json(res, { ok: true, songs: [] });
    if (!youtube.available) return json(res, { ok: false, error: '找不到 yt-dlp，请放到 yt-dlp\\yt-dlp.exe' }, 503);
    try {
      const suffix = String(YT_CONFIG.searchSuffix || '').trim();
      const songs = await youtube.search(suffix ? `${keyword} ${suffix}` : keyword, YT_CONFIG.maxResults || 15);
      return json(res, { ok: true, songs });
    } catch (error) {
      return json(res, { ok: false, error: error.message }, 502);
    }
  }
  if (pathname === '/api/v1/youtube/order' && req.method === 'POST') {
    const body = await readBody(req);
    if (!YouTube.isVideoId(body.id)) return json(res, { ok: false, error: 'invalid video id' }, 400);
    if (!youtube.available) return json(res, { ok: false, error: '找不到 yt-dlp' }, 503);
    const running = [...youtubeJobs.values()].find((j) => j.videoId === body.id && j.status === 'downloading');
    const job = running || startYoutubeOrder({
      id: body.id, title: String(body.title || '').slice(0, 200), channel: String(body.channel || '').slice(0, 100),
    });
    return json(res, { ok: true, job });
  }
  if (pathname === '/api/v1/youtube/jobs' && req.method === 'GET') {
    return json(res, { ok: true, jobs: [...youtubeJobs.values()] });
  }

  if (pathname === '/api/v1/cloud/jobs' && req.method === 'GET') {
    return json(res, { ok: true, jobs: [...cloudJobs.values()] });
  }

  // 刪除本機歌曲（手機「本地」頁的 ×）：只允許刪曲庫根目錄裡的檔案
  const deleteSongMatch = pathname.match(/^\/api\/v1\/songs\/(.+)$/);
  if (deleteSongMatch && req.method === 'DELETE') {
    const id = decodeURIComponent(deleteSongMatch[1]);
    const song = library.get(id);
    if (!song || !song.path) return json(res, { ok: false, error: 'song not found' }, 404);
    if (!library.roots.some((root) => isInside(root, song.path))) {
      return json(res, { ok: false, error: 'outside library roots' }, 403);
    }
    try {
      // 正在播或已點清單裡有它 → 先停止播放並從清單移除
      const playing = currentSong();
      const isCurrent = !!(playing && playing.id === id);
      state.queue = state.queue.filter((s) => s.id !== id);
      if (state.randomId === id) state.randomId = null;
      if (isCurrent) await stopPlayback().catch(() => {});
      fs.unlinkSync(song.path);
      const count = library.scan();
      saveState();
      console.log(`[library] deleted ${song.path}`);
      return json(res, { ok: true, count });
    } catch (error) {
      console.error('[library] delete failed:', error.message);
      return json(res, { ok: false, error: error.message }, 500);
    }
  }

  if (pathname === '/api/v1/songs' && req.method === 'GET') {
    const keyword = q.get('q') || '';
    const page = Math.max(parseInt(q.get('page') || '1', 10), 1);
    const pageSize = Math.min(Math.max(parseInt(q.get('pageSize') || '20', 10), 1), 100);
    const result = library.search(keyword, (page - 1) * pageSize, pageSize);
    return json(res, {
      ok: true,
      scope: q.get('scope') || 'local',
      songs: result.songs.map(publicSong),
      hasMore: result.hasMore,
      localCount: library.songs.length,
      total: result.total,
      page,
      roots: library.roots,          // 所有曲庫根目錄
      songsDir: CLOUD_DOWNLOAD_DIR,  // 預設放歌的位置（程式資料夾下的 songs\\）
    });
  }

  if (pathname === '/api/v1/hot' && req.method === 'GET') {
    const page = Math.max(parseInt(q.get('page') || '1', 10), 1);
    const pageSize = Math.min(Math.max(parseInt(q.get('pageSize') || '10', 10), 1), 50);
    const offset = (page - 1) * pageSize;
    const slice = library.songs.slice(offset, offset + pageSize);
    return json(res, {
      ok: true, page,
      songs: slice.map(publicSong),
      hasPrevious: page > 1,
      hasMore: offset + pageSize < library.songs.length,
    });
  }

  if (pathname === '/api/v1/queue') {
    if (req.method === 'GET') return json(res, { ok: true, queue: state.queue.map(publicSong) });
    if (req.method === 'POST') {
      const body = await readBody(req);
      const song = library.get(body.songId);
      if (!song) return json(res, { ok: false, error: 'song not found' }, 404);
      const queueSize = await enqueueSong(song);
      return json(res, { ok: true, queueSize });
    }
  }

  const queueMatch = /^\/api\/v1\/queue\/(.+)$/.exec(pathname);
  if (queueMatch) {
    const id = decodeURIComponent(queueMatch[1]);
    const index = state.queue.findIndex((s) => s.id === id);
    if (index < 0) return json(res, { ok: false, error: 'song not in queue' }, 404);
    if (req.method === 'DELETE') {
      state.queue.splice(index, 1);
      if (index === 0 && !state.randomId) {
        state.position = 0;
        if (state.queue.length) await startCurrent();
        else await stopPlayback();
      }
      saveState();
      return json(res, { ok: true });
    }
    if (req.method === 'PATCH') {          // 置頂：插到下一首
      const [song] = state.queue.splice(index, 1);
      state.queue.splice(Math.min(1, state.queue.length), 0, song);
      saveState();
      return json(res, { ok: true });
    }
  }

  if (pathname === '/api/v1/player/actions' && req.method === 'POST') {
    const { action } = await readBody(req);
    if (engine) {
      // 手機頁送的是 replay（「重唱」），不是 prev
      if (action === 'replay') {
        state.restartToken = (state.restartToken || 0) + 1;
        state.position = 0; state.playing = true;
        await engine.seek(0).catch(() => {});
        await engine.resume().catch(() => {});
        saveState();
        return json(res, { ok: true, playing: true });
      }
      if (action === 'pause') { await engine.pause(); state.playing = false; }
      else if (action === 'resume' || action === 'play') { await engine.resume(); state.playing = true; }
      else if (action === 'next') { await advancePlayback(false); return json(res, { ok: true, playing: state.playing, current: publicSong(currentSong()) }); }
      else if (action === 'prev') { await engine.seek(0); state.position = 0; }
      else if (action === 'stop') { await stopPlayback(); return json(res, { ok: true, playing: state.playing }); }
      saveState();
      return json(res, { ok: true, playing: state.playing });
    }
    // 瀏覽器模式：狀態由 /tv 頁面依 state 自行播放
    if (action === 'replay') {
      state.restartToken = (state.restartToken || 0) + 1;
      state.position = 0; state.playing = true;
    }
    else if (action === 'pause') state.playing = false;
    else if (action === 'resume' || action === 'play') state.playing = true;
    else if (action === 'next') { await advancePlayback(false); return json(res, { ok: true, playing: state.playing, current: publicSong(currentSong()) }); }
    else if (action === 'prev') { state.position = 0; }
    else if (action === 'stop') { await stopPlayback(); return json(res, { ok: true, playing: state.playing }); }
    saveState();
    return json(res, { ok: true, playing: state.playing });
  }

  // 開一個「手機大小」的視窗顯示手機點歌頁（固定在螢幕右上角）
  if ((pathname === '/api/v1/open-phone' || pathname === '/api/v1/open-url') && req.method === 'POST') {
    try {
      // 透過 .vbs 隱藏啟動：直接 spawn powershell 不可靠，用 bat 又會留一個醜 console
      spawn('wscript', ['//nologo', path.join(ROOT, 'open-phone.vbs')], {
        cwd: ROOT, stdio: 'ignore', windowsHide: true, detached: true,
      }).unref();
      return json(res, { ok: true });
    } catch (error) {
      console.error('[open-phone] failed:', error.message);
      return json(res, { ok: false, error: error.message }, 500);
    }
  }


  // 視窗模式切換（full ↔ mini）：只搬現有視窗，不關掉重開
  if (pathname === '/api/v1/window/mode' && req.method === 'POST') {
    const body = await readBody(req);
    const mode = String(body.mode || '').toLowerCase() === 'mini' ? 'mini' : 'full';
    CONFIG.windowMode = mode;
    try {
      const raw = JSON.parse(fs.readFileSync(CONFIG_FILE, 'utf8'));
      raw.windowMode = mode;
      fs.writeFileSync(CONFIG_FILE, JSON.stringify(raw, null, 2), 'utf8');
    } catch (error) {
      console.error('[window] cannot persist mode:', error.message);
    }
    if (engine && engine.setOntop) await engine.setOntop(mode !== 'mini').catch(() => {});
    let detail = '';
    try {
      detail = execFileSync('powershell', ['-NoProfile', '-ExecutionPolicy', 'Bypass',
        '-File', path.join(ROOT, 'window-mode.ps1'), '-Mode', mode],
      { encoding: 'utf8', windowsHide: true, timeout: 15000, cwd: ROOT }) || '';
      console.log(`[window] switch -> ${mode}\n${detail.trim()}`);
    } catch (error) {
      console.error('[window] switch failed:', error.message);
      return json(res, { ok: false, error: error.message }, 500);
    }
    return json(res, { ok: true, mode });
  }

  // CC 字幕開關

  if (pathname === '/api/v1/player/subtitle' && req.method === 'POST') {
    const body = await readBody(req);
    state.subtitleVisible = body.visible !== false;
    if (engine) await engine.setSubtitleVisible(state.subtitleVisible).catch(() => {});
    saveState();
    return json(res, { ok: true, subtitleVisible: state.subtitleVisible });
  }

  if (pathname === '/api/v1/player/audio' && req.method === 'PATCH') {
    const body = await readBody(req);
    const beforeMode = state.vocalMode;
    if (typeof body.musicVolume === 'number') {
      state.musicVolume = Math.max(0, Math.min(100, body.musicVolume));
      if (engine) await engine.setVolume(state.musicVolume).catch(() => {});
    }
    if (body.vocalMode === 'original' || body.vocalMode === 'accompany') state.vocalMode = body.vocalMode;
    saveState();
    if (engine && state.vocalMode !== beforeMode) await applyAudioMode(currentSong());
    return json(res, { ok: true, musicVolume: state.musicVolume, vocalMode: state.vocalMode });
  }

  if (pathname === '/api/v1/player/equalizer' && req.method === 'PATCH') {
    const body = await readBody(req);
    const eq = state.equalizer;
    if (typeof body.enabled === 'boolean') eq.enabled = body.enabled;
    if (typeof body.preset === 'string') {
      eq.preset = body.preset === '关闭' ? '标准' : body.preset;
      if (body.preset === '关闭') eq.enabled = false;
      if (body.preset === '标准') eq.bands.forEach((b) => { b.level = 0; });
    }
    if (Array.isArray(body.levels)) {
      for (let i = 0; i < eq.bands.length; i++) {
        if (typeof body.levels[i] === 'number') eq.bands[i].level = body.levels[i];
      }
      eq.enabled = true;
      eq.preset = '自定义';
    }
    saveState();
    return json(res, { ok: true, equalizer: eq });
  }

  // 關機：狀態列上的 EXIT 按鈕用。一起收掉播放器、狀態列視窗與後端。
  if (pathname === '/api/v1/shutdown' && req.method === 'POST') {
    json(res, { ok: true });
    setTimeout(() => { shutdownAll().catch(() => process.exit(0)); }, 200);
    return;
  }

  // 重新掃描曲庫（新增/刪除檔案後不必重啟）
  if (pathname === '/api/v1/library/rescan' && req.method === 'POST') {
    const count = library.scan();
    return json(res, { ok: true, count, roots: library.roots });
  }

  // 播放端（/tv 頁面）回報事件
  if (pathname === '/api/v1/player/events' && req.method === 'POST') {
    const body = await readBody(req);
    if (body.type === 'ended') {
      // 瀏覽器模式播完：走同一套切歌規則（含進公放）
      await advancePlayback(true);
      return json(res, { ok: true, current: publicSong(currentSong()) });
    }
    if (body.type === 'time' && typeof body.position === 'number') {
      state.position = body.position;
      return json(res, { ok: true });
    }
    return json(res, { ok: true });
  }

  return json(res, { ok: false, error: 'Not found' }, 404);
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, `http://${req.headers.host || 'localhost'}`);
  try {
    if (url.pathname.startsWith('/api/')) return await handleApi(req, res, url);

    if (url.pathname === '/' || url.pathname === '/index.html') {
      return serveStatic(res, path.join(PUBLIC_DIR, 'mobile', 'index.html'));
    }
    if (url.pathname === '/tv') return serveStatic(res, path.join(PUBLIC_DIR, 'tv.html'));
    if (url.pathname === '/bar') return serveStatic(res, path.join(PUBLIC_DIR, 'bar.html'));

    if (url.pathname.startsWith('/media/')) {
      const id = decodeURIComponent(url.pathname.slice('/media/'.length));
      const song = library.get(id);
      if (!song) return json(res, { ok: false, error: 'file not found' }, 404);
      return serveMedia(req, res, song.path);
    }

    const safe = path.normalize(url.pathname).replace(/^([/\\])+/, '');
    const file = path.join(PUBLIC_DIR, safe);
    if (isInside(PUBLIC_DIR, file)) return serveStatic(res, file);
    res.writeHead(403); res.end('Forbidden');
  } catch (error) {
    console.error('[error]', error);
    json(res, { ok: false, error: error.message }, 500);
  }
});

(async () => {
  loadState();
  await initEngine();
  if (process.argv.includes('--selftest')) {
    console.log(`[selftest] engine = ${engineKind}`);
    console.log(`[selftest] mpv = ${mpv.available ? MPV_EXE : 'not found'}`);
    console.log(`[selftest] vlc = ${vlc.available ? VLC_EXE : 'not found'}`);
    console.log(`[selftest] library = ${library.songs.length} songs (${library.roots.join(' | ')})`);
    if (engine) await engine.shutdown().catch(() => {});
    process.exit(0);
  }
  server.listen(CONFIG.port, () => {
    const address = phoneAddress();
    if (address) {
      console.log(`[server] phone page: http://${address}:${CONFIG.port}/   (open this on your phone)`);
    } else {
      console.log('[server] no LAN IP — phone cannot connect; check Wi-Fi / Ethernet');
    }
    console.log(`[server] player page: http://localhost:${CONFIG.port}/tv   (this PC only)`);

    // 啟動就直接進公放（與 Android 一致）：已點清單是空的 + autoNext → 隨機播一首本地歌。
    // 想一開機保持安靜就設 "autoNext": false。
    if (state.autoNext && !state.queue.length && !state.randomId) {
      setTimeout(() => {
        playRandom().catch((error) => console.error('[server] startup random failed:', error.message));
      }, 600);
    }
  });
})();

for (const signal of ['SIGINT', 'SIGTERM']) {
  process.on(signal, async () => {
    if (engine) await engine.shutdown().catch(() => {});
    process.exit(0);
  });
}

/**
 * 關閉整個播放端：播放器 → 狀態列視窗 → 後端行程。
 *
 * 狀態列是另一個行程（Edge），後端關不掉它之外的方式，
 * 所以用 PowerShell 依視窗標題把它收掉。
 */
async function shutdownAll() {
  console.log('[server] shutdown requested; closing player and status bar');
  try { if (engine) await engine.shutdown(); } catch (_) {}

  // 狀態列是另一個行程：啟動時 control-bar.ps1 會把它的 PID 寫進 bar.pid，
  // 這裡直接殺 PID（比用視窗標題比對可靠，也不受中文編碼影響）。
  try {
    const pidFile = path.join(ROOT, 'bar.pid');
    if (fs.existsSync(pidFile)) {
      const pid = Number(fs.readFileSync(pidFile, 'utf8').trim());
      if (pid) process.kill(pid);
      fs.unlinkSync(pidFile);
    }
  } catch (error) {
    console.error('[server] closing status bar failed:', error.message);
  }

  setTimeout(() => process.exit(0), 600);
}


































