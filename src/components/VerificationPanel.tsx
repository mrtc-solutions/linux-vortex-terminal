/* Expandable evidence-grounded verification inspector.
   Final answer remains the main focus; this panel exposes the real claim
   ledger, evidence trail, deterministic checks and human feedback.
   No green "verified" indicator is ever shown merely because models agree. */
import React, { useState } from 'react';
import { ChevronDown, ChevronRight, ShieldCheck, FileText, Scale, AlertTriangle, ThumbsUp, ThumbsDown } from 'lucide-react';
import { VerificationRecord, VerificationClaim, VerificationEvidenceItem } from '../types/terminal';
import { apiPost, JsonRecord } from '../services/vortexApi';
import { sound } from '../services/soundEffects';

interface Props {
  record: VerificationRecord;
}

const FEEDBACK_OPTIONS = [
  { id: 'correct_answer', label: 'Correct answer' },
  { id: 'incorrect_answer', label: 'Incorrect answer' },
  { id: 'missing_information', label: 'Missing information' },
  { id: 'misinterpreted_evidence', label: 'Misinterpreted evidence' },
  { id: 'poor_recommendation', label: 'Poor recommendation' },
  { id: 'incorrect_source_attribution', label: 'Incorrect source attribution' },
];

function statusTone(status: string): string {
  if (status === 'SUPPORTED' || status === 'AGREEMENT_SUPPORTED' || status === 'DISAGREEMENT_RESOLVED') {
    return 'text-sky-300 border-sky-700 bg-sky-950/40';
  }
  if (status === 'CONTRADICTED') return 'text-red-300 border-red-700 bg-red-950/40';
  if (status === 'PARTIALLY_SUPPORTED' || status === 'DISAGREEMENT_UNRESOLVED') {
    return 'text-amber-300 border-amber-700 bg-amber-950/40';
  }
  return 'text-stone-300 border-stone-700 bg-stone-900/50';
}

function evidenceItems(record: VerificationRecord): VerificationEvidenceItem[] {
  return Array.isArray(record.evidence?.items) ? record.evidence.items : [];
}

function claimsOf(record: VerificationRecord): VerificationClaim[] {
  return Array.isArray(record.claims) ? record.claims : [];
}

