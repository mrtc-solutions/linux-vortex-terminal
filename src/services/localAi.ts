/* Local orchestrator client. React only ever talks to the Python sidecar;
   Ollama itself is never contacted from here. */
import { apiGet, apiPost, JsonRecord } from './vortexApi';

export type AiMode = 'auto' | 'fast' | 'specialist' | 'council';
export const AI_MODES: { id: AiMode; label: string; help: string }[] = [
  { id: 'auto', label: 'Auto', help: 'Lowest-cost adequate mode, with the reason shown.' },
  { id: 'fast', label: 'Fast', help: 'One model, one answer. No second opinion.' },
  { id: 'specialist', label: 'Specialist', help: 'A validated specialist reviews an evidence packet. Never substituted.' },
  { id: 'council', label: 'Council', help: 'Two models review the same evidence in turn. Slowest.' },
];

export const getLocalAi = (conversationId?: string) =>
  apiGet<{ local_ai?: JsonRecord }>(`/api/local-ai${conversationId ? `?conversation_id=${encodeURIComponent(conversationId)}` : ''}`);
export const getLocalAiRun = (id: string) => apiGet<{ run?: JsonRecord }>(`/api/local-ai/runs/${encodeURIComponent(id)}`);
/** Loading a model on a slow CPU can take minutes. */
export const localAiAction = <T = JsonRecord>(action: string, body: JsonRecord = {}) =>
  apiPost<T>(`/api/local-ai/${action}`, body, action === 'load' ? 900000 : 60000);

/** ``@council question`` overrides the mode for one task. */
export function splitModePrefix(text: string): { mode?: AiMode; request: string } {
  const match = /^@(auto|fast|specialist|council)\s+([\s\S]+)$/i.exec(text.trim());
  return match ? { mode: match[1].toLowerCase() as AiMode, request: match[2] } : { request: text };
}

export function newRunId(): string {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) => byte.toString(16).padStart(2, '0')).join('');
}

/** One line that names the mode, the models, and every substitution. */
export function orchestrationNote(value: unknown): string {
  const info = (value && typeof value === 'object' ? value : {}) as JsonRecord;
  if (!info.run_id || !info.mode) return '';
  const models = Array.isArray(info.models) ? (info.models as JsonRecord[]).map((item) => `${String(item.role)}: ${String(item.model)}`) : [];
  const swaps = Array.isArray(info.fallbacks) ? (info.fallbacks as JsonRecord[]).map((item) => `FALLBACK ${String(item.from)} → ${String(item.to)} (${String(item.reason)})`) : [];
  const notes = Array.isArray(info.notes) ? info.notes.map(String) : [];
  return [`${String(info.mode).toUpperCase()} · ${models.join(', ') || 'no model answered'}`, String(info.reason || ''), ...swaps, ...notes]
    .filter(Boolean).join('\n');
}
