// Print the resume URL that the "Ask for approval" step recorded for one execution, read-only.
// usage (inside the container): node resumeurl.js <run id>
const pnpm = '/usr/local/lib/node_modules/n8n/node_modules/.pnpm/';
// the name of this folder changes between n8n versions
const sqlite3 = require(pnpm + require('fs').readdirSync(pnpm).find(d => d.startsWith('sqlite3@')) + '/node_modules/sqlite3');
const db = new sqlite3.Database('/home/node/.n8n/database.sqlite', sqlite3.OPEN_READONLY);
db.get('SELECT data FROM execution_data WHERE executionId = ?', [process.argv[2]], (err, row) => {
  if (err || !row) { console.error(err ? err.message : 'no execution_data row'); process.exit(1); }
  const m = row.data.match(/http:\/\/localhost:5678\/webhook-waiting\/[^"\\]+/);
  console.log(m ? m[0] : 'no resume URL in the execution data');
  db.close();
});