export function VerificationPanel({ record }: Props) {
  const [open, setOpen] = useState(false);
  const [tab, setTab] = useState<'claims' | 'evidence' | 'models' | 'checks' | 'disagreements'>('claims');
  const [expandedEvidence, setExpandedEvidence] = useState<string | null>(null);
  const [feedbackState, setFeedbackState] = useState<string>('');
  const [sending, setSending] = useState(false);

  const claims = claimsOf(record);
  const evidence = evidenceItems(record);
  const byId = new Map<string, VerificationEvidenceItem>(evidence.map((item) => [item.evidence_id, item]));
  const tri = record.triangulation;
  const checks = Array.isArray(record.deterministic_checks) ? record.deterministic_checks : [];
  const models = Array.isArray(record.models_consulted) ? record.models_consulted : [];
  const responded = models.filter((m) => m.state === 'responded').length;
  const outcome = tri?.outcome || 'INSUFFICIENT_EVIDENCE';
  const support = tri?.evidence_support || (record.synthesis?.evidence_support ?? 'Unable to determine');
  const statusLine = responded === 0
    ? `DETERMINISTIC EVIDENCE ANALYSIS ONLY (${models.length} model(s) responded)`
    : responded === 1
      ? 'SINGLE MODEL ANALYSIS — independent triangulation NOT performed'
      : outcome.replace(/_/g, ' ');

  const sendFeedback = async (category: string) => {
    setSending(true);
    setFeedbackState('');
    try {
      await apiPost<JsonRecord>('/api/intelligence/feedback', {
        record_id: record.record_id,
        category,
        claim_ids: claims.map((claim) => claim.claim_id).slice(0, 30),
        evidence_ids: evidence.map((item) => item.evidence_id).slice(0, 30),
      });
      setFeedbackState('Feedback recorded (not treated as verified ground truth).');
      sound.playKeypress();
    } catch (err) {
      setFeedbackState(err instanceof Error ? err.message : String(err));
    } finally {
      setSending(false);
    }
  };

  const renderClaim = (claim: VerificationClaim) => {
    const refs = [...new Set([...claim.supporting_evidence_ids, ...claim.contradicting_evidence_ids])];
    return (
      <div key={claim.claim_id} className="p-2 rounded bg-black/50 border border-[var(--theme-border)]/60 space-y-1">
        <div className="flex flex-wrap items-center gap-1.5 text-[10px]">
          <span className={`px-1.5 py-0.5 rounded border font-semibold ${statusTone(claim.verification_result)}`}>
            {claim.verification_result.replace(/_/g, ' ')}
          </span>
          <span className="text-[var(--theme-dim)]">{claim.category}</span>
          <span className="text-stone-500">· {claim.originating_model} · {claim.claim_id}</span>
        </div>
        <div className="text-[11px] text-stone-200 leading-relaxed select-text">{claim.statement}</div>
        {claim.remaining_uncertainty && (
          <div className="text-[10px] text-stone-400">{claim.remaining_uncertainty}</div>
        )}
        {claim.invalid_citation_ids && claim.invalid_citation_ids.length > 0 && (
          <div className="text-[10px] text-red-300">Rejected fabricated citation(s): {claim.invalid_citation_ids.join(', ')}</div>
        )}
        {refs.length > 0 && (
          <div className="flex flex-wrap gap-1 pt-0.5">
            {refs.map((id) => {
              const item = byId.get(id);
              return (
                <button
                  key={id}
                  onClick={(e) => {
                    e.stopPropagation();
                    setExpandedEvidence(expandedEvidence === id ? null : id);
                    setTab('evidence');
                  }}
                  className="text-[10px] px-1.5 py-0.5 rounded border border-[var(--theme-border)]/70 text-[var(--theme-primary)] hover:underline cursor-pointer"
                  title={item ? `${item.source_type} · ${item.source_reference}` : 'Evidence ID'}
                >
                  {claim.contradicting_evidence_ids.includes(id) ? '¬ ' : ''}{id}
                </button>
              );
            })}
          </div>
        )}
      </div>
    );
  };

  return (
    <div className="mt-1.5 rounded border border-[var(--theme-border)]/70 bg-[var(--theme-surface)]/80 text-[11px]">
      <button
        onClick={(e) => { e.stopPropagation(); setOpen(!open); sound.playKeypress(); }}
        className="w-full flex flex-wrap items-center justify-between gap-2 px-2.5 py-1.5 text-left cursor-pointer hover:bg-black/30"
      >
        <span className="flex items-center gap-1.5 font-semibold text-[var(--theme-primary)]">
          {open ? <ChevronDown className="w-3.5 h-3.5" /> : <ChevronRight className="w-3.5 h-3.5" />}
          <ShieldCheck className="w-3.5 h-3.5" />
          VERIFICATION TRAIL
        </span>
        <span className="flex flex-wrap items-center gap-1.5 text-[10px]">
          <span className={`px-1.5 py-0.5 rounded border ${statusTone(outcome)}`}>{statusLine}</span>
          <span className="px-1.5 py-0.5 rounded border border-stone-700 text-stone-300">{support}</span>
          <span className="text-stone-500">{models.length} model(s) · {claims.length} claim(s) · {checks.length} check(s)</span>
        </span>
      </button>

      {open && (
        <div className="px-2.5 pb-2.5 space-y-2 border-t border-[var(--theme-border)]/50 pt-2">
          <div className="text-[10px] text-stone-400 select-text">
            <span className="text-[var(--theme-primary)]">Original objective:</span> {record.objective}
          </div>
          <div className="flex flex-wrap gap-1">
            {(['claims', 'evidence', 'models', 'checks', 'disagreements'] as const).map((key) => (
              <button
                key={key}
                onClick={(e) => { e.stopPropagation(); setTab(key); }}
                className={`px-2 py-0.5 rounded text-[10px] cursor-pointer border ${
                  tab === key ? 'border-[var(--theme-primary)] text-[var(--theme-primary)]' : 'border-stone-700 text-stone-400'
                }`}
              >
                {key.toUpperCase()}
              </button>
            ))}
          </div>

          {tab === 'claims' && (
            <div className="space-y-1.5">
              <div className="text-[10px] text-stone-500">
                SUPPORTED = checked against evidence/deterministic validators. Agreement between models is never sufficient.
              </div>
              {claims.length === 0 && <div className="text-stone-400">No claims extracted.</div>}
              {claims.map(renderClaim)}
            </div>
          )}

          {tab === 'evidence' && (
            <div className="space-y-1.5">
              <div className="text-[10px] text-stone-500">
                Package fingerprint: <span className="text-[var(--theme-primary)]">{record.evidence?.fingerprint || 'unknown'}</span>
                {' · '}{record.evidence?.included_count ?? 0}/{record.evidence?.item_count ?? 0} items included in model context
              </div>
              {evidence.map((item) => (
                <div key={item.evidence_id} className="p-2 rounded bg-black/50 border border-[var(--theme-border)]/60">
                  <button
                    onClick={(e) => { e.stopPropagation(); setExpandedEvidence(expandedEvidence === item.evidence_id ? null : item.evidence_id); }}
                    className="w-full flex flex-wrap items-center gap-1.5 text-left cursor-pointer"
                  >
                    {expandedEvidence === item.evidence_id ? <ChevronDown className="w-3 h-3" /> : <ChevronRight className="w-3 h-3" />}
                    <FileText className="w-3 h-3 text-[var(--theme-primary)]" />
                    <span className="text-[var(--theme-primary)] font-semibold">{item.evidence_id}</span>
                    <span className="text-stone-400">{item.source_type}</span>
                    <span className="text-stone-500">trust={item.trust_level}</span>
                    {item.injection_suspected && (
                      <span className="text-[10px] text-red-300 border border-red-800 rounded px-1">PROMPT INJECTION — EXCLUDED</span>
                    )}
                    {!item.included_in_model_prompt && <span className="text-[10px] text-amber-300">NOT SENT TO MODELS</span>}
                    <span className="text-stone-600 ml-auto">sha256:{item.content_hash.slice(0, 12)}</span>
                  </button>
                  <div className="text-[10px] text-stone-500 truncate select-text">{item.source_reference}</div>
                  {expandedEvidence === item.evidence_id && (
                    <pre className="mt-1.5 p-2 rounded bg-black/80 text-[10px] text-stone-200 whitespace-pre-wrap break-all max-h-48 overflow-y-auto select-text">
                      {item.content}
                    </pre>
                  )}
                  {item.omitted_note && <div className="text-[10px] text-amber-300 mt-1">{item.omitted_note}</div>}
                </div>
              ))}
              {(record.evidence?.omitted || []).length > 0 && (
                <div className="text-[10px] text-amber-300">
                  {record.evidence.omitted.length} evidence item(s) omitted due to context limits — explicitly recorded.
                </div>
              )}
            </div>
          )}

          {tab === 'models' && (
            <div className="space-y-1.5">
              <div className="text-[10px] text-stone-500">
                Sequential evaluation: {record.resource_mode} · models unloaded after each assessment.
              </div>
              {models.map((model, index) => (
                <div key={`${model.provider}-${model.model}-${index}`} className="p-2 rounded bg-black/50 border border-[var(--theme-border)]/60 space-y-1">
                  <div className="flex flex-wrap gap-1.5 text-[10px]">
                    <span className="text-[var(--theme-primary)] font-semibold">{model.provider}:{model.model}</span>
                    <span className="text-stone-400">role={model.role}</span>
                    <span className={model.state === 'responded' ? 'text-sky-300' : 'text-red-300'}>state={model.state}</span>
                    <span className="text-stone-500">{model.latency_ms}ms</span>
                    <span className="text-stone-500">unload={model.unload_state || 'n/a'}</span>
                  </div>
                  <div className="text-[10px] text-stone-500">
                    evidence fingerprint: {model.evidence_fingerprint || 'none'} · {model.evidence_ids_received?.length || 0} evidence IDs received
                  </div>
                  {model.error && <div className="text-[10px] text-red-300">Error: {model.error}</div>}
                  {model.response_text && (
                    <details>
                      <summary className="text-[10px] text-[var(--theme-dim)] cursor-pointer">Model response (untrusted)</summary>
                      <pre className="mt-1 p-1.5 rounded bg-black/80 text-[10px] text-stone-300 whitespace-pre-wrap break-all max-h-40 overflow-y-auto select-text">
                        {model.response_text.slice(0, 3000)}
                      </pre>
                    </details>
                  )}
                </div>
              ))}
            </div>
          )}

          {tab === 'checks' && (
            <div className="space-y-1.5">
              {checks.length === 0 && <div className="text-stone-400">No deterministic checks were applicable.</div>}
              {checks.map((check) => (
                <div key={check.check_id} className="p-2 rounded bg-black/50 border border-[var(--theme-border)]/60">
                  <div className="flex flex-wrap gap-1.5 text-[10px]">
                    <span className={`px-1 rounded border ${statusTone(check.outcome)}`}>{check.outcome}</span>
                    <span className="text-[var(--theme-primary)]">{check.method}</span>
                    <span className="text-stone-500">{check.check_id} · {check.target}</span>
                  </div>
                  {check.details && <div className="text-[10px] text-stone-300 mt-0.5 select-text">{check.details}</div>}
                </div>
              ))}
            </div>
          )}

          {tab === 'disagreements' && (
            <div className="space-y-2">
              <div className="text-[10px] text-stone-500 select-text">
                {tri?.reasoning || 'No triangulation reasoning recorded.'}
              </div>
              <div className="flex flex-wrap gap-1.5 text-[10px]">
                <span className={`px-1.5 py-0.5 rounded border ${statusTone(outcome)}`}>{outcome.replace(/_/g, ' ')}</span>
                <span className="px-1.5 py-0.5 rounded border border-stone-700 text-stone-300">{support}</span>
              </div>
              {(tri?.resolved_disagreements || []).map((item, i) => (
                <div key={`res-${i}`} className="p-2 rounded bg-sky-950/30 border border-sky-800/60 text-[10px] text-sky-200 select-text">
                  RESOLVED: {String(item.resolution || '')}
                </div>
              ))}
              {(tri?.unresolved_disagreements || []).map((item, i) => (
                <div key={`unres-${i}`} className="p-2 rounded bg-amber-950/30 border border-amber-800/60 text-[10px] text-amber-200 flex gap-1 select-text">
                  <Scale className="w-3 h-3 shrink-0 mt-0.5" />
                  <span>UNRESOLVED: {String(item.left || '')} versus {String(item.right || '')} — {String(item.resolution || '')}</span>
                </div>
              ))}
              {(tri?.contradictions || []).map((item, i) => (
                <div key={`con-${i}`} className="p-2 rounded bg-red-950/30 border border-red-800/60 text-[10px] text-red-200 select-text">
                  <AlertTriangle className="w-3 h-3 inline mr-1" />
                  {String(item.details || item.expected || '')}
                </div>
              ))}
              {(tri?.missing_evidence || []).length > 0 && (
                <div className="p-2 rounded bg-black/50 border border-[var(--theme-border)]/60 text-[10px] text-stone-300">
                  <div className="text-[var(--theme-primary)] font-semibold mb-1">Missing evidence / limitations</div>
                  {(tri?.missing_evidence || []).map((gap, i) => <div key={i}>- {gap}</div>)}
                </div>
              )}
            </div>
          )}

          <div className="pt-1 border-t border-[var(--theme-border)]/40 flex flex-wrap items-center gap-1.5">
            <span className="text-[10px] text-stone-500">Feedback:</span>
            {FEEDBACK_OPTIONS.map((option) => (
              <button
                key={option.id}
                disabled={sending}
                onClick={(e) => { e.stopPropagation(); void sendFeedback(option.id); }}
                className="text-[10px] px-1.5 py-0.5 rounded border border-[var(--theme-border)]/60 text-stone-300 hover:text-[var(--theme-primary)] cursor-pointer disabled:opacity-50"
              >
                {option.label}
              </button>
            ))}
            <span className="ml-auto text-[10px] text-stone-500 flex items-center gap-1">
              <ThumbsUp className="w-3 h-3" /><ThumbsDown className="w-3 h-3" />
              {feedbackState}
            </span>
          </div>
        </div>
      )}
    </div>
  );
}

export default VerificationPanel;
