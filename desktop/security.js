'use strict';

const http = require('http');

const MAX_ROUTE_LENGTH = 2048;
const MAX_IPC_BODY_BYTES = 2 * 1024 * 1024;
const MAX_IPC_RESPONSE_BYTES = 16 * 1024 * 1024;
const SIDECAR_REQUEST_TIMEOUT_MS = 35 * 60 * 1000;
const SAFE_ID = '[A-Za-z0-9._:@-]+';

const GET_ROUTES = [
  /^\/api\/(?:doctor|tools|engagements|history|reports|sessions|dashboard|health|ollama|settings|setup|agents|conversations|tasks|memory|learning|findings|models|search|artifacts|capabilities|license)$/,
  /^\/api\/tools\/host$/,
  /^\/api\/system\/health$/,
  /^\/api\/audit\/verify$/,
  /^\/api\/assets\/graph$/,
  /^\/api\/models\/gguf$/,
  /^\/api\/llamafile$/,
  /^\/api\/reports\/system$/,
  /^\/api\/mobile\/apk$/,
  /^\/api\/desktop\/deb$/,
  /^\/api\/install\/commands$/,
  /^\/api\/agents\/upstream$/,
  /^\/api\/assist\/coverage$/,
  /^\/api\/providers$/,
  /^\/api\/providers\/diagnostics$/,
  /^\/api\/arbitration\/history$/,
  new RegExp(`^/api/arbitration/lineage/${SAFE_ID}$`),
  /^\/api\/dependencies(?:\/proposal)?$/,
  new RegExp(`^/api/operations/${SAFE_ID}$`),
  new RegExp(`^/api/sessions/${SAFE_ID}/events$`),
  new RegExp(`^/api/remote-desktop(?:/sessions)?$`),
  new RegExp(`^/api/remote-desktop/sessions/${SAFE_ID}$`),
  new RegExp(`^/api/agents/${SAFE_ID}/install$`),
  new RegExp(`^/api/conversations/${SAFE_ID}$`),
  new RegExp(`^/api/tasks/${SAFE_ID}$`),
  new RegExp(`^/api/tasks/${SAFE_ID}/events$`),
  new RegExp(`^/api/reports/assessment/${SAFE_ID}$`),
  new RegExp(`^/api/reports/${SAFE_ID}$`),
  /^\/api\/local-ai(?:\/(?:runs|environment))?$/,
  /^\/api\/local-ai\/runs\/[0-9a-f]{32}$/,
  /^\/api\/intelligence\/(?:profiles|models|records|feedback)$/,
  new RegExp(`^/api/intelligence/records/operation/${SAFE_ID}$`),
  new RegExp(`^/api/intelligence/records/${SAFE_ID}$`),
  new RegExp('^/api/agent/runs$'),
  new RegExp(`^/api/agent/runs/${SAFE_ID}$`),
  new RegExp(`^/api/agent/runs/${SAFE_ID}/stream$`)
];

const POST_ROUTES = [
  /^\/api\/(?:engagements|sessions|conversations|palette|settings|secrets|execute|assist|memory|plan|feedback)$/,
  /^\/api\/artifacts\/analyze$/,
  /^\/api\/arbitration\/feedback$/,
  /^\/api\/providers\/(?:check|refresh|enable|select|gemini|warmup|consensus)$/,
  /^\/api\/(?:mobile\/apk|desktop\/deb|workspace\/turn|tools\/host\/rescan|control\/stop-all|setup\/complete|refresh|dependencies\/(?:plan|execute))$/,
  /^\/api\/ollama\/(?:install(?:\/cancel)?|server\/(?:start|stop)|models\/(?:pull|activate|cancel|remove))$/,
  /^\/api\/models\/gguf\/(?:activate|import)$/,
  /^\/api\/llamafile\/(?:install(?:\/cancel)?|import|server\/(?:start|stop)|models\/(?:activate|remove))$/,
  /^\/api\/agents\/upstream\/refresh$/,
  new RegExp(`^/api/engagements/${SAFE_ID}/close$`),
  new RegExp(`^/api/operations/${SAFE_ID}/(?:approve|cancel|complete-task)$`),
  new RegExp(`^/api/sessions/${SAFE_ID}/(?:input|kill|resize)$`),
  /^\/api\/remote-desktop\/(?:probe|sessions)$/,
  new RegExp(`^/api/remote-desktop/sessions/${SAFE_ID}/(?:approve|ticket|reconnect|disconnect|close|activity)$`),
  new RegExp(`^/api/conversations/${SAFE_ID}/(?:rename|archive|delete)$`),
  new RegExp(`^/api/conversations/${SAFE_ID}/messages/${SAFE_ID}/edit$`),
  new RegExp(`^/api/tasks/${SAFE_ID}/(?:restart|resume|delete|pause)$`),
  new RegExp(`^/api/reports/${SAFE_ID}/(?:delete|rename|edit)$`),
  new RegExp(`^/api/plans/${SAFE_ID}/reject$`),
  /^\/api\/local-ai\/(?:runs|explain|cancel|session-mode|pull|load|unload|benchmark|benchmark\/cancel|approve|enable)$/,
  /^\/api\/intelligence\/(?:verify|feedback)$/,
  new RegExp('^/api/agent/runs$'),
  new RegExp(`^/api/agent/runs/${SAFE_ID}/(?:approve|stop)$`)
];

