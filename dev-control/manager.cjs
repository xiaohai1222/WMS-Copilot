'use strict';

const fs = require('node:fs');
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

async function inspectPortOwners(ports) {
  const portList = ports.join(',');
  const psScript = `
    $ports = @(${portList})
    $conns = Get-NetTCPConnection -LocalPort $ports -State Listen -ErrorAction SilentlyContinue | Sort-Object LocalPort, OwningProcess -Unique
    $result = @()
    foreach ($c in $conns) {
      $p = Get-CimInstance Win32_Process -Filter "ProcessId=$($c.OwningProcess)" -ErrorAction SilentlyContinue
      $result += [PSCustomObject]@{
        port = [int]$c.LocalPort
        pid = [int]$c.OwningProcess
        name = if ($p) { [string]$p.Name } else { '' }
        cmd = if ($p) { [string]$p.CommandLine } else { '' }
      }
    }
    $result | ConvertTo-Json -Compress
  `;
  const res = await execAsync('powershell.exe', ['-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', psScript], { timeout: 8000 });
  if (!res.ok || !res.stdout.trim()) return {};
  try {
    const parsed = JSON.parse(res.stdout.trim());
    const list = Array.isArray(parsed) ? parsed : [parsed];
    const byPort = {};
    for (const item of list) {
      if (!byPort[item.port]) byPort[item.port] = [];
      byPort[item.port].push(item);
    }
    return byPort;
  } catch {
    return {};
  }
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
    await new Promise((r) => setTimeout(r, 400));
  }
  return false;
}

class Manager {
  constructor() {
    ensureRuntimeDir();
    this.events = [];
    this.operation = null;
    this.lastOperation = null;
    this.opSeq = 0;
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
      if (running) {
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
    if (serviceId === 'sync') {
      const file = logFilePath('sync');
      if (!fs.existsSync(file)) return '暂无环境同步日志（点击顶部「同步环境」按钮即可执行跨机迁移与环境校验）';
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
        if (verb === 'start') {
          await this._startInfra();
          await this._startProcess('mcp');
          await this._startProcess('agent');
          await this._startProcess('web');
          await this._startProcess('hub');
          this._finishOp(op, '一键启动完成，全栈服务与调度中心已就绪');
        } else if (verb === 'stop') {
          await this._stopProcess('hub');
          await this._stopProcess('web');
          await this._stopProcess('agent');
          await this._stopProcess('mcp');
          this._finishOp(op, '已停止调度中心、前端、网关和工具服务（数据库容器保留运行，如需关闭可点基础底座的停止）');
        } else {
          await this._stopProcess('hub');
          await this._stopProcess('web');
          await this._stopProcess('agent');
          await this._stopProcess('mcp');
          await this._startInfra();
          await this._startProcess('mcp');
          await this._startProcess('agent');
          await this._startProcess('web');
          await this._startProcess('hub');
          this._finishOp(op, '一键重启完成，全栈服务与调度中心已重新拉起');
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
    this.operation.message = '正在检查并启动 Docker 基础底座（PG + Langfuse）…';
    const res = await execAsync(DOCKER_EXE, ['compose', '-f', COMPOSE_FILE, 'up', '-d'], { cwd: ROOT, timeout: 60000 });
    if (!res.ok) throw new Error(`Docker 启动失败，请确认 Docker Desktop 已打开：${res.stderr || res.error}`);
    await waitUntilPort(5435, true, 15000);
    this.addEvent('基础底座（PG 5435 + Langfuse 3100）已运行');
  }

  async _stopInfra() {
    this.operation.message = '正在停止 Docker 基础底座…';
    const res = await execAsync(DOCKER_EXE, ['compose', '-f', COMPOSE_FILE, 'stop'], { cwd: ROOT, timeout: 30000 });
    if (!res.ok) throw new Error(`Docker 停止失败：${res.stderr || res.error}`);
    this.addEvent('基础底座容器已停止');
  }

  async _startProcess(serviceId) {
    const def = SERVICE_DEFS.find((s) => s.id === serviceId);
    const port = def.ports[0];
    this.operation.message = `正在启动 ${def.name}…`;

    const owners = await inspectPortOwners([port]);
    const list = owners[port] || [];
    const mine = list.find((o) => isOwnedByProject(def, o));
    if (mine) {
      this.addEvent(`${def.name} 已在运行（PID ${mine.pid}），自动跳过重复启动`);
      return;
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

    // Windows 上必须使用 detached: false + windowsHide: true（对应 CREATE_NO_WINDOW），
    // 否则 Next.js 16 内部 fork 出的 next-server 子进程会因无控制台宿主而弹出空白黑框。
    const child = spawn(def.cmd, def.args, {
      cwd: def.cwd,
      detached: false,
      windowsHide: true,
      stdio: ['ignore', outFd, outFd],
      env: { ...process.env, PYTHONUTF8: '1', PYTHONUNBUFFERED: '1' },
    });
    child.unref();
    fs.closeSync(outFd);
    savePid(serviceId, child.pid);

    const ready = await waitUntilPort(port, true, serviceId === 'web' ? 20000 : 15000);
    if (ready) {
      this.addEvent(`${def.name} 启动成功（端口 :${port}，PID ${child.pid}）`);
    } else {
      this.addEvent(`${def.name} 启动命令已下发（PID ${child.pid}），端口仍在预热，可点“最近日志”查看进度`);
    }
  }

  async _stopProcess(serviceId) {
    const def = SERVICE_DEFS.find((s) => s.id === serviceId);
    const port = def.ports[0];
    this.operation.message = `正在停止 ${def.name}…`;

    const pidsToKill = new Set();
    const saved = readSavedPids();
    if (saved[serviceId]) pidsToKill.add(saved[serviceId]);

    const owners = await inspectPortOwners([port]);
    for (const o of owners[port] || []) {
      if (isOwnedByProject(def, o)) pidsToKill.add(o.pid);
    }

    for (const pid of pidsToKill) {
      await killProcessTree(pid);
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

module.exports = { Manager, SERVICE_DEFS, redact };
