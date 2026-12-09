// Print the resume URL that the "Ask for approval" step recorded for one execution, read-only.
// usage (inside the container): node resumeurl.js <run id>
const sqlite3 = require('/usr/local/lib/node_modules/n8n/node_modules/.pnpm/sqlite3@5.1.7/node_modules/sqlite3');
const db = new sqlite3.Database('/home/node/.n8n/database.sqlite', sqlite3.OPEN_READONLY);
db.get('SELECT data FROM execution_data WHERE executionId = ?', [process.argv[2]], (err, row) => {
  if (err || !row) { console.error(err ? err.message : 'no execution_data row'); process.exit(1); }
  const m = row.data.match(/http:\/\/localhost:5678\/webhook-waiting\/[^"\\]+/);
  console.log(m ? m[0] : 'no resume URL in the execution data');
  db.close();
});
