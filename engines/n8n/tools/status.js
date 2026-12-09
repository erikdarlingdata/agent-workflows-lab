// Print the newest n8n executions from the SQLite store, read-only.
// usage (inside the container): node status.js
const sqlite3 = require('/usr/local/lib/node_modules/n8n/node_modules/.pnpm/sqlite3@5.1.7/node_modules/sqlite3');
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
