// Drive both ends with a standards implementation, not just an HTTP 101 stub.
const http = require("node:http");
const assert = require("node:assert/strict");
const { once } = require("node:events");
const { WebSocket, WebSocketServer } = require(process.env.UNITAG_TEST_WS_MODULE || "ws");

function get(host, path, headers) {
  return new Promise((resolve, reject) => {
    http.get("http://" + host + path, { headers }, (res) => {
      let body = "";
      res.on("data", chunk => { body += chunk; });
      res.on("end", () => resolve([res.statusCode, body]));
    }).on("error", reject);
  });
}

async function main() {
  if (process.argv[2] === "server") {
    const app = http.createServer((req, res) => res.end(JSON.stringify([
      req.url, req.headers.upgrade || null, req.headers.connection
    ])));
    const ws = new WebSocketServer({ server: app });
    ws.on("connection", (s, req) => {
      s.send(JSON.stringify([req.url, req.headers.origin, req.headers["x-test-proxy-token"]]));
      s.on("message", (data, binary) => s.send(data, { binary }));
    });
    app.listen(0, "127.0.0.1", () => console.log(app.address().port));
    return;
  }
  const host = "127.0.0.1:" + process.argv[3];
  for (const [path, body] of [["/", "root-ok"], ["/neighbour/", "other-ok"]]) {
    assert.deepEqual(await get(host, path, {}), [200, body]);
    assert.deepEqual(await get(host, path, { Connection: "Upgrade", Upgrade: "websocket" }), [200, body]);
  }
  const normal = await fetch("http://" + host + "/demo/info?q=1");
  assert.deepEqual(await normal.json(), ["/info?q=1", null, "close"]);
  for (const headers of [{ Connection: "close", Upgrade: "websocket" },
                         { Connection: "Upgrade", Upgrade: "other" }]) {
    const [status, body] = await get(host, "/demo/info", headers);
    assert.equal(status, 200);
    assert.deepEqual(JSON.parse(body), ["/info", null, "close"]);
  }
  const socket = new WebSocket("ws://" + host + "/demo/socket?q=1", { origin: "https://site.example" });
  const first = once(socket, "message");
  const [upgrade] = await once(socket, "upgrade");
  assert.equal(upgrade.statusCode, 101);
  assert.deepEqual(JSON.parse((await first)[0].toString()), [
    "/socket?q=1", "https://site.example", "private-test-token"
  ]);
  const echo = once(socket, "message");
  socket.send(Buffer.from([0, 127, 255]));
  const [reply, binary] = await echo;
  assert.equal(binary, true);
  assert.deepEqual(reply, Buffer.from([0, 127, 255]));
  const closed = once(socket, "close");
  socket.close(1000);
  assert.equal((await closed)[0], 1000);
}
main().catch(e => { console.error(e); process.exit(1); });
