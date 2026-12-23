/* Vortex Terminal sidecar API client — the ONLY bridge between the React shell and reality.
   Every function below calls the loopback Python sidecar (127.0.0.1:8765);
   nothing here fabricates data. All failures surface honestly to the caller.
   Transports: Electron IPC (window.vortexApi) when hosted in the desktop app,
   else direct fetch — with a one-shot #vortex-token=PASTE cookie bootstrap
   for token-protected sidecars. Streams and downloads ride the same session. */

export interface ApiErrorShape {
  status: number;
  code: string;
  message: string;
}

import { isWeb } from './runtimeState';

export class ApiError extends Error {
  status: number;
  code: string;
  constructor(shape: ApiErrorShape) {
    super(shape.message);
    this.name = 'ApiError';
    this.status = shape.status;
    this.code = shape.code;
  }
}

async function parseJson(response: Response): Promise<Record<string, unknown>> {
  const text = await response.text();
  if (!text) return {};
  try {
    const value: unknown = JSON.parse(text);
    return (value && typeof value === 'object' ? value : {}) as Record<string, unknown>;
  } catch {
    return { _raw: text };
  }
}

function toError(status: number, payload: Record<string, unknown>, fallback: string): ApiError {
  const err = (payload.error && typeof payload.error === 'object'
    ? payload.error as Record<string, unknown> : {}) as Record<string, unknown>;
  return new ApiError({
    status,
    code: String(err.code || (status === 0 ? 'network' : `http_${status}`)),
    message: String(err.message || fallback),
  });
}

/* ---------------- Auth transports: Electron IPC or browser session ---------------- */

interface ElectronBridge {
  localFilePath?: (file: File) => string;
  request: (route: string, options?: { method?: string; body?: unknown }) => Promise<unknown>;
}

function electronBridge(): ElectronBridge | null {
  try {
    const candidate = (window as unknown as { vortexApi?: { request?: unknown } }).vortexApi;
    if (candidate && typeof candidate.request === 'function') return candidate as ElectronBridge;
  } catch {
    /* no Electron bridge in this context */
  }
  return null;
}

function withTimeout<T>(promise: Promise<T>, timeoutMs: number, what: string): Promise<T> {
  void promise.catch(() => {});
  let timer = 0;
  const timeout = new Promise<never>((_, reject) => {
    timer = window.setTimeout(() => reject(new ApiError({
      status: 0,
      code: 'timeout',
      message: `${what} timed out after ${Math.round(timeoutMs / 1000)}s. The sidecar may be busy — retry the action.`,
    })), timeoutMs);
  });
  return Promise.race([promise, timeout]).finally(() => window.clearTimeout(timer)) as Promise<T>;
}

// Token-protected sidecars (remote or `--token`) mint a cookie session from a
// capability the operator appends once as a URL fragment: #vortex-token=PASTE.
// The fragment is consumed and stripped before any API call runs.
let browserCapability = '';
let capabilityConsumed = false;
let sessionPromise: Promise<void> | null = null;

function consumeCapabilityFragment(): string {
  if (capabilityConsumed) return browserCapability;
  capabilityConsumed = true;
  try {
    const match = (window.location.hash || '').match(/vortex-token=([^&]+)/);
    if (match?.[1]) {
      browserCapability = decodeURIComponent(match[1]).slice(0, 256);
      window.history.replaceState(null, '', window.location.pathname + window.location.search);
    }
  } catch {
    /* location unavailable (non-browser context) */
  }
  return browserCapability;
}

async function ensureBrowserSession(): Promise<void> {
  if (electronBridge()) return;
  // Concurrent mount requests must await the same cookie exchange.
  if (sessionPromise) return sessionPromise;
  if (!consumeCapabilityFragment()) return;
  if (!sessionPromise) {
    const token = browserCapability;
    browserCapability = '';
    sessionPromise = (async () => {
      const response = await fetch('/api/auth/session', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Vortex-Token': token },
        body: '{}',
      });
      if (!response.ok) {
        sessionPromise = null;
        throw new ApiError({
          status: response.status,
          code: 'unauthorized',
          message: 'The sidecar capability was rejected. Check the token printed at sidecar startup and retry with #vortex-token=PASTE.',
        });
      }
    })();
  }
  return sessionPromise;
}

