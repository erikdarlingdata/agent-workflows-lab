// Print the newest n8n executions from the SQLite store, read-only.
// usage (inside the container): node status.js
const pnpm = '/usr/local/lib/node_modules/n8n/node_modules/.pnpm/';
// the name of this folder changes between n8n versions
const sqlite3 = require(pnpm + require('fs').readdirSync(pnpm).find(d => d.startsWith('sqlite3@')) + '/node_modules/sqlite3');
const db = new sqlite3.Database('/home/node/.n8n/database.sqlite', sqlite3.OPEN_READONLY);
db.all(
  `SELECT id, workflowId, status, finished, mode, retryOf, retrySuccessId, startedAt, stoppedAt, waitTill
     FROM execution_entity
    ORDER BY CAST(id AS INTEGER) DESC
    LIMIT 12`,
  (err, rows) => {
    if (err) { console.error(err.message); process.exit(1); }
    for (const r of rows) console.log(JSON.stringify(r));
    db.close();
  });
