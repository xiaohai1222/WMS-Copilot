'use strict';

const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const { Manager, redact } = require('./manager.cjs');

const PORT = 17332;
const PRODUCT_ID = 'WMS-Copilot-Dev-Control';
const TOKEN = crypto.randomBytes(32).toString('hex');
const NONCE = crypto.randomBytes(18).toString('base64');

function createServer(manager = new Manager()) {
  return http.createServer(async (req, res) => {
    const host = req.headers.host;
    if (![`127.0.0.1:${PORT}`, `localhost:${PORT}`].includes(host)) {
      res.writeHead(403);
      return res.end('Forbidden');
    }
    const origin = req.headers.origin;
    if (origin && ![`http://127.0.0.1:${PORT}`, `http://localhost:${PORT}`].includes(origin)) {
      res.writeHead(403);
      return res.end('Forbidden');
    }

    res.setHeader('Cache-Control', 'no-store');
    res.setHeader('X-Content-Type-Options', 'nosniff');
    res.setHeader('Referrer-Policy', 'no-referrer');
    res.setHeader(
      'Content-Security-Policy',
      `default-src 'none'; script-src 'nonce-${NONCE}'; style-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'`
    );

    const url = new URL(req.url, `http://127.0.0.1:${PORT}`);
    const json = (value, status = 200) => {
      res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8' });
      res.end(JSON.stringify(value));
    };

    try {
      if (req.method === 'GET' && url.pathname === '/favicon.ico') {
        const iconPath = path.join(__dirname, 'wms-control.ico');
        if (fs.existsSync(iconPath)) {
          res.writeHead(200, { 'Content-Type': 'image/x-icon' });
          return res.end(fs.readFileSync(iconPath));
        }
        res.writeHead(204);
        return res.end();
      }
      if (req.method === 'GET' && url.pathname === '/instance') {
        return json({ product: PRODUCT_ID, version: 1, pid: process.pid });
      }
      if (req.method === 'GET' && url.pathname === '/') {
        const page = fs
          .readFileSync(path.join(__dirname, 'index.html'), 'utf8')
          .replaceAll('__TOKEN__', TOKEN)
          .replaceAll('__NONCE__', NONCE);
        res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
        return res.end(page);
      }

      if (req.headers['x-control-token'] !== TOKEN) {
        return json({ error: '会话令牌已失效，请刷新控制台页面' }, 403);
      }
      if (req.method === 'GET' && url.pathname === '/api/state') {
        return json(await manager.state());
      }
      if (req.method === 'GET' && url.pathname === '/api/logs') {
        return json({ text: await manager.logs(url.searchParams.get('service')) });
      }
      if (req.method === 'GET' && url.pathname === '/api/agent-feed') {
        return json(manager.agentFeed());
      }
      if (req.method === 'POST' && ['/api/action', '/api/events/clear', '/api/terminal', '/api/sync-env'].includes(url.pathname)) {
        if (!String(req.headers['content-type'] || '').startsWith('application/json')) {
          return json({ error: '需要 JSON 请求' }, 415);
        }
        const chunks = [];
        let length = 0;
        for await (const chunk of req) {
          length += chunk.length;
          if (length > 8192) return json({ error: '请求过大' }, 413);
          chunks.push(chunk);
        }
        const body = JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}');
        if (url.pathname === '/api/events/clear') {
          manager.clearEvents();
          return json({ ok: true });
        }
        if (url.pathname === '/api/terminal') {
          return json(await manager.openAgentTerminal(body.mode || 'both'));
        }
        if (url.pathname === '/api/sync-env') {
          return json(manager.syncEnv({ reindexKb: Boolean(body.reindexKb) }), 202);
        }
        return json({ operation: manager.action(body.verb, body.target || 'all') }, 202);
      }
      return json({ error: '接口不存在' }, 404);
    } catch (e) {
      return json({ error: redact(e.message) }, 400);
    }
  });
}

if (require.main === module) {
  const server = createServer();
  server.requestTimeout = 15000;
  server.headersTimeout = 10000;
  server.listen(PORT, '127.0.0.1', () => {
    console.info(`WMS-Copilot 控制台已启动：http://127.0.0.1:${PORT}`);
  });
  server.on('error', (e) => {
    console.error(e.code === 'EADDRINUSE' ? `端口 ${PORT} 已被占用` : redact(e.message));
    process.exitCode = 1;
  });
}

module.exports = { createServer, PORT, PRODUCT_ID };