function unauthorizedError(path: string): ApiError {
  return new ApiError({
    status: 401,
    code: 'unauthorized',
    message: `Sidecar rejected ${path} (401): it requires the capability token printed at startup. Reload with #vortex-token=PASTE, then retry.`,
  });
}

export async function apiGet<T = Record<string, unknown>>(path: string, timeoutMs = 15000): Promise<T> {
  const bridge = electronBridge();
  if (bridge) {
    try {
      const payload = await withTimeout(
        Promise.resolve(bridge.request(path, { method: 'GET' })), timeoutMs, `GET ${path}`,
      );
      return payload as T;
    } catch (err) {
      if (err instanceof ApiError) throw err;
      throw new ApiError({ status: 0, code: 'sidecar', message: err instanceof Error ? err.message : String(err) });
    }
  }
  await ensureBrowserSession();
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(path, { method: 'GET', signal: controller.signal });
    const payload = await parseJson(response);
    if (response.status === 401) throw unauthorizedError(`GET ${path}`);
    if (!response.ok) throw toError(response.status, payload, `GET ${path} failed (${response.status})`);
    return payload as T;
  } catch (err) {
    if (err instanceof ApiError) throw err;
    if (err instanceof DOMException && err.name === 'AbortError') {
      throw new ApiError({ status: 0, code: 'timeout', message: `Sidecar did not answer GET ${path} within ${Math.round(timeoutMs / 1000)}s. It may be busy (model loading, scan running) — retry the action.` });
    }
    throw new ApiError({ status: 0, code: 'network', message: `Sidecar unreachable at ${path}. Is Vortex Terminal running?` });
  } finally {
    window.clearTimeout(timer);
  }
}

export async function apiPost<T = Record<string, unknown>>(
  path: string, body: Record<string, unknown> = {}, timeoutMs = 60000,
): Promise<T> {
  const bridge = electronBridge();
  if (bridge) {
    try {
      const payload = await withTimeout(
        Promise.resolve(bridge.request(path, { method: 'POST', body })), timeoutMs, `POST ${path}`,
      );
      return payload as T;
    } catch (err) {
      if (err instanceof ApiError) throw err;
      throw new ApiError({ status: 0, code: 'sidecar', message: err instanceof Error ? err.message : String(err) });
    }
  }
  await ensureBrowserSession();
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal: controller.signal,
    });
    const payload = await parseJson(response);
    if (response.status === 401) throw unauthorizedError(`POST ${path}`);
    if (!response.ok) throw toError(response.status, payload, `POST ${path} failed (${response.status})`);
    return payload as T;
  } catch (err) {
    if (err instanceof ApiError) throw err;
    if (err instanceof DOMException && err.name === 'AbortError') {
      throw new ApiError({ status: 0, code: 'timeout', message: `Sidecar did not answer POST ${path} within ${Math.round(timeoutMs / 1000)}s. It may be busy (model loading, scan running) — retry the action.` });
    }
    throw new ApiError({ status: 0, code: 'network', message: `Sidecar unreachable at ${path}. Is Vortex Terminal running?` });
  } finally {
    window.clearTimeout(timer);
  }
}

export async function apiDownload(path: string, filename: string): Promise<void> {
  await ensureBrowserSession();
  const response = await fetch(path, { method: 'GET' });
  if (response.status === 401) throw unauthorizedError(`download ${path}`);
  if (!response.ok) throw new ApiError({ status: response.status, code: `http_${response.status}`, message: `Download failed (${response.status})` });
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 4000);
}

/* ---------------- Server-sent events with poll fallback ---------------- */

export interface StreamHandle {
  close: () => void;
}

export function openEventStream(
  path: string,
  onEvent: (data: Record<string, unknown>) => void,
  onError?: (err: Error) => void,
): StreamHandle {
  let closed = false;
  let source: EventSource | null = null;
  try {
    source = new EventSource(path);
  } catch (err) {
    onError?.(err instanceof Error ? err : new Error(String(err)));
    return { close: () => { closed = true; } };
  }
  source.onmessage = (event: MessageEvent) => {
    if (closed) return;
    try {
      onEvent(JSON.parse(String(event.data)) as Record<string, unknown>);
    } catch {
      onEvent({ _raw: String(event.data) });
    }
  };
  source.onerror = () => {
    if (closed) return;
    onError?.(new Error('Event stream interrupted'));
  };
  return {
    close: () => {
      closed = true;
      try { source?.close(); } catch { /* already closed */ }
    },
  };
}