function decodeFully(rawPath, maxPasses = 3) {
  let current = String(rawPath || '');
  for (let i = 0; i < maxPasses; i++) {
    let next;
    try {
      next = decodeURIComponent(current);
    } catch (_) {
      return null;
    }
    if (next === current) return current;
    current = next;
  }
  return current.includes('%') ? null : current;
}

function parseRelativeRoute(route) {
  if (typeof route !== 'string' || route.length === 0 || route.length > MAX_ROUTE_LENGTH) return null;
  if (!route.startsWith('/api/') || /[\\\u0000-\u001f\u007f]/.test(route) || route.includes('#')) return null;
  let parsed;
  try {
    parsed = new URL(route, 'http://vortex.invalid');
  } catch (_) {
    return null;
  }
  if (parsed.origin !== 'http://vortex.invalid') return null;
  const pathname = decodeFully(parsed.pathname);
  if (pathname === null) return null;
  if (pathname.includes('..') || /[\u0000-\u001f\u007f\\]/.test(pathname)) return null;
  return { pathname, search: parsed.search };
}

function isAllowedApiRequest(route, method = 'GET') {
  const parsed = parseRelativeRoute(route);
  const normalizedMethod = typeof method === 'string' ? method.toUpperCase() : '';
  if (!parsed || !['GET', 'POST'].includes(normalizedMethod)) return false;
  const routes = normalizedMethod === 'GET' ? GET_ROUTES : POST_ROUTES;
  return routes.some(pattern => pattern.test(parsed.pathname));
}

// WebSocket upgrades live on the same host and port as the HTTP sidecar. Treat
// ws/wss as the same authority as http/https so origin checks and the
// renderer's capability injection apply to the real desktop stream too.
function sidecarOrigin(rawUrl) {
  const parsed = new URL(rawUrl);
  const family = parsed.protocol === 'ws:' || parsed.protocol === 'http:' ? 'http:'
    : parsed.protocol === 'wss:' || parsed.protocol === 'https:' ? 'https:' : parsed.protocol;
  return `${family}//${parsed.host}`;
}

function sameSidecarUrl(rawUrl, sidecarUrl) {
  try {
    return sidecarOrigin(rawUrl) === sidecarOrigin(sidecarUrl);
  } catch (_) {
    return false;
  }
}

function isSidecarDownloadUrl(rawUrl, sidecarUrl) {
  if (!sameSidecarUrl(rawUrl, sidecarUrl)) return false;
  try {
    const pathname = decodeFully(new URL(rawUrl).pathname);
    if (pathname === null || pathname.includes('..') || /[\u0000-\u001f\u007f\\]/.test(pathname)) return false;
    return /^\/api\/(?:mobile\/apk\/download|desktop\/deb\/download)$/.test(pathname) ||
      new RegExp(`^/api/reports/${SAFE_ID}/download$`).test(pathname) ||
      new RegExp(`^/api/reports/assessment/${SAFE_ID}$`).test(pathname) ||
      new RegExp(`^/api/conversations/${SAFE_ID}/export$`).test(pathname) ||
      pathname === '/api/reports/system';
  } catch (_) {
    return false;
  }
}

function isDirectRendererRequest(rawUrl, sidecarUrl, method = 'GET') {
  if (!sameSidecarUrl(rawUrl, sidecarUrl) || String(method).toUpperCase() !== 'GET') return false;
  try {
    const pathname = decodeFully(new URL(rawUrl).pathname);
    if (pathname === null || pathname.includes('..') || /[\u0000-\u001f\u007f\\]/.test(pathname)) return false;
    return pathname === '/' || pathname === '/index.html' || pathname.startsWith('/assets/') ||
      pathname === '/api/aiops/stream' ||
      new RegExp(`^/api/operations/${SAFE_ID}/stream$`).test(pathname) ||
      new RegExp(`^/api/sessions/${SAFE_ID}/stream$`).test(pathname) ||
      new RegExp(`^/api/remote-desktop/sessions/${SAFE_ID}/stream$`).test(pathname) ||
      new RegExp(`^/api/agent/runs/${SAFE_ID}/stream$`).test(pathname) ||
      isSidecarDownloadUrl(rawUrl, sidecarUrl);
  } catch (_) {
    return false;
  }
}

