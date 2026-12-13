'use strict';

const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const net = require('node:net');
const { spawn, execFile } = require('node:child_process');

const ROOT = path.resolve(__dirname, '..');
const RUNTIME_DIR = path.join(__dirname, 'runtime');
const HUB_RUNS_DIR = path.join(ROOT, '.agent-hub', 'runs');
const HUB_LIVE_LOG = path.join(HUB_RUNS_DIR, 'live.log');
const HUB_ACTIVE_FILE = path.join(HUB_RUNS_DIR, 'active_run.json');
const WATCH_SCRIPT = path.join(__dirname, 'watch-agent.ps1');
const SYNC_SCRIPT = path.join(ROOT, 'scripts', 'sync-env.ps1');
const PID_FILE = path.join(RUNTIME_DIR, 'pids.json');
const TOKEN_FILE = path.join(RUNTIME_DIR, 'control-token.json');
const COMPOSE_FILE = path.join(ROOT, 'infra', 'docker-compose.yml');

const NODE_EXE = fs.existsSync('D:\\nodejs\\node.exe') ? 'D:\\nodejs\\node.exe' : process.execPath;
const DOCKER_CANDIDATES = [
  'D:\\DevTools\\Docker\\resources\\bin\\docker.exe',
  'C:\\Program Files\\Docker\\Docker\\resources\\bin\\docker.exe',
];
const DOCKER_EXE = DOCKER_CANDIDATES.find((p) => fs.existsSync(p)) || 'docker';

function resolvePythonExe() {
  const pathDirs = String(process.env.PATH || '').split(path.delimiter).filter(Boolean);
  for (const dir of pathDirs) {
    if (dir.toLowerCase().includes('windowsapps')) continue;
    const candidate = path.join(dir, 'python.exe');
    if (fs.existsSync(candidate)) return candidate;
  }
  const fallbacks = [
    path.join(ROOT, 'apps', 'agent', '.venv', 'Scripts', 'python.exe'),
    path.join(ROOT, 'apps', 'mcp-server', '.venv', 'Scripts', 'python.exe'),
    'C:\\Python314\\python.exe',
    'C:\\Python312\\python.exe',
  ];
  return fallbacks.find((p) => fs.existsSync(p)) || 'python.exe';
}
const PYTHON_EXE = resolvePythonExe();

const SERVICE_DEFS = [
  {
    id: 'infra',
    name: '基础底座（PG + Langfuse）',
    ports: [5435, 3100],
    kind: 'docker',
    url: 'http://127.0.0.1:3100',
    urlLabel: 'Langfuse ↗',
  },
  {
    id: 'mcp',
    name: '业务工具服务（MCP）',
    ports: [8101],
    kind: 'process',
    cwd: path.join(ROOT, 'apps', 'mcp-server'),
    cmd: path.join(ROOT, 'apps', 'mcp-server', '.venv', 'Scripts', 'wms-mcp.exe'),
    args: [],
    matchMarker: 'wms-mcp',
    url: 'http://127.0.0.1:8101/health',
    urlLabel: '健康检查 ↗',
  },
  {
    id: 'agent',
    name: 'AI 编排网关（Agent API）',
    ports: [8100],
    kind: 'process',
    cwd: path.join(ROOT, 'apps', 'agent'),
    cmd: path.join(ROOT, 'apps', 'agent', '.venv', 'Scripts', 'wms-agent-api.exe'),
    args: [],
    matchMarker: 'wms-agent-api',
    url: 'http://127.0.0.1:8100/api/health',
    urlLabel: '健康检查 ↗',
  },
  {
    id: 'web',
    name: '前端工作台（Next.js）',
    ports: [3001],
    kind: 'process',
    cwd: path.join(ROOT, 'apps', 'web'),
    cmd: NODE_EXE,
    args: [path.join(ROOT, 'apps', 'web', 'node_modules', 'next', 'dist', 'bin', 'next'), 'dev', '-p', '3001'],
    matchMarker: 'WMS-Copilot',
    url: 'http://localhost:3001',
    urlLabel: '打开工作台 ↗',
  },
  {
    id: 'hub',
    name: '多智能体调度中心（Agent Hub）',
    ports: [8200],
    kind: 'process',
    cwd: ROOT,
    cmd: PYTHON_EXE,
    args: [path.join(ROOT, '.agent-hub', 'bin', 'ui_server.py'), '--port', '8200'],
    matchMarker: 'ui_server.py',
    url: 'http://127.0.0.1:8200',
    urlLabel: '打开调度中心 ↗',
  },
];