/* ---------------- Shared payload shapes (loose by design) ---------------- */

export type JsonRecord = Record<string, unknown>;
export type TurnResult = JsonRecord;
export type PlanDocument = JsonRecord;
export type OperationDocument = JsonRecord;
export type TaskDocument = JsonRecord;
export type ConversationDocument = JsonRecord;
export type ArtifactDocument = JsonRecord;
export type FindingDocument = JsonRecord;
export type ToolDocument = JsonRecord;
export type EngagementDocument = JsonRecord;
export type ReportDocument = JsonRecord;

/* ---------------- Health / capabilities / settings ---------------- */

export const getHealth = () => apiGet<JsonRecord>('/api/health');
export const getSystemHealth = () => apiGet<JsonRecord>('/api/system/health');
export const getCapabilities = () => apiGet<JsonRecord>('/api/capabilities');
export const getSettings = () => apiGet<JsonRecord>('/api/settings');
export const saveSettings = (settings: JsonRecord) => apiPost<JsonRecord>('/api/settings', settings);
export const getSetup = () => apiGet<JsonRecord>('/api/setup');
export const completeSetup = () => apiPost<JsonRecord>('/api/setup/complete');
export const verifyAudit = () => apiGet<JsonRecord>('/api/audit/verify');
export const refreshAll = () => apiPost<JsonRecord>('/api/refresh', {}, 90000);
export const stopAll = () => apiPost<JsonRecord>('/api/control/stop-all');

/* ---------------- Orchestration: turn / plan / palette / operations ---------------- */

export interface TurnOptions {
  cwd?: string;
  engagement_id?: string;
  conversation_id?: string;
  confirm?: boolean;
  approval_token?: string;
  offline?: boolean;
  /* Local orchestrator: mode for this task, and a run id chosen here so the
     timeline can be followed while the turn is still waiting. */
  ai_mode?: string;
  ai_run_id?: string;
  /* WEB_CLOUD runtime only: the stateless Vercel backend receives a bounded
     recent-history window and optional browser-held historical candidates
     for server-side arbitration. Ignored by the local sidecar. */
  history?: { role: string; content: string }[];
  historical_candidates?: JsonRecord[];
}

export const runTurn = (request: string, options: TurnOptions = {}, timeoutMs = 120000) =>
  apiPost<TurnResult>('/api/workspace/turn', { request, ...options }, timeoutMs);

/* ---------------- AI providers (multi-provider layer) ---------------- */

export const getProviders = (fresh = false) =>
  apiGet<{ providers?: JsonRecord } & JsonRecord>(`/api/providers${fresh ? '?fresh=1' : ''}`);
export const getProviderDiagnostics = () =>
  apiGet<{ diagnostics?: JsonRecord } & JsonRecord>('/api/providers/diagnostics');
export const checkProvider = (providerId: string) =>
  apiPost<{ health?: JsonRecord } & JsonRecord>('/api/providers/check', { provider_id: providerId }, 60000);
export const refreshProviders = (providerId?: string) =>
  apiPost<{ refresh?: JsonRecord } & JsonRecord>('/api/providers/refresh', providerId ? { provider_id: providerId } : {}, 120000);
export const setProviderEnabled = (providerId: string, enabled: boolean, allowInFreeMode?: boolean) =>
  apiPost<JsonRecord>('/api/providers/enable', {
    provider_id: providerId, enabled,
    ...(allowInFreeMode === undefined ? {} : { allow_in_free_mode: allowInFreeMode }),
  });
export const selectProviderModel = (providerId: string, model?: string) =>
  apiPost<JsonRecord>('/api/providers/select', { provider_id: providerId, model: model || '' });
export const configureGemini = (entry: string, model?: string, keySlot?: string) =>
  apiPost<JsonRecord>('/api/providers/gemini', { entry, ...(model ? { model } : {}), ...(keySlot ? { key_slot: keySlot } : {}) });
