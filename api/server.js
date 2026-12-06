// Локальный HTTP-сервер для запуска тех же Vercel API-обработчиков (/api/*) на VPS.
const http = require('http');

const routes = {
  '/api/me': require('./me'),
  '/api/save': require('./save'),
  '/api/settings': require('./settings'),
  '/api/top': require('./top'),
};

const PORT = parseInt(process.env.PORT || '3001', 10);
const HOST = process.env.HOST || '127.0.0.1';
const MAX_BODY_BYTES = 1024 * 64;

function makeResponse(res) {
  return {
    setHeader: (k, v) => res.setHeader(k, v),
    status(code) {
      res.statusCode = code;
      return this;
    },
    json(data) {
      if (!res.headersSent) {
        res.setHeader('Content-Type', 'application/json; charset=utf-8');
      }
      res.end(JSON.stringify(data));
      return this;
    },
    end(chunk) {
      res.end(chunk);
      return this;
    },
  };
}

function readJsonBody(req) {
  return new Promise((resolve, reject) => {
    if (req.method === 'GET' || req.method === 'HEAD' || req.method === 'OPTIONS') {
      resolve({});
      return;
    }
    const chunks = [];
    let size = 0;
    req.on('data', (chunk) => {
      size += chunk.length;
      if (size > MAX_BODY_BYTES) {
        req.destroy();
        reject(new Error('Payload too large'));
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => {
      const raw = Buffer.concat(chunks).toString('utf8');
      if (!raw) {
        resolve({});
        return;
      }
      try {
        resolve(JSON.parse(raw));
      } catch (e) {
        reject(e);
      }
    });
    req.on('error', reject);
  });
}

const server = http.createServer(async (req, res) => {
  const pathOnly = (req.url || '/').split('?')[0];
  const handler = routes[pathOnly];
  if (!handler) {
    res.statusCode = 404;
    res.setHeader('Content-Type', 'application/json; charset=utf-8');
    res.end(JSON.stringify({ ok: false, error: 'not_found' }));
    return;
  }

  try {
    req.body = await readJsonBody(req);
  } catch (_) {
    res.statusCode = 400;
    res.setHeader('Content-Type', 'application/json; charset=utf-8');
    res.end(JSON.stringify({ ok: false, error: 'bad_json' }));
    return;
  }

  try {
    await handler(req, makeResponse(res));
  } catch (err) {
    console.error('VPS API error:', err);
    if (!res.headersSent) {
      res.statusCode = 500;
      res.setHeader('Content-Type', 'application/json; charset=utf-8');
    }
    if (!res.writableEnded) {
      res.end(JSON.stringify({ ok: false, error: 'server' }));
    }
  }
});

server.listen(PORT, HOST, () => {
  console.log(`SporeTD API listening on http://${HOST}:${PORT}`);
});
