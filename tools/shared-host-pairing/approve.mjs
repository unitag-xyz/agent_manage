// Runs as node inside the exact container. Both calls go to its running Gateway,
// which serializes approvals with other device operations. Never edit paired.json.
import fs from 'node:fs';
import { createHash } from 'node:crypto';
import { callGatewayFromCli } from 'openclaw/plugin-sdk/gateway-runtime';

async function approve() {
  const [requestId, publicKey, expectedVersion] = process.argv.slice(2);
  const pkg = JSON.parse(fs.readFileSync('/app/package.json', 'utf8'));
  if (pkg.name !== 'openclaw' || !expectedVersion || pkg.version !== expectedVersion) return false;
  const deviceId = createHash('sha256').update(Buffer.from(publicKey, 'base64url')).digest('hex');
  const config = JSON.parse(fs.readFileSync('/home/node/.openclaw/openclaw.json', 'utf8'));
  const token = config.gateway?.auth?.token;
  if (typeof token !== 'string' || !token) return false;
  const port = config.gateway.port ?? 18789;
  if (!Number.isInteger(port) || port < 1 || port > 65535) return false;
  const opts = {url: `ws://127.0.0.1:${port}`, token, timeout: '1800', json: true};
  const local = {scopes: ['operator.admin'], progress: false};
  const {paired, pending} = await callGatewayFromCli('device.pair.list', opts, {}, local);
  if (paired.some(device => device.deviceId === deviceId)) return false;
  const matches = pending.filter(p => p.deviceId === deviceId);
  const p = matches[0];
  if (matches.length !== 1 || p.requestId !== requestId || p.publicKey !== publicKey ||
      p.clientId !== 'gateway-client' || p.clientMode !== 'backend' || p.isRepair !== false ||
      p.role !== 'operator' || p.roles?.length !== 1 || p.roles[0] !== 'operator' ||
      !Array.isArray(p.scopes) || p.scopes.slice().sort().join(' ') !== 'operator.admin operator.read operator.write')
    return false;
  const result = await callGatewayFromCli('device.pair.approve', opts, {requestId}, local);
  return result?.requestId === requestId && result.device?.deviceId === deviceId;
}

// Never print RPC results, paired credentials, configuration or native errors.
try { process.exit(await approve() ? 0 : 1); } catch { process.exit(1); }
