// Klipku - proses utama Electron.
// Menjalankan backend Python (embeddable / standalone) di 127.0.0.1 dengan port acak + token acak,
// mendukung update cepat (hot-patch ui/ + backend/ tanpa installer ulang) dengan rollback otomatis.
const { app, BrowserWindow, ipcMain, shell, dialog } = require('electron');
const { spawn } = require('child_process');
const crypto = require('crypto');
const net = require('net');
const path = require('path');
const fs = require('fs');

const SHELL_VERSION = require('../package.json').version || '1.5.0';

let backend = null;
let backendInfo = null;
let lastLog = [];
let mainWin = null;
let activePatchDir = null;
let shuttingDown = false;
let backendRestartAttempts = 0;
const MAX_BACKEND_RESTARTS = 3;

function verTuple(v) {
  const nums = String(v || '').replace(/^[vV]/, '').match(/\d+/g);
  return nums ? nums.slice(0, 4).map(Number) : [0];
}

function cmpVer(a, b) {
  const pa = verTuple(a);
  const pb = verTuple(b);
  const n = Math.max(pa.length, pb.length);
  for (let i = 0; i < n; i += 1) {
    const da = pa[i] || 0;
    const db = pb[i] || 0;
    if (da !== db) return da > db ? 1 : -1;
  }
  return 0;
}

function engineDir() {
  // Saat terpasang: <install>/resources/engine. Saat dev: <repo>/engine.
  return app.isPackaged
    ? path.join(process.resourcesPath, 'engine')
    : path.join(__dirname, '..', 'engine');
}

function patchRoot() {
  return path.join(app.getPath('appData'), 'Klipku', 'patch');
}

function clearPatchPointer() {
  try { fs.unlinkSync(path.join(patchRoot(), 'current.json')); } catch { /* abaikan */ }
}

function resolveActivePatch() {
  const root = path.resolve(patchRoot());
  const curFile = path.join(root, 'current.json');
  if (!fs.existsSync(curFile)) return null;
  try {
    const meta = JSON.parse(fs.readFileSync(curFile, 'utf-8'));
    const ver = String(meta.version || '').trim();
    const minShell = String(meta.min_shell_version || '1.5.0').trim();
    const dirName = String(meta.dir || '').trim();
    if (!ver || !dirName || dirName.includes('..') || dirName.includes('/') || dirName.includes('\\')) {
      clearPatchPointer();
      return null;
    }
    // Jika user baru memasang installer penuh dengan versi >= patch, abaikan & bersihkan pointer patch lama.
    if (cmpVer(ver, SHELL_VERSION) <= 0 || cmpVer(SHELL_VERSION, minShell) < 0) {
      clearPatchPointer();
      return null;
    }
    const dir = path.resolve(path.join(root, dirName));
    const rel = path.relative(root, dir);
    if (!rel || rel.startsWith('..') || path.isAbsolute(rel)) {
      clearPatchPointer();
      return null;
    }
    const server = path.join(dir, 'backend', 'server.py');
    const ui = path.join(dir, 'ui', 'index.html');
    if (!fs.existsSync(server) || !fs.existsSync(ui)) {
      clearPatchPointer();
      return null;
    }
    return { version: ver, dir, server, ui };
  } catch {
    clearPatchPointer();
    return null;
  }
}

function pythonBin() {
  // Windows: engine/python/python.exe. macOS: engine/python/bin/python3 (python-build-standalone).
  const eng = engineDir();
  const candidates = [
    path.join(eng, 'python', 'python.exe'),
    path.join(eng, 'python', 'bin', 'python3'),
    path.join(eng, 'python', 'bin', 'python'),
  ];
  return candidates.find((p) => fs.existsSync(p)) || candidates[0];
}

function freePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on('error', reject);
    srv.listen(0, '127.0.0.1', () => {
      const { port } = srv.address();
      srv.close(() => resolve(port));
    });
  });
}

function log(line) {
  lastLog.push(line);
  if (lastLog.length > 200) lastLog = lastLog.slice(-200);
}