function isAllowedRendererRequest(rawUrl, sidecarUrl) {
  if (typeof rawUrl !== 'string' || rawUrl.length === 0) return false;
  if (rawUrl.startsWith('data:image/')) return true;
  try {
    if (rawUrl.startsWith('blob:')) return rawUrl.startsWith(`blob:${sidecarOrigin(sidecarUrl)}/`);
  } catch (_) {
    return false;
  }
  return sameSidecarUrl(rawUrl, sidecarUrl);
}

function isExternalWebUrl(rawUrl) {
  try {
    const parsed = new URL(rawUrl);
    return parsed.protocol === 'https:' && !parsed.username && !parsed.password;
  } catch (_) {
    return false;
  }
}

function parseBootInfo(line) {
  if (typeof line !== 'string' || line.length > 4096) return null;
  try {
    const value = JSON.parse(line);
    if (value?.backend !== 'online' || !Number.isInteger(value.port) || value.port < 1 || value.port > 65535) return null;
    if (value.host !== '127.0.0.1' && value.host !== 'localhost') return null;
    return Object.freeze({ host: value.host, port: value.port, version: String(value.version || '') });
  } catch (_) {
    return null;
  }
}

function loopbackJson(url, method, body, options = {}) {
  const maxRequestBytes = Number.isInteger(options.maxRequestBytes) && options.maxRequestBytes > 0
    ? options.maxRequestBytes
    : MAX_IPC_BODY_BYTES;
  const maxResponseBytes = Number.isInteger(options.maxResponseBytes) && options.maxResponseBytes > 0
    ? options.maxResponseBytes
    : MAX_IPC_RESPONSE_BYTES;
  const rawTimeout = Number(options.timeoutMs);
  const timeoutMs = Number.isFinite(rawTimeout) && rawTimeout >= 50
    ? Math.min(rawTimeout, 60 * 60 * 1000)
    : SIDECAR_REQUEST_TIMEOUT_MS;
  return new Promise((resolve, reject) => {
    let parsed;
    try {
      parsed = new URL(url);
    } catch (_) {
      reject(new Error('Invalid sidecar URL'));
      return;
    }
    if (
      parsed.protocol !== 'http:' ||
      !['127.0.0.1', 'localhost', '[::1]'].includes(parsed.hostname) ||
      parsed.username ||
      parsed.password
    ) {
      reject(new Error('Sidecar request must target a loopback http address'));
      return;
    }
    let data;
    if (body !== undefined) {
      let encoded;
      try {
        encoded = JSON.stringify(body);
      } catch (_) {
        reject(new Error('IPC request body could not be serialized'));
        return;
      }
      if (typeof encoded !== 'string' || Buffer.byteLength(encoded, 'utf8') > maxRequestBytes) {
        reject(new Error('IPC request body exceeds the safety limit'));
        return;
      }
      data = Buffer.from(encoded, 'utf8');
    }
    let settled = false;
    let request;
    const timer = setTimeout(() => fail(new Error('Sidecar request timed out')), timeoutMs);
    function fail(error) {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (request) request.destroy();
      reject(error);
    }
    function succeed(value) {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve(value);
    }
    const headers = {
      'Content-Type': 'application/json',
      ...(options.headers || {}),
      ...(data ? { 'Content-Length': data.length } : {})
    };
    request = http.request(parsed, { method, headers }, response => {
      const chunks = [];
      let totalBytes = 0;
      response.on('data', chunk => {
        totalBytes += chunk.length;
        if (totalBytes > maxResponseBytes) {
          fail(new Error('Sidecar response exceeds the safety limit'));
          return;
        }
        chunks.push(chunk);
      });
      response.on('error', fail);
      response.on('end', () => {
        if (settled) return;
        try {
          succeed({ status: response.statusCode || 0, payload: JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}') });
        } catch (error) {
          fail(error);
        }
      });
    });
    request.setTimeout(timeoutMs, () => fail(new Error('Sidecar request timed out')));
    request.on('error', fail);
    request.end(data);
  });
}

module.exports = Object.freeze({
  MAX_ROUTE_LENGTH,
  MAX_IPC_BODY_BYTES,
  MAX_IPC_RESPONSE_BYTES,
  SIDECAR_REQUEST_TIMEOUT_MS,
  isAllowedApiRequest,
  isAllowedRendererRequest,
  isDirectRendererRequest,
  isExternalWebUrl,
  isSidecarDownloadUrl,
  loopbackJson,
  parseBootInfo,
  parseRelativeRoute,
  sameSidecarUrl,
  sidecarOrigin
});