function redact(text) {
  return String(text ?? '')
    .replace(/(postgres(?:ql)?:\/\/)[^\s/@]+(?::[^\s/@]*)?@/gi, '$1[已隐藏]@')
    .replace(/((?:password|passwd|secret|token|api[_-]?key|authorization)\s*[=:]\s*)(?:"[^"]*"|'[^']*'|[^\s,;]+)/gi, '$1[已隐藏]');
}

function ensureRuntimeDir() {
  fs.mkdirSync(RUNTIME_DIR, { recursive: true });
}

function logFilePath(serviceId) {
  return path.join(RUNTIME_DIR, `${serviceId}.log`);
}

function readSavedPids() {
  try {
    return JSON.parse(fs.readFileSync(PID_FILE, 'utf8'));
  } catch {
    return {};
  }
}

function savePid(serviceId, pid) {
  ensureRuntimeDir();
  const map = readSavedPids();
  if (pid) map[serviceId] = pid;
  else delete map[serviceId];
  fs.writeFileSync(PID_FILE, JSON.stringify(map, null, 2), 'utf8');
}

function execAsync(file, args, options = {}) {
  return new Promise((resolve) => {
    execFile(file, args, { windowsHide: true, timeout: options.timeout || 25000, maxBuffer: 4 * 1024 * 1024, ...options }, (err, stdout, stderr) => {
      resolve({
        ok: !err,
        code: err ? err.code : 0,
        stdout: String(stdout || ''),
        stderr: String(stderr || ''),
        error: err ? err.message : null,
      });
    });
  });
}

function checkPortOpen(port, host = '127.0.0.1', timeoutMs = 450) {
  return new Promise((resolve) => {
    const socket = new net.Socket();
    let done = false;
    const finish = (value) => {
      if (done) return;
      done = true;
      socket.destroy();
      resolve(value);
    };
    socket.setTimeout(timeoutMs);
    socket.once('connect', () => finish(true));
    socket.once('timeout', () => finish(false));
    socket.once('error', () => finish(false));
    socket.connect(port, host);
  });
}

const PID_CACHE_TTL_MS = 30000;
const pidInfoCache = new Map();

function setPidInfoCache(pid, info, now = Date.now()) {
  if (!Number.isInteger(pid) || pid <= 0) return;
  if (pidInfoCache.size > 200) {
    for (const [k, v] of pidInfoCache.entries()) {
      if (now - v.cachedAt >= PID_CACHE_TTL_MS) {
        pidInfoCache.delete(k);
      }
    }
  }
  pidInfoCache.set(pid, {
    name: String(info?.name || ''),
    cmd: String(info?.cmd || ''),
    cachedAt: now,
  });
}

function getCachedPidInfo(pid, now = Date.now()) {
  const entry = pidInfoCache.get(pid);
  if (!entry) return null;
  if (now - entry.cachedAt >= PID_CACHE_TTL_MS) {
    pidInfoCache.delete(pid);
    return null;
  }
  return entry;
}

function parseNetstatListening(stdout, targetPorts) {
  const portSet = targetPorts instanceof Set
    ? targetPorts
    : new Set(Array.isArray(targetPorts) ? targetPorts.map((p) => Number(p)) : []);
  if (portSet.size === 0 || !stdout) return [];

  const results = [];
  const seen = new Set();
  for (const line of String(stdout).split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    const parts = trimmed.split(/\s+/);
    if (parts.length < 5) continue;
    if (parts[0].toUpperCase() !== 'TCP') continue;
    if (parts[3].toUpperCase() !== 'LISTENING') continue;

    const localAddr = parts[1];
    const colonIdx = localAddr.lastIndexOf(':');
    if (colonIdx === -1) continue;
    const portStr = localAddr.slice(colonIdx + 1);
    if (!/^\d+$/.test(portStr)) continue;
    const port = Number.parseInt(portStr, 10);
    if (!portSet.has(port)) continue;

    const pidStr = parts[4];
    if (!/^\d+$/.test(pidStr)) continue;
    const pid = Number.parseInt(pidStr, 10);
    if (!Number.isInteger(pid) || pid <= 0) continue;

    const key = `${port}:${pid}`;
    if (seen.has(key)) continue;
    seen.add(key);
    results.push({ port, pid });
  }
  return results;
}

async function inspectPortOwners(ports) {
  const netstatRes = await execAsync('netstat.exe', ['-ano', '-p', 'TCP'], { timeout: 5000 });
  if (!netstatRes.ok || !netstatRes.stdout) return {};

  const matches = parseNetstatListening(netstatRes.stdout, ports);
  if (matches.length === 0) return {};

  const now = Date.now();
  const infoByPid = new Map();
  const missingPids = [];
  const missingSet = new Set();

  for (const { pid } of matches) {
    if (!Number.isInteger(pid) || pid <= 0) continue;
    const cached = getCachedPidInfo(pid, now);
    if (cached) {
      infoByPid.set(pid, cached);
    } else if (!missingSet.has(pid)) {
      missingSet.add(pid);
      missingPids.push(pid);
    }
  }

  if (missingPids.length > 0) {
    const filter = missingPids.map((pid) => `ProcessId=${pid}`).join(' OR ');
    const psScript = `
      Get-CimInstance Win32_Process -Filter "${filter}" -ErrorAction SilentlyContinue |
        ForEach-Object {
          [PSCustomObject]@{
            pid = [int]$_.ProcessId
            name = [string]$_.Name
            cmd = [string]$_.CommandLine
          }
        } | ConvertTo-Json -Compress
    `;
    const psRes = await execAsync('powershell.exe', ['-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', psScript], { timeout: 8000 });
    if (psRes.ok && psRes.stdout.trim()) {
      try {
        const parsed = JSON.parse(psRes.stdout.trim());
        const list = Array.isArray(parsed) ? parsed : [parsed];
        const fetchedAt = Date.now();
        for (const item of list) {
          const pid = Number(item?.pid);
          if (!Number.isInteger(pid) || pid <= 0) continue;
          const info = { name: String(item.name || ''), cmd: String(item.cmd || '') };
          setPidInfoCache(pid, info, fetchedAt);
          infoByPid.set(pid, info);
        }
      } catch {
        // Ignore parse failure; fall back to empty process metadata.
      }
    }
  }

  const byPort = {};
  for (const { port, pid } of matches) {
    const info = infoByPid.get(pid) || { name: '', cmd: '' };
    if (!byPort[port]) byPort[port] = [];
    byPort[port].push({
      port,
      pid,
      name: info.name,
      cmd: info.cmd,
    });
  }
  return byPort;
}

async function inspectDockerContainers() {
  const res = await execAsync(DOCKER_EXE, ['ps', '-a', '--filter', 'name=wms-copilot-', '--format', '{{.Names}}|{{.State}}|{{.Status}}'], { timeout: 6000 });
  if (!res.ok) return { dockerReady: false, containers: {} };
  const containers = {};
  for (const line of res.stdout.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    const [name, state, status] = trimmed.split('|');
    containers[name] = { state, status };
  }
  return { dockerReady: true, containers };
}

function isOwnedByProject(def, owner) {
  if (!owner) return false;
  const cmd = String(owner.cmd || '').toLowerCase();
  const rootLower = ROOT.toLowerCase();
  if (cmd.includes(rootLower)) return true;
  if (def.matchMarker && cmd.includes(def.matchMarker.toLowerCase())) return true;
  return false;
}

async function killProcessTree(pid) {
  if (!pid || !Number.isInteger(Number(pid))) return;
  await execAsync('taskkill.exe', ['/PID', String(pid), '/T', '/F'], { timeout: 8000 });
}

async function waitUntilPort(port, wantOpen, maxMs = 15000) {
  const deadline = Date.now() + maxMs;
  while (Date.now() < deadline) {
    const open = await checkPortOpen(port);
    if (open === wantOpen) return true;
    await new Promise((r) => setTimeout(r, 200));
  }
  return false;
}

const elapsed = (start) => `${((Date.now() - start) / 1000).toFixed(1)} 秒`;

async function probeService(id) {
  if (id === 'web') {
    const response = await fetch('http://127.0.0.1:3001/next.svg', {
      signal: AbortSignal.timeout(3000), redirect: 'manual',
    });
    await response.body?.cancel();
    return { ready: response.ok && response.headers.get('content-type')?.includes('image/svg') };
  }
  const [url, service] = {
    agent: ['http://127.0.0.1:8100/api/ready', 'wms-copilot-agent'],
    mcp: ['http://127.0.0.1:8101/health', 'wms-copilot-mcp'],
    hub: ['http://127.0.0.1:8200/api/health', 'agent-hub-ui'],
  }[id];
  const { status, data } = await requestJson(url, { timeoutMs: 3000 });
  const ready = status === 200 && data?.service === service &&
    (id === 'hub' ? data.ok === true : data.status === 'ok');
  return { ready, tracing: data?.tracing, reason: data?.database === false ? '数据库未连接'
    : data?.mcp === false ? '工具服务未就绪' : `健康检查 HTTP ${status}` };
}

async function finishParallel(tasks) {
  // 保持操作锁直到所有并发启动都结束，避免失败后重复拉起。
  const results = await Promise.allSettled(tasks);
  const errors = results.filter(r => r.status === 'rejected');
  if (errors.length) throw new Error(errors.map(r => r.reason.message).join('；'));
}

class Manager {
  constructor() {
    ensureRuntimeDir();
    this.events = [];
    this.operation = null;
    this.lastOperation = null;
    this.opSeq = 0;
    this.starting = new Map();
    this.startErrors = new Map();
  }

  addEvent(message) {
    this.events.unshift({ time: Date.now(), message: redact(message) });
    if (this.events.length > 60) this.events.length = 60;
  }

  clearEvents() {
    this.events = [];
  }

  async state() {
    const [owners, dockerInfo] = await Promise.all([
      inspectPortOwners([5435, 3100, 8101, 8100, 3001, 8200]),
      inspectDockerContainers(),
    ]);

    const services = [];
    for (const def of SERVICE_DEFS) {
      if (def.kind === 'docker') {
        const pg = dockerInfo.containers['wms-copilot-pg'];
        const lf = dockerInfo.containers['wms-copilot-langfuse'];
        const pgUp = pg?.state === 'running';
        const lfUp = lf?.state === 'running';
        const running = pgUp && lfUp;
        let status = '未运行';
        let detail = '';
        if (!dockerInfo.dockerReady) {
          status = 'Docker 未就绪';
          detail = '请先确认 Docker Desktop 已启动';
        } else if (running) {
          status = '运行中';
          detail = `PG 5435 (${pg.status}) · Langfuse 3100 (${lf.status})`;
        } else if (pgUp || lfUp) {
          status = '部分运行';
          detail = `PG: ${pg?.state || '未创建'} · Langfuse: ${lf?.state || '未创建'}`;
        } else {
          detail = 'PostgreSQL(5435) + Langfuse(3100)';
        }
        services.push({
          id: def.id,
          name: def.name,
          running,
          conflict: !dockerInfo.dockerReady,
          status,
          endpoint: '5435 / 3100',
          detail,
          url: def.url,
          urlLabel: def.urlLabel,
        });
        continue;
      }

      const port = def.ports[0];
      const portOwners = owners[port] || [];
      const mine = portOwners.find((o) => isOwnedByProject(def, o));
      const foreign = !mine && portOwners.length > 0 ? portOwners[0] : null;
      const running = Boolean(mine);
      const conflict = Boolean(foreign);
      let status = '未运行';
      let detail = `监听端口 :${port}`;
      if (this.starting.has(def.id) && !conflict) {
        status = '启动中';
        detail = `等待就绪检查 · 已用 ${elapsed(this.starting.get(def.id))}`;
      } else if (this.startErrors.has(def.id) && !conflict) {
        status = '启动检查失败';
        detail = this.startErrors.get(def.id);
      } else if (running) {
        status = '运行中';
        detail = `PID ${mine.pid} · 端口 :${port}`;
      } else if (conflict) {
        status = '端口被占用';
        detail = `:${port} 正被外部进程占用（${foreign.name || '未知'} PID ${foreign.pid}），已保护未强杀`;
      }
      services.push({
        id: def.id,
        name: def.name,
        running,
        conflict,
        status,
        endpoint: `127.0.0.1:${port}`,
        detail,
        url: def.url,
        urlLabel: def.urlLabel,
      });
    }

    return {
      time: Date.now(),
      services,
      operation: this.operation,
      lastOperation: this.lastOperation,
      events: this.events,
    };
  }

  async logs(serviceId) {
    if (serviceId === 'sync' || serviceId === 'git') {
      const file = logFilePath(serviceId);
      if (!fs.existsSync(file)) {
        return serviceId === 'sync'
          ? '暂无环境同步日志（点击顶部「同步环境」按钮即可执行跨机迁移与环境校验）'
          : '暂无 Git 推送日志（点击「推送到 GitHub」后可查看提交与推送详情）';
      }
      const content = fs.readFileSync(file, 'utf8');
      const lines = content.split(/\r?\n/);
      return redact(lines.slice(-260).join('\n'));
    }
    const def = SERVICE_DEFS.find((s) => s.id === serviceId);
    if (!def) throw new Error('未知服务');
    if (def.kind === 'docker') {
      const res = await execAsync(DOCKER_EXE, ['compose', '-f', COMPOSE_FILE, 'logs', '--tail', '120', '--no-color'], { timeout: 10000 });
      return redact(res.stdout || res.stderr || '暂无 Docker 容器日志');
    }
    const file = logFilePath(serviceId);
    if (!fs.existsSync(file)) return '暂无本控制台托管日志（若该服务是在外部终端手动启动的，请点“重启”切换为控制台托管后查看实时日志）';
    const content = fs.readFileSync(file, 'utf8');
    const lines = content.split(/\r?\n/);
    return redact(lines.slice(-260).join('\n'));
  }

  _readTail(filePath, maxLines = 180) {
    if (!fs.existsSync(filePath)) return '';
    try {
      const stat = fs.statSync(filePath);
      const maxBytes = 128 * 1024;
      let raw = '';
      if (stat.size > maxBytes) {
        const fd = fs.openSync(filePath, 'r');
        const buf = Buffer.alloc(maxBytes);
        fs.readSync(fd, buf, 0, maxBytes, stat.size - maxBytes);
        fs.closeSync(fd);
        raw = buf.toString('utf8');
      } else {
        raw = fs.readFileSync(filePath, 'utf8');
      }
      const lines = raw.split(/\r?\n/);
      return redact(lines.slice(-maxLines).join('\n'));
    } catch {
      return '';
    }
  }

  _readActiveHubRun() {
    if (!fs.existsSync(HUB_ACTIVE_FILE)) return null;
    try {
      const data = JSON.parse(fs.readFileSync(HUB_ACTIVE_FILE, 'utf8'));
      return data && data.status === 'running' ? data : null;
    } catch {
      return null;
    }
  }

  _findLatestHubRunLog() {
    if (!fs.existsSync(HUB_RUNS_DIR)) return null;
    try {
      const entries = fs.readdirSync(HUB_RUNS_DIR)
        .filter((name) => name.endsWith('.log') && name !== 'live.log')
        .map((name) => {
          const full = path.join(HUB_RUNS_DIR, name);
          const stat = fs.statSync(full);
          return { name, full, mtimeMs: stat.mtimeMs };
        })
        .sort((a, b) => b.mtimeMs - a.mtimeMs);
      return entries[0] || null;
    } catch {
      return null;
    }
  }

  agentFeed() {
    const agentText = this._readTail(logFilePath('agent'), 200)
      || '暂无 AI 编排网关日志（请先启动 AI 编排网关 :8100，发起对话或健康检查后即可实时看到节点与工具调用输出）';

    const activeRun = this._readActiveHubRun();
    const latestRun = this._findLatestHubRunLog();
    let hubText = '';
    let hubSource = 'live.log';

    if (fs.existsSync(HUB_LIVE_LOG) && fs.statSync(HUB_LIVE_LOG).size > 0) {
      hubText = this._readTail(HUB_LIVE_LOG, 200);
      hubSource = activeRun ? `实时派单中: ${activeRun.role} -> ${activeRun.agent}` : 'live.log（多智能体派单实况流）';
    } else if (latestRun) {
      hubText = `=== 最近一次派单记录：${latestRun.name} ===\n` + this._readTail(latestRun.full, 180);
      hubSource = latestRun.name;
    } else {
      const hubSvcLog = this._readTail(logFilePath('hub'), 80);
      hubText = hubSvcLog || '暂无多智能体派单日志（当通过 Agent Hub 向 Codex / Cursor / Claude 派发任务时，这里会实时滚动显示每一步输出）';
      hubSource = 'hub.log';
    }

    return {
      time: Date.now(),
      agentText,
      hubText,
      hubSource,
      activeRun,
      latestRunName: latestRun ? latestRun.name : null,
    };
  }

  async openAgentTerminal(mode = 'both') {
    const validMode = ['both', 'agent', 'hub'].includes(mode) ? mode : 'both';
    if (!fs.existsSync(WATCH_SCRIPT)) {
      throw new Error(`找不到实时终端监控脚本：${WATCH_SCRIPT}`);
    }
    ensureRuntimeDir();
    fs.mkdirSync(HUB_RUNS_DIR, { recursive: true });
    const agentLog = logFilePath('agent');
    if (!fs.existsSync(agentLog)) fs.writeFileSync(agentLog, '', 'utf8');
    if (!fs.existsSync(HUB_LIVE_LOG)) fs.writeFileSync(HUB_LIVE_LOG, '', 'utf8');

    const wtCheck = await execAsync('where.exe', ['wt.exe'], { timeout: 3000 });
    const hasWt = wtCheck.ok && wtCheck.stdout.trim().length > 0;
    const psExe = 'powershell.exe';

    if (hasWt) {
      let wtArgs;
      if (validMode === 'both') {
        wtArgs = [
          '--title', 'Agent API (:8100)',
          psExe, '-NoLogo', '-NoExit', '-ExecutionPolicy', 'Bypass', '-File', WATCH_SCRIPT, '-Mode', 'agent',
          ';', 'split-pane', '-V', '--title', 'Agent Hub 派单实况',
          psExe, '-NoLogo', '-NoExit', '-ExecutionPolicy', 'Bypass', '-File', WATCH_SCRIPT, '-Mode', 'hub',
        ];
      } else {
        const title = validMode === 'agent' ? 'Agent API (:8100) 实时运行' : 'Agent Hub 派单实况';
        wtArgs = [
          '--title', title,
          psExe, '-NoLogo', '-NoExit', '-ExecutionPolicy', 'Bypass', '-File', WATCH_SCRIPT, '-Mode', validMode,
        ];
      }
      const term = spawn('wt.exe', wtArgs, {
        cwd: ROOT,
        detached: true,
        stdio: 'ignore',
      });
      term.unref();
    } else {
      const term = spawn(
        'cmd.exe',
        ['/c', 'start', 'WMS-Copilot Agent 实时监控', psExe, '-NoLogo', '-NoExit', '-ExecutionPolicy', 'Bypass', '-File', WATCH_SCRIPT, '-Mode', validMode],
        { cwd: ROOT, detached: true, stdio: 'ignore' }
      );
      term.unref();
    }

    const modeLabel = validMode === 'both' ? '双屏实时终端（Agent API + Agent Hub）' : validMode === 'agent' ? 'Agent API 实时终端' : 'Agent Hub 派单实时终端';
    this.addEvent(`已打开独立黑框：${modeLabel}（关闭终端窗口不影响后台服务）`);
    return { ok: true, mode: validMode, terminal: hasWt ? 'wt' : 'powershell' };
  }

  syncEnv(options = {}) {
    if (!fs.existsSync(SYNC_SCRIPT)) {
      throw new Error(`找不到环境同步脚本：${SYNC_SCRIPT}`);
    }
    if (this.operation) {
      throw new Error(`正在执行：${this.operation.message}，请稍候`);
    }

    const id = ++this.opSeq;
    const op = {
      id,
      verb: 'sync-env',
      target: 'sync',
      message: '正在执行跨机环境同步与数据库自动迁移…',
      started: Date.now(),
    };
    this.operation = op;
    this.addEvent(op.message);

    ensureRuntimeDir();
    const outPath = logFilePath('sync');
    const header = `===== [${new Date().toLocaleString('zh-CN', { hour12: false })}] 执行跨机环境同步 (sync-env.ps1 -SkipDeps) =====\n`;
    fs.writeFileSync(outPath, header, 'utf8');
    const outFd = fs.openSync(outPath, 'a');

    const psArgs = ['-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', SYNC_SCRIPT, '-SkipDeps'];
    if (options && options.reindexKb) {
      psArgs.push('-ReindexKb');
    }

    const child = spawn('powershell.exe', psArgs, {
      cwd: ROOT,
      detached: false,
      windowsHide: true,
      stdio: ['ignore', outFd, outFd],
      env: { ...process.env, PYTHONUTF8: '1', PYTHONUNBUFFERED: '1' },
    });

    const finalize = (code, errMsg) => {
      try {
        fs.closeSync(outFd);
      } catch {}
      if (errMsg || code !== 0) {
        const msg = redact(errMsg || `环境同步退出码 ${code}，请查看同步日志详情`);
        this.addEvent(`环境同步失败：${msg}`);
        this.lastOperation = { id: op.id, message: op.message, error: msg };
      } else {
        this._finishOp(op, '环境同步与数据库迁移已完成（可点日志查看详情）');
        return;
      }
      this.operation = null;
    };

    child.once('error', (err) => finalize(1, err.message));
    child.once('close', (code) => finalize(code ?? 1, null));

    return { operation: op, logService: 'sync' };
  }

  async gitSummary() {
    const [branchRes, statusRes, revRes] = await Promise.all([
      execAsync('git', ['rev-parse', '--abbrev-ref', 'HEAD'], { cwd: ROOT, timeout: 8000 }),
      execAsync('git', ['-c', 'core.quotePath=false', 'status', '--porcelain'], { cwd: ROOT, timeout: 8000 }),
      execAsync('git', ['rev-list', '--left-right', '--count', 'origin/main...HEAD'], { cwd: ROOT, timeout: 8000 }),
    ]);

    if (!branchRes.ok) {
      throw new Error(redact(branchRes.stderr || branchRes.error || '无法读取 Git 分支'));
    }
    if (!statusRes.ok) {
      throw new Error(redact(statusRes.stderr || statusRes.error || '无法读取 Git 工作区状态'));
    }

    const branch = branchRes.stdout.trim() || 'HEAD';
    const statusLines = statusRes.stdout.split(/\r?\n/).filter((line) => line.length > 0);
    const changedCount = statusLines.length;
    const changedFiles = statusLines.slice(0, 15).map((line) => line.slice(3).trim());

    let ahead = 0;
    let behind = 0;
    if (revRes.ok && revRes.stdout.trim()) {
      const parts = revRes.stdout.trim().split(/\s+/);
      if (parts.length >= 2) {
        behind = Number.parseInt(parts[0], 10) || 0;
        ahead = Number.parseInt(parts[1], 10) || 0;
      }
    }

    return {
      branch,
      changedCount,
      changedFiles,
      ahead,
      behind,
    };
  }

  async _resolveGitPushProxyArgs() {
    const gitProxyRes = await execAsync('git', ['config', '--get', 'http.proxy'], { cwd: ROOT, timeout: 5000 });
    if (gitProxyRes.ok && gitProxyRes.stdout.trim()) {
      return [];
    }

    const regRes = await execAsync('reg', ['query', 'HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Internet Settings'], { timeout: 5000 });
    if (!regRes.ok || !regRes.stdout) return [];

    const enableMatch = regRes.stdout.match(/^\s*ProxyEnable\s+REG_DWORD\s+0x([0-9a-f]+)\s*$/im);
    const proxyEnabled = enableMatch ? Number.parseInt(enableMatch[1], 16) === 1 : false;
    if (!proxyEnabled) return [];

    const serverMatch = regRes.stdout.match(/^\s*ProxyServer\s+REG_SZ\s+([^\r\n]+)$/im);
    const rawServer = serverMatch ? serverMatch[1].trim() : '';
    if (!rawServer) return [];

    const normalizeProxy = (val) => {
      const trimmed = String(val || '').trim();
      if (!trimmed) return '';
      return /^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//.test(trimmed) ? trimmed : `http://${trimmed}`;
    };

    let httpAddr = rawServer;
    let httpsAddr = rawServer;
    if (rawServer.includes('=')) {
      const pairs = {};
      for (const seg of rawServer.split(';')) {
        const idx = seg.indexOf('=');
        if (idx > 0) {
          pairs[seg.slice(0, idx).trim().toLowerCase()] = seg.slice(idx + 1).trim();
        }
      }
      httpAddr = pairs.http || pairs.https || '';
      httpsAddr = pairs.https || pairs.http || '';
    }

    const httpUrl = normalizeProxy(httpAddr);
    const httpsUrl = normalizeProxy(httpsAddr || httpAddr);
    if (!httpUrl) return [];
    return ['-c', `http.proxy=${httpUrl}`, '-c', `https.proxy=${httpsUrl}`];
  }

  gitPublish(options = {}) {
    if (this.operation) {
      throw new Error(`正在执行：${this.operation.message}，请稍候`);
    }

    const id = ++this.opSeq;
    const op = {
      id,
      verb: 'git-publish',
      target: 'git',
      message: '正在检查工作区改动并推送至 GitHub…',
      started: Date.now(),
    };
    this.operation = op;
    this.addEvent(op.message);

    this._runGitPublish(options, op).catch((err) => {
      const msg = redact(err?.message || String(err));
      this.addEvent(`Git 推送失败：${msg}`);
      this.lastOperation = { id: op.id, message: op.message, error: msg };
      this.operation = null;
    });

    return { operation: op, logService: 'git' };
  }

  async _runGitPublish(options, op) {
    ensureRuntimeDir();
    const outPath = logFilePath('git');
    const appendGitLog = (text) => {
      if (!text) return;
      const safe = redact(text);
      fs.appendFileSync(outPath, safe.endsWith('\n') ? safe : `${safe}\n`, 'utf8');
    };

    const header = `===== [${new Date().toLocaleString('zh-CN', { hour12: false })}] 执行 Git 提交与推送 =====\n`;
    fs.writeFileSync(outPath, header, 'utf8');

    const statusRes = await execAsync('git', ['-c', 'core.quotePath=false', 'status', '--porcelain'], { cwd: ROOT, timeout: 15000 });
    if (!statusRes.ok) {
      const errText = redact(statusRes.stderr || statusRes.error || 'git status 失败');
      appendGitLog(errText);
      throw new Error(errText);
    }

    const statusLines = statusRes.stdout.split(/\r?\n/).filter((line) => line.length > 0);
    let committed = false;

    if (statusLines.length > 0) {
      const rawMsg = String(options?.message ?? '').replace(/[\r\n]+/g, ' ').trim();
      const now = new Date();
      const pad = (n) => String(n).padStart(2, '0');
      const defaultMsg = `chore: publish updates (${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())} ${pad(now.getHours())}:${pad(now.getMinutes())})`;
      const commitMsg = rawMsg || defaultMsg;

      op.message = '正在暂存并提交工作区改动…';
      appendGitLog(`$ git add -A`);
      const addRes = await execAsync('git', ['add', '-A'], { cwd: ROOT, timeout: 20000 });
      appendGitLog(addRes.stdout);
      appendGitLog(addRes.stderr);
      if (!addRes.ok) {
        throw new Error(redact(addRes.stderr || addRes.error || 'git add 失败'));
      }

      appendGitLog(`$ git commit -m "${commitMsg}"`);
      const commitRes = await execAsync('git', ['commit', '-m', commitMsg], { cwd: ROOT, timeout: 20000 });
      appendGitLog(commitRes.stdout);
      appendGitLog(commitRes.stderr);
      if (!commitRes.ok) {
        throw new Error(redact(commitRes.stderr || commitRes.error || 'git commit 失败'));
      }
      committed = true;
    }

    let ahead = 0;
    const revRes = await execAsync('git', ['rev-list', '--left-right', '--count', 'origin/main...HEAD'], { cwd: ROOT, timeout: 8000 });
    if (revRes.ok && revRes.stdout.trim()) {
      const parts = revRes.stdout.trim().split(/\s+/);
      if (parts.length >= 2) {
        ahead = Number.parseInt(parts[1], 10) || 0;
      }
    }

    if (!committed && ahead === 0) {
      const idleMsg = '工作区无新改动且已与远程同步';
      appendGitLog(idleMsg);
      this._finishOp(op, idleMsg);
      return;
    }

    op.message = '正在推送提交至 GitHub…';
    const proxyArgs = await this._resolveGitPushProxyArgs();
    const pushArgs = [...proxyArgs, 'push', 'origin', 'HEAD'];
    appendGitLog(`$ git ${pushArgs.join(' ')}`);

    const pushRes = await execAsync('git', pushArgs, { cwd: ROOT, timeout: 60000 });
    appendGitLog(pushRes.stdout);
    appendGitLog(pushRes.stderr);
    if (!pushRes.ok) {
      throw new Error(redact(pushRes.stderr || pushRes.error || pushRes.stdout || 'git push 失败'));
    }

    const hashRes = await execAsync('git', ['rev-parse', '--short', 'HEAD'], { cwd: ROOT, timeout: 5000 });
    const shortHash = hashRes.ok ? hashRes.stdout.trim() : '';
    const doneMsg = redact(
      shortHash
        ? `提交 ${shortHash} 已推送至 GitHub，GitHub Actions 将自动质检并滚动部署到服务器`
        : '已推送至 GitHub，GitHub Actions 将自动质检并滚动部署到服务器'
    );
    appendGitLog(doneMsg);
    this._finishOp(op, doneMsg);
  }

  action(verb, target = 'all') {
    if (!['start', 'stop', 'restart'].includes(verb)) throw new Error('不支持的操作');
    if (target !== 'all' && !SERVICE_DEFS.some((s) => s.id === target)) throw new Error('未知目标服务');
    if (this.operation) throw new Error(`正在执行：${this.operation.message}，请稍候`);

    const id = ++this.opSeq;
    const labelMap = { start: '启动', stop: '停止', restart: '重启' };
    const targetName = target === 'all' ? '全部服务' : SERVICE_DEFS.find((s) => s.id === target).name;
    const op = { id, verb, target, message: `正在${labelMap[verb]}${targetName}…`, started: Date.now() };
    this.operation = op;
    this.addEvent(op.message);

    this._runAction(verb, target, op).catch((err) => {
      const msg = redact(err?.message || String(err));
      this.addEvent(`操作失败：${msg}`);
      this.lastOperation = { id: op.id, message: op.message, error: msg };
      this.operation = null;
    });
    return op;
  }

  async _runAction(verb, target, op) {
    try {
      if (target === 'all') {
        const startAllLayered = async () => {
          op.message = '正在并发拉起全栈服务与调度中心…';
          const launch = (id, owners) => this._startProcess(id, { silentOpMsg: true, owners });
          const frontend = inspectPortOwners([3001, 8200]).then(owners =>
            finishParallel([launch('web', owners), launch('hub', owners)]));
          const backend = this._startDatabase().then(info => finishParallel([
            inspectPortOwners([8100, 8101]).then(owners =>
              finishParallel([launch('mcp', owners), launch('agent', owners)])),
            this._startTracing(info).catch(err => {
              op.tracingFailed = true;
              this.addEvent(err.message);
            }),
          ]));
          await finishParallel([backend, frontend]);
          const tracing = op.tracingFailed || op.tracing === 'unavailable' ? '，Langfuse 不可用，请检查服务或认证'
            : op.tracing === 'warming' ? '，Langfuse 后台预热中' : '';
          this._finishOp(op, `一键${verb === 'start' ? '启动' : '重启'}完成，业务服务与调度中心已就绪，用时 ${elapsed(op.started)}${tracing}`);
        };
        const stopAllConcurrent = async () => {
          op.message = '正在并发停止全部服务…';
          await Promise.all(['hub', 'web', 'agent', 'mcp'].map((id) => this._stopProcess(id, { silentOpMsg: true })));
        };

        if (verb === 'start') {
          await startAllLayered();
        } else if (verb === 'stop') {
          await stopAllConcurrent();
          this._finishOp(op, '已停止调度中心、前端、网关和工具服务（数据库容器保留运行，如需关闭可点基础底座的停止）');
        } else {
          await stopAllConcurrent();
          await startAllLayered();
        }
        return;
      }

      if (target === 'infra') {
        if (verb === 'start') await this._startInfra();
        else if (verb === 'stop') await this._stopInfra();
        else { await this._stopInfra(); await this._startInfra(); }
        this._finishOp(op, `基础底座${verb === 'start' ? '启动' : verb === 'stop' ? '停止' : '重启'}完成`);
        return;
      }

      if (verb === 'start') {
        await this._startProcess(target);
      } else if (verb === 'stop') {
        await this._stopProcess(target);
      } else {
        await this._stopProcess(target);
        await this._startProcess(target);
      }
      const name = SERVICE_DEFS.find((s) => s.id === target).name;
      this._finishOp(op, `${name}${verb === 'start' ? '启动' : verb === 'stop' ? '停止' : '重启'}完成`);
    } catch (err) {
      const msg = redact(err?.message || String(err));
      this.addEvent(`失败：${msg}`);
      this.lastOperation = { id: op.id, message: op.message, error: msg };
      this.operation = null;
    }
  }

  _finishOp(op, message) {
    this.addEvent(message);
    this.lastOperation = { id: op.id, message, error: null };
    this.operation = null;
  }

  async _startInfra() {
    await this._startTracing(await this._startDatabase());
  }

  async _startDatabase() {
    const started = Date.now();
    const info = await inspectDockerContainers();
    const pg = info.containers['wms-copilot-pg'];
    if (pg?.state !== 'running') {
      const res = await execAsync(DOCKER_EXE, ['compose', '-f', COMPOSE_FILE, 'up', '-d', 'postgres'], { cwd: ROOT, timeout: 60000 });
      if (!res.ok) throw new Error(`数据库启动失败：${res.stderr || res.error}`);
    }
    const deadline = Date.now() + 30000;
    do {
      if (await checkPortOpen(5435) && (pg?.status?.includes('(healthy)') ||
          (await execAsync(DOCKER_EXE, ['exec', 'wms-copilot-pg', 'pg_isready', '-h', '127.0.0.1'], { timeout: 3500 })).ok)) {
        this.addEvent(`数据库已就绪，用时 ${elapsed(started)}`);
        return info;
      }
      await new Promise(resolve => setTimeout(resolve, 400));
    } while (Date.now() < deadline);
    throw new Error('数据库未就绪，请检查 PostgreSQL 日志');
  }

  async _startTracing(info) {
    if (info.containers['wms-copilot-langfuse']?.state !== 'running') {
      const res = await execAsync(DOCKER_EXE, ['compose', '-f', COMPOSE_FILE, 'up', '-d', '--no-deps', 'langfuse'], { cwd: ROOT, timeout: 30000 });
      if (!res.ok) throw new Error('Langfuse 容器启动失败');
    }
    if (!await waitUntilPort(3100, true, 10000)) throw new Error('Langfuse 端口尚未就绪');
  }

  async _stopInfra() {
    this.operation.message = '正在停止 Docker 基础底座…';
    const res = await execAsync(DOCKER_EXE, ['compose', '-f', COMPOSE_FILE, 'stop'], { cwd: ROOT, timeout: 30000 });
    if (!res.ok) throw new Error(`Docker 停止失败：${res.stderr || res.error}`);
    this.addEvent('基础底座容器已停止');
  }

  async _startProcess(serviceId, options = {}) {
    const started = Date.now();
    this.starting.set(serviceId, started);
    this.startErrors.delete(serviceId);
    try {
      await this._launchAndCheck(serviceId, options, started);
    } catch (err) {
      this.startErrors.set(serviceId, redact(err.message));
      throw err;
    } finally {
      this.starting.delete(serviceId);
    }
  }

  async _launchAndCheck(serviceId, { silentOpMsg, owners }, started) {
    const def = SERVICE_DEFS.find((s) => s.id === serviceId);
    const port = def.ports[0];
    if (!silentOpMsg) {
      this.operation.message = `正在启动 ${def.name}…`;
    }

    owners ??= await inspectPortOwners([port]);
    const list = owners[port] || [];
    const mine = list.find((o) => isOwnedByProject(def, o));
    if (mine) {
      return this._waitReady(def, started);
    }
    if (list.length > 0) {
      throw new Error(`端口 :${port} 正被外部程序（${list[0].name} PID ${list[0].pid}）占用，请先释放后再启动 ${def.name}`);
    }
    if (!fs.existsSync(def.cmd)) {
      throw new Error(`找不到启动程序：${def.cmd}`);
    }

    ensureRuntimeDir();
    const outPath = logFilePath(serviceId);
    const header = `\n===== [${new Date().toLocaleString('zh-CN', { hour12: false })}] 启动 ${def.name} =====\n`;
    fs.appendFileSync(outPath, header, 'utf8');
    const outFd = fs.openSync(outPath, 'a');
    // Keep both streams in the service log without inheriting the terminal.
    const errFd = outFd;
    let child;
    try {
      child = spawn(def.cmd, def.args, {
        cwd: def.cwd,
        detached: false,
        windowsHide: true,
        stdio: ['ignore', outFd, errFd],
        env: { ...process.env, PYTHONUTF8: '1', PYTHONUNBUFFERED: '1' },
      });
      await new Promise((resolve, reject) => {
        child.once('spawn', resolve);
        child.once('error', reject);
      });
      child.unref();
    } finally {
      fs.closeSync(outFd);
    }
    savePid(serviceId, child.pid);
    setPidInfoCache(child.pid, {
      name: path.basename(def.cmd),
      cmd: [def.cmd, ...def.args].join(' '),
    });

    this.addEvent(`${def.name} 已启动进程，等待就绪检查`);
    await this._waitReady(def, started, child);
  }

  async _waitReady(def, started, child) {
    const deadline = Date.now() + 90000;
    let reason = '端口未监听';
    let listening = false;
    do {
      if (child && (child.exitCode !== null || child.signalCode)) {
        throw new Error(`${def.name} 进程提前退出，请查看日志`);
      }
      if (await checkPortOpen(def.ports[0])) {
        if (!listening && child) this.addEvent(`${def.name} 端口已监听，用时 ${elapsed(started)}`);
        listening = true;
        const result = await probeService(def.id).catch(() => ({ reason: '健康检查无响应' }));
        if (result.ready) {
          if (def.id === 'agent') this.operation.tracing = result.tracing;
          this.addEvent(`${def.name} ${child ? '已就绪' : '已运行，复用现有服务'}，用时 ${elapsed(started)}`);
          return;
        }
        reason = result.reason || '页面资源尚未就绪';
      }
      await new Promise(resolve => setTimeout(resolve, 500));
    } while (Date.now() < deadline);
    throw new Error(`${def.name} 等待超时（${elapsed(started)}）：${reason}，请查看日志`);
  }

  async _stopProcess(serviceId, { silentOpMsg = false } = {}) {
    this.startErrors.delete(serviceId);
    const def = SERVICE_DEFS.find((s) => s.id === serviceId);
    const port = def.ports[0];
    if (!silentOpMsg) {
      this.operation.message = `正在停止 ${def.name}…`;
    }

    const pidsToKill = new Set();
    const saved = readSavedPids();
    if (saved[serviceId]) pidsToKill.add(saved[serviceId]);

    const owners = await inspectPortOwners([port]);
    for (const o of owners[port] || []) {
      if (isOwnedByProject(def, o)) pidsToKill.add(o.pid);
    }

    if (pidsToKill.size > 1) {
      await Promise.all([...pidsToKill].map((pid) => killProcessTree(pid)));
    } else {
      for (const pid of pidsToKill) {
        await killProcessTree(pid);
      }
    }
    for (const pid of pidsToKill) {
      pidInfoCache.delete(pid);
    }
    savePid(serviceId, null);

    if (pidsToKill.size > 0) {
      await waitUntilPort(port, false, 6000);
      this.addEvent(`${def.name} 已停止`);
    } else {
      this.addEvent(`${def.name} 当前未运行`);
    }
  }
}

function requestJson(urlStr, { method = 'GET', headers = {}, body, timeoutMs = 2000 } = {}) {
  return new Promise((resolve, reject) => {
    const targetUrl = new URL(urlStr);
    const payload = body !== undefined ? JSON.stringify(body) : null;
    const reqHeaders = { ...headers };
    if (payload !== null) {
      reqHeaders['Content-Type'] = reqHeaders['Content-Type'] || 'application/json';
      reqHeaders['Content-Length'] = Buffer.byteLength(payload);
    }

    const req = http.request(
      {
        hostname: targetUrl.hostname,
        port: targetUrl.port,
        path: `${targetUrl.pathname}${targetUrl.search}`,
        method,
        headers: reqHeaders,
      },
      (res) => {
        const chunks = [];
        res.on('data', (chunk) => chunks.push(chunk));
        res.on('error', reject);
        res.on('end', () => {
          const text = Buffer.concat(chunks).toString('utf8');
          let data = null;
          if (text) {
            try {
              data = JSON.parse(text);
            } catch {
              return reject(new Error('Invalid JSON response'));
            }
          }
          resolve({ status: res.statusCode || 0, data });
        });
      }
    );

    const timeout = setTimeout(() => {
      req.destroy(new Error('Request timeout'));
    }, timeoutMs);
    req.once('close', () => clearTimeout(timeout));
    req.on('error', reject);
    if (payload !== null) req.write(payload);
    req.end();
  });
}

async function tryDelegateToControlServer(verb, target, options = {}) {
  const tokenFile = options.tokenFile || TOKEN_FILE;
  const instanceTimeoutMs = options.instanceTimeoutMs ?? 2000;
  const pollIntervalMs = options.pollIntervalMs ?? 200;
  const stateTimeoutMs = options.stateTimeoutMs ?? 12000;
  const maxWaitMs = options.maxWaitMs ?? 210000;

  let port;
  let token;
  try {
    const raw = fs.readFileSync(tokenFile, 'utf8');
    const parsed = JSON.parse(raw);
    port = Number(parsed?.port);
    token = parsed?.token;
    if (!Number.isInteger(port) || port <= 0 || port > 65535 || typeof token !== 'string' || !token) {
      return { delegated: false };
    }
  } catch {
    return { delegated: false };
  }

  const baseUrl = `http://127.0.0.1:${port}`;
  try {
    const instanceRes = await requestJson(`${baseUrl}/instance`, { timeoutMs: instanceTimeoutMs });
    if (instanceRes.status !== 200 || instanceRes.data?.product !== 'WMS-Copilot-Dev-Control') {
      return { delegated: false };
    }
  } catch {
    return { delegated: false };
  }

  const deadline = Date.now() + maxWaitMs;
  const headers = { 'x-control-token': token };
  const waitForNextPoll = () => new Promise((resolve) => {
    setTimeout(resolve, Math.min(pollIntervalMs, Math.max(0, deadline - Date.now())));
  });
  let shouldSubmit = true;
  let opId;
  let consecutiveStateFailures = 0;
  while (Date.now() < deadline) {
    if (shouldSubmit) {
      let actionRes;
      try {
        actionRes = await requestJson(`${baseUrl}/api/action`, {
          method: 'POST',
          headers,
          body: { verb, target },
          timeoutMs: Math.min(5000, deadline - Date.now()),
        });
      } catch {
        if (Date.now() >= deadline) break;
        return { delegated: false };
      }

      const actionError = actionRes.data?.error;
      const isBusy = [400, 409].includes(actionRes.status)
        && typeof actionError === 'string'
        && actionError.includes('正在执行');
      if (!isBusy) {
        if (actionRes.status === 400) {
          console.error(redact(actionError || '控制台拒绝执行该操作'));
          process.exitCode = 1;
          return { delegated: true };
        }
        if (actionRes.status !== 202 || actionRes.data?.operation?.id == null) {
          return { delegated: false };
        }
        opId = actionRes.data.operation.id;
      }
      shouldSubmit = false;
      continue;
    }

    let stateRes;
    try {
      stateRes = await requestJson(`${baseUrl}/api/state`, {
        headers,
        timeoutMs: Math.min(stateTimeoutMs, deadline - Date.now()),
      });
    } catch {
      if (Date.now() >= deadline) break;
      consecutiveStateFailures += 1;
      if (consecutiveStateFailures < 3) {
        await waitForNextPoll();
        continue;
      }
      console.error('轮询控制台状态失败，请检查控制台运行状态');
      process.exitCode = 1;
      return { delegated: true };
    }

    consecutiveStateFailures = 0;
    if (opId === undefined) {
      if (stateRes.data?.operation == null) {
        shouldSubmit = true;
      } else {
        await waitForNextPoll();
      }
      continue;
    }

    if (stateRes.status === 403) {
      return { delegated: false };
    }
    if (stateRes.status !== 200) {
      console.error(redact(stateRes.data?.error || `查询控制台状态失败（HTTP ${stateRes.status}）`));
      process.exitCode = 1;
      return { delegated: true };
    }

    if (stateRes.data?.operation?.id !== opId) {
      const lastOp = stateRes.data?.lastOperation;
      if (lastOp?.error) {
        console.error(redact(lastOp.error));
        process.exitCode = 1;
      } else {
        console.info(redact(lastOp?.message || '操作已完成'));
      }
      return { delegated: true };
    }

    await waitForNextPoll();
  }

  console.error(`等待控制台操作超时（超过 ${maxWaitMs / 1000} 秒）`);
  process.exitCode = 1;
  return { delegated: true };
}

module.exports = { Manager, SERVICE_DEFS, redact, tryDelegateToControlServer, TOKEN_FILE, parseNetstatListening };

if (require.main === module) {
  (async () => {
    const verb = process.argv[2];
    const targets = process.argv.slice(3);
    if (targets.length === 0) targets.push('all');
    const validVerbs = ['start', 'stop', 'restart'];
    const validTargets = ['hub', 'agent', 'mcp', 'web', 'infra', 'all'];
    if (!validVerbs.includes(verb) || targets.some((target) => !validTargets.includes(target))) {
      console.error(`用法: node dev-control/manager.cjs <${validVerbs.join('|')}> [<${validTargets.join('|')}> ...]`);
      process.exitCode = 1;
      return;
    }

    for (const target of targets) {
      const delegation = await tryDelegateToControlServer(verb, target);
      if (!delegation.delegated) {
        console.error('提示：控制台 :17332 未就绪或未重启加载新令牌，已回退到本地直连模式。');

        const manager = new Manager();
        const op = manager.action(verb, target);
        while (manager.operation && manager.operation.id === op.id) {
          await new Promise((r) => setTimeout(r, 150));
        }

        const last = manager.lastOperation;
        if (last?.error) {
          console.error(redact(last.error));
          process.exitCode = 1;
        } else {
          console.info(redact(last?.message || '操作已完成'));
        }
      }
      if (process.exitCode) return;
    }
  })().catch((err) => {
    console.error(redact(err?.message || String(err)));
    process.exitCode = 1;
  });
}