export const warmupLocalModel = () =>
  apiPost<{ warmup?: JsonRecord } & JsonRecord>('/api/providers/warmup', {}, 180000);

export const buildPlan = (request: string, options: TurnOptions = {}) =>
  apiPost<{ plan?: PlanDocument } & JsonRecord>('/api/plan', { request, ...options });

export const runPalette = (request: string) =>
  apiPost<JsonRecord>('/api/palette', { request });

export const requestAssist = (fnName: string, request: string) =>
  apiPost<JsonRecord>('/api/assist', { function: fnName, request });

export const getOperation = (id: string) =>
  apiGet<{ operation?: OperationDocument } & JsonRecord>(`/api/operations/${encodeURIComponent(id)}`);

export const cancelOperation = (id: string) =>
  apiPost<JsonRecord>(`/api/operations/${encodeURIComponent(id)}/cancel`);

export const rejectPlan = (id: string) =>
  apiPost<JsonRecord>(`/api/plans/${encodeURIComponent(id)}/reject`);

export const streamOperation = (
  id: string, onEvent: (data: JsonRecord) => void, onError?: (err: Error) => void,
): StreamHandle => openEventStream(`/api/operations/${encodeURIComponent(id)}/stream`, onEvent, onError);

/* ---------------- Tasks ---------------- */

export const listTasks = () => apiGet<{ tasks?: TaskDocument[] } & JsonRecord>('/api/tasks');
export const getTask = (id: string) =>
  apiGet<{ task?: TaskDocument } & JsonRecord>(`/api/tasks/${encodeURIComponent(id)}`);
export const getTaskEvents = (id: string) =>
  apiGet<JsonRecord>(`/api/tasks/${encodeURIComponent(id)}/events`);
export const pauseTask = (id: string) => apiPost<JsonRecord>(`/api/tasks/${encodeURIComponent(id)}/pause`);
export const resumeTask = (id: string) => apiPost<JsonRecord>(`/api/tasks/${encodeURIComponent(id)}/resume`, {}, 120000);
export const restartTask = (id: string) => apiPost<JsonRecord>(`/api/tasks/${encodeURIComponent(id)}/restart`, {}, 120000);
export const deleteTask = (id: string) => apiPost<JsonRecord>(`/api/tasks/${encodeURIComponent(id)}/delete`);

/* ---------------- Conversations / memory / learning ----------------
   In the WEB_CLOUD runtime (Vercel) the backend is stateless by design:
   conversation history lives in THIS browser only (per-user isolation —
   no server-side transcript store exists to leak across visitors). The
   same UI calls transparently hit the browser-local store instead. */

function webConversationSummary(conversation: JsonRecord): JsonRecord {
  const { messages: _messages, ...summary } = conversation as JsonRecord & { messages?: unknown };
  return summary;
}

