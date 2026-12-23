// Print which steps of one n8n run produced data, and the last step it ran, read-only.
// usage (inside the container): node nodes.js <run id>
// n8n stores run data in the "flatted" format: every string and object is an index into one array.
const pnpm = '/usr/local/lib/node_modules/n8n/node_modules/.pnpm/';
// the name of this folder changes between n8n versions
const sqlite3 = require(pnpm + require('fs').readdirSync(pnpm).find(d => d.startsWith('sqlite3@')) + '/node_modules/sqlite3');
const db = new sqlite3.Database('/home/node/.n8n/database.sqlite', sqlite3.OPEN_READONLY);
db.get('SELECT data FROM execution_data WHERE executionId = ?', [process.argv[2]], (err, row) => {
  if (err || !row) { console.error(err ? err.message : 'no execution_data row'); process.exit(1); }
  const table = JSON.parse(row.data);
  const seen = new Map();
  const resolve = index => {
    const value = table[index];
    if (typeof value !== 'object' || value === null) return value;
    if (seen.has(index)) return seen.get(index);
    const out = Array.isArray(value) ? [] : {};
    seen.set(index, out);
    for (const [key, item] of Object.entries(value)) out[key] = typeof item === 'string' ? resolve(Number(item)) : item;
    return out;
  };
  const result = resolve(0).resultData || {};
  console.log(JSON.stringify({
    steps_with_data: Object.keys(result.runData || {}),
    last_step: result.lastNodeExecuted || null,
    error: result.error ? result.error.message : null
  }));
  db.close();
});
