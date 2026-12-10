'use strict';
/**
 * YouTube 資料源（透過 yt-dlp）。
 *
 * 只做兩件事：搜尋（不下載）與下載單支影片。下載後的檔案交給 server.js 放進曲庫、
 * 進已點清單，播放仍由 mpv 播本機檔案，跟雲端曲庫（muse.db）走同一條路。
 * 不使用 shell，所有參數以陣列傳入；影片 id 必須符合 YouTube 的 11 碼格式。
 */
const fs = require('node:fs');
const path = require('node:path');
const { spawn, spawnSync } = require('node:child_process');

const VIDEO_ID = /^[A-Za-z0-9_-]{11}$/;

class YouTube {
  /**
   * @param {object} opts
   * @param {string} opts.root        程式目錄（解析相對路徑用）
   * @param {string} [opts.ytDlpPath] yt-dlp 路徑，預設 yt-dlp\yt-dlp.exe，找不到就用 PATH 裡的 yt-dlp
   * @param {number} [opts.maxHeight] 下載的最大畫面高度
   * @param {string} [opts.format]    自訂 yt-dlp -f 格式（設了就蓋過 maxHeight）
   */
  constructor({ root, ytDlpPath, maxHeight = 720, format = '' }) {
    this.maxHeight = maxHeight;
    this.format = format;
    const candidates = [];
    if (ytDlpPath) candidates.push(path.resolve(root, ytDlpPath));
    candidates.push(path.join(root, 'yt-dlp', 'yt-dlp.exe'), path.join(root, 'yt-dlp.exe'));
    this.bin = candidates.find((p) => fs.existsSync(p)) || null;
    if (!this.bin) {
      // 沒有內附就看 PATH 裡有沒有（winget / scoop 裝的）
      const probe = spawnSync('yt-dlp', ['--version'], { windowsHide: true, timeout: 8000 });
      if (!probe.error && probe.status === 0) this.bin = 'yt-dlp';
    }
  }

  get available() { return !!this.bin; }

  static isVideoId(id) { return typeof id === 'string' && VIDEO_ID.test(id); }

  /** 搜尋 YouTube，回傳 [{ id, title, channel, duration, thumbnail }]。 */
  search(query, limit = 15) {
    return new Promise((resolve, reject) => {
      if (!this.bin) return reject(new Error('找不到 yt-dlp'));
      const n = Math.min(Math.max(parseInt(limit, 10) || 15, 1), 30);
      const args = ['--flat-playlist', '--dump-json', '--no-warnings', '--ignore-errors',
        `ytsearch${n}:${query}`];
      const child = spawn(this.bin, args, { windowsHide: true });
      let out = '';
      let err = '';
      const timer = setTimeout(() => child.kill(), 30000);
      child.stdout.on('data', (d) => { out += d; });
      child.stderr.on('data', (d) => { err += d; });
      child.on('error', (e) => { clearTimeout(timer); reject(e); });
      child.on('close', () => {
        clearTimeout(timer);
        const songs = [];
        for (const line of out.split(/\r?\n/)) {
          if (!line.trim()) continue;
          try {
            const v = JSON.parse(line);
            if (!YouTube.isVideoId(v.id)) continue;
            songs.push({
              id: v.id,
              title: String(v.title || v.id),
              channel: String(v.channel || v.uploader || ''),
              duration: Number(v.duration) || 0,
              thumbnail: `https://i.ytimg.com/vi/${v.id}/mqdefault.jpg`,
            });
          } catch (_) { /* 非 JSON 行忽略 */ }
        }
        if (!songs.length && err.trim()) return reject(new Error(err.trim().split(/\r?\n/).pop()));
        resolve(songs);
      });
    });
  }

  /**
   * 下載一支影片到 destDir，檔名 `<baseName>.<ext>`。回傳最終檔案路徑。
   * onProgress(percent) 約每秒回報一次。
   */
  download(id, destDir, baseName, { onProgress } = {}) {
    return new Promise((resolve, reject) => {
      if (!this.bin) return reject(new Error('找不到 yt-dlp'));
      if (!YouTube.isVideoId(id)) return reject(new Error('invalid video id'));
      fs.mkdirSync(destDir, { recursive: true });
      const format = this.format
        || `bv*[height<=${this.maxHeight}]+ba/b[height<=${this.maxHeight}]/b`;
      const args = [
        '-f', format,
        '--merge-output-format', 'mp4',     // 合併需要 ffmpeg；沒有時 yt-dlp 會退回單檔格式
        '--no-playlist', '--no-warnings', '--newline', '--no-part',
        '-o', path.join(destDir, `${baseName}.%(ext)s`),
        '--print', 'after_move:filepath', '--no-simulate',
        '--', `https://www.youtube.com/watch?v=${id}`,
      ];
      const child = spawn(this.bin, args, { windowsHide: true });
      let filepath = '';
      let err = '';
      let lastPct = -1;
      const timer = setTimeout(() => child.kill(), 30 * 60 * 1000);
      child.stdout.on('data', (chunk) => {
        for (const line of String(chunk).split(/\r?\n/)) {
          const m = /^\[download\]\s+(\d+(?:\.\d+)?)%/.exec(line);
          if (m) {
            const pct = Math.floor(Number(m[1]));
            if (pct !== lastPct) { lastPct = pct; if (onProgress) onProgress(pct); }
          } else if (line && path.isAbsolute(line.trim())) {
            filepath = line.trim();
          }
        }
      });
      child.stderr.on('data', (d) => { err += d; });
      child.on('error', (e) => { clearTimeout(timer); reject(e); });
      child.on('close', (code) => {
        clearTimeout(timer);
        if (code === 0 && filepath && fs.existsSync(filepath)) return resolve(filepath);
        const lines = err.trim().split(/\r?\n/).filter(Boolean);
        reject(new Error(lines.length ? lines[lines.length - 1] : `yt-dlp exit ${code}`));
      });
    });
  }
}

module.exports = { YouTube };
