import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import http from "node:http";
import tls from "node:tls";
import { test as nodeTest } from "node:test";
import { fetchPublic } from "../agent_manage/adapters/dsh/v0_2_2_rc1/project_tools.mjs";

const url = "http://public.example.org/page";
const test = existsSync("/usr/bin/python3") ? nodeTest : nodeTest.skip;

async function fixture(t, reply) {
  const requests = [];
  const proxy = http.createServer((req, res) => {
    requests.push(req.url);
    reply(req, res, requests.length);
  });
  await new Promise(resolve => proxy.listen(0, "127.0.0.1", resolve));
  t.after(() => proxy.close());
  const origin = "http://127.0.0.1:" + proxy.address().port;
  return {requests, read: (path = url, signal, follow = true) => fetchPublic(path, origin, signal, follow)};
}

test("permanent errors and rate limits are actionable, sanitized and never retried", async t => {
  const {read, requests} = await fixture(t, (req, res) => {
    res.writeHead(Number(new URL(req.url).pathname.slice(1)), {"Retry-After": "60"});
    res.end("private-error-body");
  });
  for (const status of [403, 404, 429]) {
    await assert.rejects(read("http://public.example.org/" + status + "?token=secret"), err => {
      assert.match(err.message, new RegExp("HTTP_" + status));
      assert.doesNotMatch(err.message, /secret|private-error-body|127\.0\.0/);
      return true;
    });
  }
  assert.equal(requests.length, 3);
});

test("retry one transient failure, then follow a validated relative redirect", async t => {
  const {read, requests} = await fixture(t, (_, res, n) => {
    if (n === 1) return res.writeHead(503).end();
    if (n === 2) return res.writeHead(302, {Location: "/next"}).end();
    res.writeHead(200, {"Content-Type": "application/json"}).end('{"a":1}');
  });
  const doc = await read();
  assert.equal(doc.text, '{"a":1}');
  assert.equal(doc.source, "http://public.example.org/next");
  assert.deepEqual(requests, [url, url, doc.source]);
});

test("retry budget spans redirects, not one retry per hop", async t => {
  const {read, requests} = await fixture(t, (_, res, n) => {
    if (n === 2) return res.writeHead(302, {Location: "/next"}).end();
    res.writeHead(503).end();
  });
  await assert.rejects(read(), /HTTP_503/);
  assert.equal(requests.length, 3);
});

test("respect Retry-After and do not follow non-public redirects", async t => {
  const {read, requests} = await fixture(t, (_, res, n) => {
    if (n === 1) return res.writeHead(503, {"Retry-After":"120"}).end();
    res.writeHead(302, {Location: "https://127.0.0.1/private"}).end();
  });
  await assert.rejects(read(), /HTTP_503/);
  await assert.rejects(read(), /INVALID_URL/);
  assert.equal(requests.length, 2);
});

test("HTTPS stays on the proxy and rejects an untrusted origin certificate",
  {skip: !existsSync("/usr/bin/openssl")}, async t => {
    const pem = execFileSync("/usr/bin/openssl", ["req", "-x509", "-newkey", "rsa:2048",
      "-nodes", "-keyout", "-", "-out", "-", "-days", "1", "-subj", "/CN=public.example.org"],
      {stdio:["ignore", "pipe", "ignore"]});
    const origin = tls.createServer({cert:pem, key:pem});
    const targets = [];
    const proxy = http.createServer();
    proxy.on("connect", (req, socket) => {
      targets.push(req.url);
      socket.write("HTTP/1.1 200 Connection established\r\n\r\n");
      origin.emit("connection", socket);
    });
    await new Promise(resolve => proxy.listen(0, "127.0.0.1", resolve));
    t.after(() => proxy.close());
    await assert.rejects(fetchPublic("https://public.example.org/page",
      "http://127.0.0.1:" + proxy.address().port, undefined, true), /TLS_ERROR/);
    assert.deepEqual(targets, ["public.example.org:443"]);
  });

test("partial HTTP responses cannot verify published content", async t => {
  const {read} = await fixture(t, (_, res) => res.writeHead(206,
    {"Content-Type":"text/plain", "Content-Range":"bytes 0-2/56"}).end("abc"));
  const page = await read();
  assert.equal(page.truncated, true);
  assert.equal(page.sha256, undefined);
  await assert.rejects(read(url, undefined, false), /TOO_LARGE/);
});

test("extract readable HTML but preserve the source digest", async t => {
  const html = "<html><head><style>secret</style></head><body><nav>menu</nav>" +
    "<main><p>News &amp; facts</p><script>secret</script><p>More</p></main></body></html>";
  const {read} = await fixture(t, (_, res) => res.writeHead(200, {"Content-Type":"text/html; charset=utf-8"}).end(html));
  const doc = await read();
  assert.equal(doc.text, "News & facts\nMore");
  assert.equal(doc.untrusted, true);
  assert.equal(doc.sha256, createHash("sha256").update(html).digest("hex"));
  assert.equal((await read(url, undefined, false)).text, html);
});

test("large responses return bounded text without a full-file digest; verification fails closed", async t => {
  const {read} = await fixture(t, (req, res) => {
    if (req.url.endsWith("fixed")) res.setHeader("Content-Length", "550000");
    res.writeHead(200, {"Content-Type":"text/plain"}).end("x".repeat(550000));
  });
  for (const suffix of ["fixed", "chunked"]) {
    const doc = await read(url + suffix);
    assert.equal(doc.text, "x".repeat(24000));
    assert.equal(doc.truncated, true);
    assert.equal(doc.sha256, undefined);
    await assert.rejects(read(url + suffix, undefined, false), /TOO_LARGE/);
  }
});

test("non-text, empty dynamic pages and redirect loops are not transient", async t => {
  const {read, requests} = await fixture(t, (req, res) => {
    if (req.url.endsWith("loop")) return res.writeHead(302, {Location:req.url}).end();
    if (req.url.endsWith("empty")) return res.writeHead(200, {"Content-Type":"text/html"}).end("<script>js()</script>");
    res.writeHead(200, {"Content-Type":"image/png"}).end("not text");
  });
  await assert.rejects(read(), /NOT_TEXT/);
  await assert.rejects(read(url+"empty"), /NO_READABLE_TEXT/);
  await assert.rejects(read(url+"loop"), /REDIRECT_LOOP/);
  assert.equal(requests.length, 3);
});

test("abort terminates the in-flight attempt without retry", async t => {
  const controller = new AbortController();
  const {read, requests} = await fixture(t, (_, res) => {
    controller.abort();
    res.end();
  });
  await assert.rejects(read(url, controller.signal), {name:"AbortError"});
  assert.equal(requests.length, 1);
});