export const listConversations = async (query = ''): Promise<JsonRecord> => {
  if (isWeb()) {
    const { listWebConversations } = await import('./webConversations');
    return { conversations: listWebConversations(query).map(webConversationSummary), storage: 'browser-local' };
  }
  return apiGet<JsonRecord>(query ? `/api/conversations?q=${encodeURIComponent(query)}` : '/api/conversations');
};
export const getConversation = async (id: string): Promise<JsonRecord> => {
  if (isWeb()) {
    const { getWebConversation } = await import('./webConversations');
    const conversation = getWebConversation(id);
    if (!conversation) throw new ApiError({ status: 404, code: 'not_found', message: 'Conversation not found in this browser.' });
    return { conversation: webConversationSummary(conversation), messages: conversation.messages };
  }
  return apiGet<JsonRecord>(`/api/conversations/${encodeURIComponent(id)}`);
};
export const createConversation = async (title: string): Promise<JsonRecord> => {
  if (isWeb()) {
    const { createWebConversation } = await import('./webConversations');
    return { conversation: webConversationSummary(createWebConversation(title)) };
  }
  return apiPost<JsonRecord>('/api/conversations', { title });
};
export const renameConversation = async (id: string, title: string): Promise<JsonRecord> => {
  if (isWeb()) {
    const { renameWebConversation } = await import('./webConversations');
    const conversation = renameWebConversation(id, title);
    if (!conversation) throw new ApiError({ status: 404, code: 'not_found', message: 'Conversation not found in this browser.' });
    return { conversation: webConversationSummary(conversation) };
  }
  return apiPost<JsonRecord>(`/api/conversations/${encodeURIComponent(id)}/rename`, { title });
};
export const archiveConversation = async (id: string): Promise<JsonRecord> => {
  if (isWeb()) {
    const { archiveWebConversation } = await import('./webConversations');
    const conversation = archiveWebConversation(id);
    return { conversation: conversation ? webConversationSummary(conversation) : null };
  }
  return apiPost<JsonRecord>(`/api/conversations/${encodeURIComponent(id)}/archive`);
};
export const deleteConversation = async (id: string): Promise<JsonRecord> => {
  if (isWeb()) {
    const { deleteWebConversation } = await import('./webConversations');
    deleteWebConversation(id);
    return { deleted: true };
  }
  return apiPost<JsonRecord>(`/api/conversations/${encodeURIComponent(id)}/delete`);
};
export const exportConversation = async (id: string): Promise<void> => {
  if (isWeb()) {
    const { getWebConversation } = await import('./webConversations');
    const conversation = getWebConversation(id);
    if (!conversation) throw new ApiError({ status: 404, code: 'not_found', message: 'Conversation not found in this browser.' });
    const blob = new Blob([JSON.stringify(conversation, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `conversation-${id.slice(0, 8)}.json`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 4000);
    return;
  }
  return apiDownload(`/api/conversations/${encodeURIComponent(id)}/export`, `conversation-${id.slice(0, 8)}.json`);
};
export const editMessage = async (conversationId: string, messageId: string, content: string): Promise<JsonRecord> => {
  if (isWeb()) {
    const { editWebMessage } = await import('./webConversations');
    const message = editWebMessage(conversationId, messageId, content);
    if (!message) throw new ApiError({ status: 404, code: 'not_found', message: 'Message not found in this browser.' });
    return { message };
  }
  return apiPost<JsonRecord>(
    `/api/conversations/${encodeURIComponent(conversationId)}/messages/${encodeURIComponent(messageId)}/edit`,
    { content },
  );
};

export const listMemories = () => apiGet<JsonRecord>('/api/memory');
export const saveMemory = (title: string, body: string, kind = 'knowledge') =>
  apiPost<JsonRecord>('/api/memory', { title, body, kind });
export const listLearning = () => apiGet<JsonRecord>('/api/learning');

/* ---------------- Engagements (scope gate) ---------------- */

export interface EngagementDraft {
  name: string;
  authorization?: string;
  targets?: string[];
  classes?: string[];
  excluded_targets?: string[];
  owner?: string;
  environment?: string;
}

export const listEngagements = () => apiGet<JsonRecord>('/api/engagements');
export const createEngagement = (draft: EngagementDraft) =>
  apiPost<JsonRecord>('/api/engagements', { ...(draft as unknown as JsonRecord) });
export const closeEngagement = (id: string) =>
  apiPost<JsonRecord>(`/api/engagements/${encodeURIComponent(id)}/close`);

/* ---------------- Tools / host ---------------- */

export const listTools = () => apiGet<JsonRecord>('/api/tools');
export const listHostTools = () => apiGet<JsonRecord>('/api/tools/host');
export const rescanHostTools = () => apiPost<JsonRecord>('/api/tools/host/rescan', {}, 90000);
export const getDoctor = () => apiGet<JsonRecord>('/api/doctor');
export const getDashboard = () => apiGet<JsonRecord>('/api/dashboard');

/* ---------------- Local AI: llamafile / GGUF / Ollama ---------------- */

export const getModels = () => apiGet<JsonRecord>('/api/models');
export const getOllama = () => apiGet<JsonRecord>('/api/ollama');
export const getGguf = () => apiGet<JsonRecord>('/api/models/gguf');
export const getLlamafile = () => apiGet<JsonRecord>('/api/llamafile');
export const installLlamafile = (confirm = false) =>
  apiPost<JsonRecord>('/api/llamafile/install', { confirm });
export const cancelLlamafileInstall = () =>
  apiPost<JsonRecord>('/api/llamafile/install/cancel');
export const importLlamafileModel = (path: string) =>
  apiPost<JsonRecord>('/api/llamafile/import', { path });
export const startLlamafileServer = (model?: string) =>
  apiPost<JsonRecord>('/api/llamafile/server/start', model ? { model } : {}, 90000);
export const stopLlamafileServer = () => apiPost<JsonRecord>('/api/llamafile/server/stop');
export const activateLlamafileModel = (model: string) =>
  apiPost<JsonRecord>('/api/llamafile/models/activate', { model });
export const removeLlamafileModel = (model: string) =>
  apiPost<JsonRecord>('/api/llamafile/models/remove', { model });

export const activateGguf = (file: string, role: string) =>
  apiPost<JsonRecord>('/api/models/gguf/activate', { file, role });
export const localFilePath = (file: File): string => electronBridge()?.localFilePath?.(file) || '';
export const installOllama = () => apiPost<JsonRecord>('/api/ollama/install', { confirm: true }, 120000);
export const cancelOllamaInstall = () => apiPost<JsonRecord>('/api/ollama/install/cancel');
export const cancelOllamaPull = (name: string) => apiPost<JsonRecord>('/api/ollama/models/cancel', { name });
export const importGguf = (path: string) =>
  apiPost<JsonRecord>('/api/models/gguf/import', { paths: [path] });
export const pullOllamaModel = (model: string, role = 'none') =>
  apiPost<JsonRecord>('/api/ollama/models/pull', { name: model, role });
export const activateOllamaModel = (model: string, role: string) =>
  apiPost<JsonRecord>('/api/ollama/models/activate', { name: model, role });
export const removeOllamaModel = (model: string) =>
  apiPost<JsonRecord>('/api/ollama/models/remove', { name: model });
export const startOllamaServer = () => apiPost<JsonRecord>('/api/ollama/server/start');
export const stopOllamaServer = () => apiPost<JsonRecord>('/api/ollama/server/stop');

/* ---------------- Artifacts / findings / assets / reports / search ---------------- */

export const listArtifacts = () => apiGet<JsonRecord>('/api/artifacts');
export const listHistory = () => apiGet<JsonRecord>('/api/history');
export const listFindings = () => apiGet<JsonRecord>('/api/findings');
export const getAssetGraph = () => apiGet<JsonRecord>('/api/assets/graph');
export const listReports = () => apiGet<JsonRecord>('/api/reports');
export const downloadReport = (id: string, format = 'md') =>
  apiDownload(`/api/reports/${encodeURIComponent(id)}/download?format=${encodeURIComponent(format)}`, `report-${id.slice(0, 8)}.${format}`);
export const deleteReport = (id: string) =>
  apiPost<JsonRecord>(`/api/reports/${encodeURIComponent(id)}/delete`);
export const renameReport = (id: string, title: string) =>
  apiPost<JsonRecord>(`/api/reports/${encodeURIComponent(id)}/rename`, { title });
export const editReport = (id: string, payload: { title?: string; notes?: string }) =>
  apiPost<JsonRecord>(`/api/reports/${encodeURIComponent(id)}/edit`, payload);
export const searchAll = (query: string) =>
  apiGet<JsonRecord>(`/api/search?q=${encodeURIComponent(query)}`);
export const analyzeArtifact = (path: string, kind = 'auto') =>
  apiPost<JsonRecord>('/api/artifacts/analyze', { path, kind });

/* ---------------- License / installable packages ---------------- */

export const getLicense = () => apiGet<JsonRecord>('/api/license');
export const getApkStatus = () => apiGet<JsonRecord>('/api/mobile/apk');
export const syncApk = (sidecarUrl?: string) =>
  apiPost<JsonRecord>('/api/mobile/apk', sidecarUrl ? { sidecar_url: sidecarUrl } : {}, 300000);
export const downloadApk = () => apiDownload('/api/mobile/apk/download', 'vortex.apk');
export const getDebStatus = () => apiGet<JsonRecord>('/api/desktop/deb');
export const buildDeb = () => apiPost<JsonRecord>('/api/desktop/deb', {}, 300000);
export const downloadDeb = (filename: string) =>
  apiDownload('/api/desktop/deb/download', filename || 'vortex-terminal.deb');

/* ---------------- Authorized remote-desktop sessions (VNC) ---------------- */

export interface RemoteProbeRequest {
  engagement_id: string;
  host: string;
  protocol?: string;
  display?: number;
  port?: number;
  transport?: 'tls' | 'unencrypted';
  deep?: boolean;
  private_address_ack?: boolean;
}

export interface RemoteSessionRequest {
  engagement_id: string;
  host: string;
  protocol?: string;
  display?: number;
  port?: number;
  transport?: 'tls' | 'unencrypted';
  label?: string;
  client_library?: string;
}

export interface RemoteApprovalRequest {
  confirm: boolean;
  unencrypted_approved?: boolean;
  protected_path_ack?: boolean;
  private_address_ack?: boolean;
  watch?: boolean;
}

export const getRemoteDesktop = () => apiGet<JsonRecord>('/api/remote-desktop');
export const listRemoteSessions = () => apiGet<JsonRecord>('/api/remote-desktop/sessions');
export const getRemoteSession = (id: string) =>
  apiGet<JsonRecord>(`/api/remote-desktop/sessions/${encodeURIComponent(id)}`, 15000);
export const probeRemoteDesktop = (request: RemoteProbeRequest) =>
  apiPost<JsonRecord>('/api/remote-desktop/probe', { ...request }, 45000);
export const createRemoteSession = (request: RemoteSessionRequest) =>
  apiPost<JsonRecord>('/api/remote-desktop/sessions', { ...request }, 30000);
export const approveRemoteSession = (id: string, request: RemoteApprovalRequest) =>
  apiPost<JsonRecord>(`/api/remote-desktop/sessions/${encodeURIComponent(id)}/approve`, { ...request }, 30000);
export const requestRemoteTicket = (id: string) =>
  apiPost<JsonRecord>(`/api/remote-desktop/sessions/${encodeURIComponent(id)}/ticket`, {}, 15000);
export const reconnectRemoteSession = (id: string) =>
  apiPost<JsonRecord>(`/api/remote-desktop/sessions/${encodeURIComponent(id)}/reconnect`, {}, 30000);
export const disconnectRemoteSession = (id: string, reason = 'operator_disconnected') =>
  apiPost<JsonRecord>(`/api/remote-desktop/sessions/${encodeURIComponent(id)}/disconnect`, { reason }, 20000);
export const closeRemoteSession = (id: string, reason = 'operator_closed') =>
  apiPost<JsonRecord>(`/api/remote-desktop/sessions/${encodeURIComponent(id)}/close`, { reason }, 20000);
export const noteRemoteActivity = (id: string, kind: 'traffic' | 'input_begin' | 'input_end' | 'heartbeat') =>
  apiPost<JsonRecord>(`/api/remote-desktop/sessions/${encodeURIComponent(id)}/activity`, { kind }, 15000);

/* The stream path is always same-origin: the browser never contacts a target
   or gateway directly, and no port or VNC address appears in the URL. */
export const remoteDesktopStreamPath = (id: string) =>
  `/api/remote-desktop/sessions/${encodeURIComponent(id)}/stream`;

/* ---------------- Real PTY sessions ---------------- */

export const listSessions = () => apiGet<JsonRecord>('/api/sessions');
export const openSession = (shell?: string) =>
  apiPost<JsonRecord>('/api/sessions', shell ? { shell } : {});
export const sendSessionInput = (id: string, data: string) =>
  apiPost<JsonRecord>(`/api/sessions/${encodeURIComponent(id)}/input`, { data });
export const killSession = (id: string) =>
  apiPost<JsonRecord>(`/api/sessions/${encodeURIComponent(id)}/kill`);
export const resizeSession = (id: string, cols: number, rows: number) =>
  apiPost<JsonRecord>(`/api/sessions/${encodeURIComponent(id)}/resize`, { cols, rows });
export const streamSession = (
  id: string, onEvent: (data: JsonRecord) => void, onError?: (err: Error) => void,
): StreamHandle => openEventStream(`/api/sessions/${encodeURIComponent(id)}/stream`, onEvent, onError);
