// Forward 127.0.0.1:5151 inside the n8n container to the MCP server of Performance Monitor Lite on the host.
// Lite listens on localhost only and answers 400 to any other Host header, such as host.docker.internal.
// This relay runs in the network namespace of the n8n container, so n8n calls http://127.0.0.1:5151/
// and Lite sees a localhost Host header. Lite still asks for its token (401 without it).
const net = require('net');

const port = Number(process.env.LITE_MCP_PORT || 5151);

net.createServer(client => {
  const lite = net.connect(port, 'host.docker.internal');
  client.pipe(lite);
  lite.pipe(client);
  lite.on('error', () => client.destroy());
  client.on('error', () => lite.destroy());
}).listen(port, '127.0.0.1');
