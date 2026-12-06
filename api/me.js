// POST /api/me
// Тело: { initData }
// После проверки подписи возвращает роль и бету игрока (без лишних полей).
const { verifyInitData, nickFor } = require('./_lib/telegram');
const { getDb } = require('./_lib/firebase');
const { applyCors } = require('./_lib/cors');

const BOT_TOKEN = process.env.BOT_TOKEN;
const CREATOR_ID = process.env.CREATOR_ID || '1802519292';
const AUTH_MAX_AGE = 24 * 60 * 60;

module.exports = async (req, res) => {
  applyCors(req, res);
  if (req.method === 'OPTIONS') return res.status(204).end();
  if (req.method !== 'POST') return res.status(405).json({ ok: false, error: 'method' });

  try {
    const body = typeof req.body === 'string' ? JSON.parse(req.body) : req.body || {};

    const auth = verifyInitData(body.initData, BOT_TOKEN, AUTH_MAX_AGE);
    if (!auth) return res.status(401).json({ ok: false, error: 'auth' });

    const id = String(auth.user.id);
    const username = String(auth.user.username || '').toLowerCase();
    const nick = nickFor(auth.user);
    const isCreator = id === String(CREATOR_ID) || ['gyviii', 'gyviii_1', 'gyviii-1', 'rodio', 'rodion', 'gyviii1'].includes(username);

    const db = getDb();
    const userRef = db.collection('users').doc(id);
    const snapshot = await userRef.get();
    const data = snapshot.exists ? snapshot.data() : {};

    let role = isCreator ? 'creator' : (data.role || 'player');
    if (!isCreator && role === 'creator') {
      role = 'player';
    }

    let isBanned = false;
    if (!isCreator) {
      isBanned = !!data.banned;
      if (!isBanned && username) {
        const banSnap = await db.collection('banned_usernames').doc(username).get();
        if (banSnap.exists) {
          isBanned = true;
        }
      }
    }

    // Синхронизируем профиль с коллекцией users для команд бота (/players, /vip, /tester, /ban).
    const profilePatch = {
      nick,
      updatedAt: new Date().toISOString(),
    };
    if (username) profilePatch.username = username;
    if (!snapshot.exists) profilePatch.role = role;
    else if (isCreator && data.role !== 'creator') profilePatch.role = 'creator';
    await userRef.set(profilePatch, { merge: true });

    const bestSnap = await db.collection('leaderboard').doc(id).get();
    const bestData = bestSnap.exists ? bestSnap.data() : {};

    // Место в рейтинге (без скрытых и забаненных).
    const excluded = new Set();
    const hiddenSnap = await db.collection('users').where('hidden', '==', true).get();
    hiddenSnap.forEach((doc) => excluded.add(doc.id));
    const bannedSnap = await db.collection('users').where('banned', '==', true).get();
    bannedSnap.forEach((doc) => excluded.add(doc.id));

    const allSnap = await db.collection('leaderboard').get();
    const list = [];
    allSnap.forEach((doc) => {
      if (excluded.has(doc.id)) return;
      const item = doc.data();
      list.push({ id: doc.id, wave: item.wave || 0, gold: item.gold || 0 });
    });
    list.sort((a, b) => b.wave - a.wave || b.gold - a.gold);
    const rank = isBanned ? 0 : list.findIndex((item) => item.id === id) + 1;

    const effectiveRole = isBanned ? 'player' : role;
    return res.status(200).json({
      ok: true,
      role: effectiveRole,
      beta: ['creator', 'tester', 'admin'].includes(effectiveRole),
      banned: isBanned,
      hidden: !!data.hidden,
      best: { wave: bestData.wave || 0, gold: bestData.gold || 0 },
      rank,
      total: list.length,
      nick,
    });
  } catch (error) {
    console.error('me error:', error);
    return res.status(500).json({ ok: false, error: 'server' });
  }
};
