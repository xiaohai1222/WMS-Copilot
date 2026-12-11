'use strict';

const assert = require('node:assert/strict');
const { execFile } = require('node:child_process');
const { once } = require('node:events');
const { mkdtempSync, rmdirSync, rmSync, writeFileSync } = require('node:fs');
const http = require('node:http');
const { tmpdir } = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { promisify } = require('node:util');
const { TOKEN_FILE, tryDelegateToControlServer, parseNetstatListening } = require('./manager.cjs');

const busyError = { error: '正在执行：正在启动 MCP…，请稍候' };
const accepted = { operation: { id: 2 } };
const completed = { operation: null, lastOperation: { id: 2, message: '重启完成' } };

function json(res, status, body) {
  res.writeHead(status, { 'Content-Type': 'application/json' });
  res.end(JSON.stringify(body));
}

async function mockControlServer(t, { action, state }) {
  const calls = [];
  const server = http.createServer(async (req, res) => {
    if (req.method === 'GET' && req.url === '/instance') {
      return json(res, 200, { product: 'WMS-Copilot-Dev-Control' });
    }
    if (req.headers['x-control-token'] !== 'mock-control-token') {
      return json(res, 403, { error: '会话令牌已失效' });
    }
    if (req.method === 'POST' && req.url === '/api/action') {
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const body = JSON.parse(Buffer.concat(chunks).toString('utf8'));
      calls.push(`POST ${body.verb} ${body.target}`);
      return action(res, body);
    }
    if (req.method === 'GET' && req.url === '/api/state') {
      calls.push('GET state');
      return state(res);
    }
    return json(res, 404, { error: '未知接口' });
  });
  t.after(() => {
    server.closeAllConnections();
    return new Promise((resolve) => server.close(resolve));
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');

  const directory = mkdtempSync(path.join(tmpdir(), 'wms-manager-test-'));
  const tokenFile = path.join(directory, 'control-token.json');
  t.after(() => {
    rmSync(tokenFile, { force: true });
    rmdirSync(directory);
  });
  writeFileSync(tokenFile, JSON.stringify({ port: server.address().port, token: 'mock-control-token' }));
  return { tokenFile, calls };
}

async function delegate(t, tokenFile, options = {}) {
  const errors = t.mock.method(console, 'error', () => {});
  t.mock.method(console, 'info', () => {});
  const initialExitCode = process.exitCode;
  process.exitCode = undefined;
  try {
    const result = await tryDelegateToControlServer('restart', 'mcp', {
      tokenFile,
      pollIntervalMs: 5,
      maxWaitMs: 2000,
      ...options,
    });
    assert.deepEqual(result, { delegated: true });
    return { exitCode: process.exitCode, errors: errors.mock.calls.map(({ arguments: args }) => args[0]) };
  } finally {
    process.exitCode = initialExitCode;
  }
}

test('忙锁 400 时等待控制台空闲，再提交并完成操作', async (t) => {
  let submissions = 0;
  let polls = 0;
  const { tokenFile, calls } = await mockControlServer(t, {
    action: (res) => ++submissions === 1 ? json(res, 400, busyError) : json(res, 202, accepted),
    state: (res) => {
      polls += 1;
      if (polls === 1) return json(res, 200, { operation: { id: 1 } });
      if (polls === 2) return json(res, 200, { operation: null, lastOperation: { id: 1, error: '上一操作失败' } });
      json(res, 200, completed);
    },
  });

  assert.deepEqual(await delegate(t, tokenFile), { exitCode: undefined, errors: [] });
  assert.deepEqual(calls, ['POST restart mcp', 'GET state', 'GET state', 'POST restart mcp', 'GET state']);
});

test('状态轮询遇到一次断连和一次请求超时后可以恢复', async (t) => {
  let polls = 0;
  const { tokenFile, calls } = await mockControlServer(t, {
    action: (res) => json(res, 202, accepted),
    state: (res) => {
      polls += 1;
      if (polls === 1) return res.destroy();
      if (polls === 2) return; // 保持连接，触发客户端请求超时。
      json(res, 200, completed);
    },
  });

  assert.deepEqual(await delegate(t, tokenFile, { stateTimeoutMs: 150 }), { exitCode: undefined, errors: [] });
  assert.deepEqual(calls, ['POST restart mcp', 'GET state', 'GET state', 'GET state']);
});

test('成功轮询重置失败计数，随后连续三次断连才报错', async (t) => {
  let polls = 0;
  const { tokenFile } = await mockControlServer(t, {
    action: (res) => json(res, 202, accepted),
    state: (res) => {
      if (++polls === 3) return json(res, 200, accepted);
      res.destroy();
    },
  });

  assert.deepEqual(await delegate(t, tokenFile), {
    exitCode: 1,
    errors: ['轮询控制台状态失败，请检查控制台运行状态'],
  });
  assert.equal(polls, 6);
});

test('忙锁 409 持续到等待期限时以失败退出', async (t) => {
  const { tokenFile, calls } = await mockControlServer(t, {
    action: (res) => json(res, 409, busyError),
    state: (res) => json(res, 200, { operation: { id: 1 } }),
  });

  const result = await delegate(t, tokenFile, { maxWaitMs: 200, pollIntervalMs: 20 });
  assert.deepEqual(result, { exitCode: 1, errors: ['等待控制台操作超时（超过 0.2 秒）'] });
  assert.equal(calls[0], 'POST restart mcp');
  assert.ok(calls.length >= 2);
  assert.ok(calls.slice(1).every((call) => call === 'GET state'));
});

test('普通 400 立即失败，不轮询或重试操作', async (t) => {
  const { tokenFile, calls } = await mockControlServer(t, {
    action: (res) => json(res, 400, { error: '非法操作' }),
    state: (res) => json(res, 200, completed),
  });

  assert.deepEqual(await delegate(t, tokenFile), { exitCode: 1, errors: ['非法操作'] });
  assert.deepEqual(calls, ['POST restart mcp']);
});

test('CLI 预先校验全部目标，串行执行并在首个失败时停止', async (t) => {
  let failingTarget;
  const { tokenFile, calls } = await mockControlServer(t, {
    action: (res, { target }) => target === failingTarget
      ? json(res, 400, { error: '非法操作' })
      : json(res, 202, accepted),
    state: (res) => json(res, 200, completed),
  });
  // 在子进程重定向令牌读取，避免改写真实控制台的令牌。
  const bootstrap = `
    const fs = require('node:fs');
    const [managerFile, realTokenFile, mockTokenFile, ...args] = process.argv.slice(1);
    const readFileSync = fs.readFileSync;
    fs.readFileSync = (file, ...options) =>
      readFileSync(file === realTokenFile ? mockTokenFile : file, ...options);
    process.argv = [process.execPath, managerFile, ...args];
    require('node:module').runMain();
  `;
  const runCli = (...args) => promisify(execFile)(process.execPath, [
    '-e', bootstrap, require.resolve('./manager.cjs'), TOKEN_FILE, tokenFile, 'restart', ...args,
  ], { timeout: 5000 });

  await assert.rejects(runCli('mcp', 'unknown'), { code: 1 });
  assert.deepEqual(calls, []);

  await runCli();
  await runCli('mcp', 'agent', 'web');
  assert.deepEqual(calls, [
    'POST restart all', 'GET state',
    'POST restart mcp', 'GET state',
    'POST restart agent', 'GET state',
    'POST restart web', 'GET state',
  ]);

  calls.length = 0;
  failingTarget = 'agent';
  await assert.rejects(runCli('mcp', 'agent', 'web'), { code: 1 });
  assert.deepEqual(calls, ['POST restart mcp', 'GET state', 'POST restart agent']);
});

test('parseNetstatListening 解析 IPv4/IPv6、去重、过滤非 LISTENING 及未命中端口', () => {
  const sample = `
Active Connections

  Proto  Local Address          Foreign Address        State           PID
  TCP    0.0.0.0:8100           0.0.0.0:0              LISTENING       1234
  TCP    127.0.0.1:8100         0.0.0.0:0              LISTENING       1234
  TCP    [::]:8100              [::]:0                 LISTENING       5678
  TCP    [::1]:8101             [::]:0                 LISTENING       2345
  TCP    127.0.0.1:8100         127.0.0.1:50123        ESTABLISHED     9999
  TCP    127.0.0.1:8200         0.0.0.0:0              TIME_WAIT       0
  TCP    127.0.0.1:9999         0.0.0.0:0              LISTENING       7777
  UDP    0.0.0.0:8100           *:*                                    8888
`;

  assert.deepEqual(parseNetstatListening(sample, [8100, 8101, 8200]), [
    { port: 8100, pid: 1234 },
    { port: 8100, pid: 5678 },
    { port: 8101, pid: 2345 },
  ]);

  assert.deepEqual(parseNetstatListening(sample, new Set([8101])), [
    { port: 8101, pid: 2345 },
  ]);

  assert.deepEqual(parseNetstatListening(sample, [3001, 5435]), []);
  assert.deepEqual(parseNetstatListening('', [8100]), []);
});
