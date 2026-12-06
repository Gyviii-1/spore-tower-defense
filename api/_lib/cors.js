// CORS: разрешаем запросы с наших доменов (VPS, Vercel, GitHub Pages и localhost).
const DEFAULT_ALLOWED_ORIGINS = [
  'https://170-168-76-97.sslip.io',
  'https://telegram-tower-defense.vercel.app',
  'https://telegram-tower-defense-git-beta-gyviii.vercel.app',
  'https://gyviii-1.github.io',
  'http://localhost:8000',
  'http://127.0.0.1:8000',
];

const VERCEL_PREVIEW_RE = /^https:\/\/telegram-tower-defense(?:-[a-z0-9-]+)?\.vercel\.app$/i;

function applyCors(req, res) {
  const allowed = (process.env.ALLOWED_ORIGINS || '')
    .split(',')
    .map((value) => value.trim())
    .filter(Boolean);
  const origins = allowed.length > 0 ? allowed : DEFAULT_ALLOWED_ORIGINS;

  const origin = req.headers.origin;
  if (origin && (origins.includes(origin) || VERCEL_PREVIEW_RE.test(origin))) {
    res.setHeader('Access-Control-Allow-Origin', origin);
  } else {
    res.setHeader('Access-Control-Allow-Origin', origins[0]);
  }

  res.setHeader('Access-Control-Allow-Methods', 'GET, POST, OPTIONS');
  res.setHeader('Access-Control-Allow-Headers', 'Content-Type');
  res.setHeader('Vary', 'Origin');
}

module.exports = { applyCors };
