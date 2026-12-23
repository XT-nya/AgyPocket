// PreInvocation must return a strict hook result, never the gateway's envelope.
import { readFileSync } from 'node:fs';
import { request } from 'node:http';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { json } from 'node:stream/consumers';

async function preInvocation() {
  const runtime = process.env.AGYPOCKET_BACKEND_RUNTIME_FILE || join(
    homedir(), '.gemini', 'antigravity', 'sidecar_data', 'agy-pocket-bridge', 'agypocket_backend.json',
  );
  const { port, secret } = JSON.parse(readFileSync(runtime, 'utf8'));
  if (!Number.isInteger(port) || port < 1 || port > 65535 || typeof secret !== 'string' || !secret) {
    return {};
  }
  const payload = await json(process.stdin);
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) return {};

  const body = JSON.stringify({ event: 'PreInvocation', payload });
  const response = await new Promise((resolve, reject) => {
    const req = request({
      hostname: '127.0.0.1',
      port,
      path: '/api/internal/hook/event',
      method: 'POST',
      agent: false,
      signal: AbortSignal.timeout(1800),
      headers: {
        'Content-Type': 'application/json',
        'Content-Length': Buffer.byteLength(body),
        'X-AgyPocket-Hook-Secret': secret,
      },
    }, resolve);
    req.on('error', reject);
    req.end(body);
  });
  if (response.statusCode !== 200) {
    response.destroy();
    return {};
  }
  const result = await json(response);
  if (result?.terminationBehavior !== 'terminate') return {};
  const output = { terminationBehavior: 'terminate' };
  if (Array.isArray(result.injectSteps) && result.injectSteps.length) {
    output.injectSteps = result.injectSteps;
  }
  return output;
}

// Offline and malformed replies must not block normal desktop invocations.
process.stdout.write(JSON.stringify(await preInvocation().catch(() => ({}))));