async function startBackend(patch = null, previousInfo = null) {
  const eng = engineDir();
  const py = pythonBin();
  const server = patch ? patch.server : path.join(eng, 'backend', 'server.py');
  if (!fs.existsSync(py)) throw new Error(`Python tidak ditemukan: ${py}`);
  if (!fs.existsSync(server)) throw new Error(`Server backend tidak ditemukan: ${server}`);

  const port = previousInfo ? Number(new URL(previousInfo.url).port) : await freePort();
  const token = previousInfo ? previousInfo.token : crypto.randomBytes(24).toString('hex');
  const dataDir = path.join(app.getPath('appData'), 'Klipku');
  const outDir = path.join(app.getPath('videos'), 'Klipku');
  fs.mkdirSync(dataDir, { recursive: true });

  activePatchDir = patch ? patch.dir : null;
  const startedAt = Date.now();
  const proc = spawn(py, [server, '--port', String(port)], {
    cwd: path.dirname(server),
    windowsHide: true,
    env: {
      ...process.env,
      KLIPKU_TOKEN: token,
      KLIPKU_ENGINE: eng,
      KLIPKU_DATA: dataDir,
      KLIPKU_OUTPUT: outDir,
      KLIPKU_SHELL_VERSION: SHELL_VERSION,
      PYTHONUTF8: '1',
      PYTHONDONTWRITEBYTECODE: '1',
    },
  });
  backend = proc;
  proc.stdout.on('data', (d) => log(d.toString()));
  proc.stderr.on('data', (d) => log(d.toString()));
  proc.on('exit', (code) => {
    log(`[backend keluar, kode ${code}]\n`);
    const wasCurrent = backend === proc;
    if (wasCurrent) backend = null;

    // Rollback otomatis bila backend dari patch langsung crash dalam 5 detik pertama.
    if (wasCurrent && patch && code && Date.now() - startedAt < 5000) {
      log(`[rollback] patch v${patch.version} gagal dijalankan, kembali ke versi bawaan v${SHELL_VERSION}\n`);
      clearPatchPointer();
      startBackend(null)
        .then(() => {
          if (mainWin && !mainWin.isDestroyed()) {
            mainWin.loadFile(path.join(__dirname, '..', 'ui', 'index.html'));
          }
        })
        .catch((err) => log(`[rollback gagal] ${err.message}\n`));
      return;
    }

    if (!wasCurrent || shuttingDown) return;
    if (backendRestartAttempts >= MAX_BACKEND_RESTARTS) {
      log('[backend] restart otomatis dihentikan setelah beberapa kali gagal.\n');
      return;
    }

    const info = backendInfo;
    const attempt = ++backendRestartAttempts;
    const delay = Math.min(1000 * (2 ** (attempt - 1)), 5000);
    log(`[backend] mencoba restart ${attempt}/${MAX_BACKEND_RESTARTS} dalam ${delay / 1000} detik.\n`);
    setTimeout(() => {
      if (shuttingDown || backend) return;
      startBackend(patch, info)
        .then(() => {
          log('[backend] berhasil dijalankan kembali; memuat ulang tampilan.\n');
          if (mainWin && !mainWin.isDestroyed()) mainWin.reload();
          const restarted = backend;
          const resetTimer = setTimeout(() => {
            if (backend === restarted) backendRestartAttempts = 0;
          }, 10000);
          resetTimer.unref?.();
        })
        .catch((err) => log(`[backend restart gagal] ${err.message}\n`));
    }, delay);
  });

  backendInfo = previousInfo || { url: `http://127.0.0.1:${port}`, token };
  return backendInfo;
}

function stopBackend() {
  shuttingDown = true;
  if (backend && !backend.killed) {
    const p = backend;
    backend = null;
    p.kill();
  }
}

function createWindow(patch = null) {
  const uiFile = patch ? patch.ui : path.join(__dirname, '..', 'ui', 'index.html');
  const iconFile = patch && fs.existsSync(path.join(patch.dir, 'ui', 'assets', 'icon-64.png'))
    ? path.join(patch.dir, 'ui', 'assets', 'icon-64.png')
    : path.join(__dirname, '..', 'ui', 'assets', 'icon-64.png');
  const win = new BrowserWindow({
    width: 1100,
    height: 760,
    title: 'Klipku',
    backgroundColor: '#070b12',
    icon: iconFile,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  mainWin = win;
  win.setMenuBarVisibility(false);
  win.loadFile(uiFile);
}

ipcMain.handle('backend:info', () => backendInfo);
ipcMain.handle('backend:log', () => lastLog.join(''));
ipcMain.handle('shell:openPath', (_e, p) => shell.openPath(p));
ipcMain.handle('shell:showItem', (_e, p) => shell.showItemInFolder(p));
ipcMain.handle('shell:openExternal', (_e, url) => {
  if (/^https:\/\//.test(url)) return shell.openExternal(url);
});
ipcMain.handle('dialog:pickVideo', async () => {
  const r = await dialog.showOpenDialog({
    properties: ['openFile', 'multiSelections'],
    filters: [{ name: 'Video', extensions: ['mp4', 'mov', 'mkv', 'webm', 'm4v', 'avi'] }],
  });
  return r.canceled ? [] : r.filePaths;
});
ipcMain.handle('dialog:pickImage', async () => {
  const r = await dialog.showOpenDialog({
    properties: ['openFile'],
    filters: [{ name: 'Gambar', extensions: ['png', 'jpg', 'jpeg', 'webp'] }],
  });
  return r.canceled ? null : r.filePaths[0];
});
ipcMain.handle('app:relaunch', () => { stopBackend(); app.relaunch(); app.exit(0); });
ipcMain.handle('app:installUpdate', (_e, installerPath) => {
  const updatesDir = path.resolve(path.join(app.getPath('appData'), 'Klipku', 'updates'));
  const target = path.resolve(String(installerPath || ''));
  const rel = path.relative(updatesDir, target);
  const isWin = process.platform === 'win32';
  const allowed = isWin ? ['.exe'] : ['.dmg', '.zip'];
  const validExt = allowed.some((ext) => target.toLowerCase().endsWith(ext));
  if (!rel || rel.startsWith('..') || path.isAbsolute(rel) || !validExt || !fs.existsSync(target)) {
    throw new Error('File installer update tidak valid.');
  }
  stopBackend();
  setTimeout(async () => {
    if (isWin) {
      const child = spawn(target, [], { detached: true, stdio: 'ignore' });
      child.unref();
    } else {
      // macOS: tunggu Finder membuka .dmg / .zip sebelum aplikasi keluar.
      await shell.openPath(target).catch(() => {});
    }
    app.exit(0);
  }, 250);
  return { ok: true };
});
ipcMain.handle('dialog:pickFolder', async () => {
  const r = await dialog.showOpenDialog({ properties: ['openDirectory', 'createDirectory'] });
  return r.canceled ? null : r.filePaths[0];
});

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.whenReady().then(async () => {
    const patch = resolveActivePatch();
    try {
      await startBackend(patch);
    } catch (err) {
      log(`[gagal start backend] ${err.message}\n`);
      if (patch) {
        clearPatchPointer();
        try { await startBackend(null); } catch (e2) { log(`[gagal fallback] ${e2.message}\n`); }
      }
    }
    createWindow(activePatchDir ? patch : null);
  });
  app.on('window-all-closed', () => {
    stopBackend();
    app.quit();
  });
  app.on('before-quit', stopBackend);
}
