// Cube Core 1.8.39, adapted from my assignment 3. REST calls need an HS256 token signed with CUBEJS_API_SECRET, which
// only the application server holds. The role in the token becomes the access-policy group; a token that is
// incomplete for its role gets no group, so every view denies it.
const crypto = require('crypto');

const ID = (text) => typeof text === 'string' && /^[A-Za-z0-9-]+$/.test(text);
const SCOPE = {
  admin: () => true,
  branch: (claims) => ID(claims.branch_id),
  feature_service: (claims) => ID(claims.customer_id), // the fraud features: one sender's own history
};
const SQL_ACCOUNTS = {
  report_admin: { password: process.env.CUBE_SQL_ADMIN_PASSWORD, context: { role: 'admin' } },
  report_b001: { password: process.env.CUBE_SQL_B001_PASSWORD, context: { role: 'branch', branch_id: 'B001' } },
  report_b002: { password: process.env.CUBE_SQL_B002_PASSWORD, context: { role: 'branch', branch_id: 'B002' } },
};
const digest = (text) => crypto.createHash('sha256').update(text).digest();

module.exports = {
  scheduledRefreshTimer: false,
  jwt: { algorithms: ['HS256'] },
  http: { cors: { origin: false } },
  contextToGroups: ({ securityContext: claims }) =>
    (claims && Number.isFinite(claims.exp) && Object.hasOwn(SCOPE, claims.role) && SCOPE[claims.role](claims) ? [claims.role] : []),
  checkSqlAuth: async (req, username, password) => {
    const account = typeof username === 'string' && Object.hasOwn(SQL_ACCOUNTS, username) ? SQL_ACCOUNTS[username] : null;

    if (!account || !account.password || typeof password !== 'string' || !crypto.timingSafeEqual(digest(password), digest(account.password))) {
      throw new Error('Incorrect user name or password');
    }

    return { password, superuser: false, securityContext: { ...account.context, exp: Math.floor(Date.now() / 1000) + 86400 } };
  },
  // `cache`, not `cacheMode`: the gateway normalises the query again and ignores `cacheMode` set here (found in assignment 3).
  queryRewrite: (query) => ({ ...query, cache: 'no-cache' }),
};
