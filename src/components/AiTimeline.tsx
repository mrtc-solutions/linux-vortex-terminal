/* Interaction timeline of one local AI run, taken from recorded events only. */
import type { JsonRecord } from '../services/vortexApi';
import { asRecord } from './popups/common';

const TONE: Record<string, string> = {
  fallback: 'text-amber-300', rejected: 'text-amber-300', review_incomplete: 'text-rose-300',
  inference_failed: 'text-rose-300', validated: 'text-emerald-300', compared: 'text-emerald-300',
};

export function AiTimeline({ run }: { run: JsonRecord }) {
  const events = Array.isArray(run.timeline) ? run.timeline.map(asRecord) : [];
  const result = asRecord(run.result);
  return (
    <div className="space-y-2">
      <div className="text-[11px] text-stone-400">
        Requested {String(run.requested_mode || '').toUpperCase()} · used {String(run.mode || '—').toUpperCase()} · {String(run.state)}
        {run.mode_reason ? <div className="text-stone-300">{String(run.mode_reason)}</div> : null}
      </div>
      <ol aria-label="Interaction timeline" className="border-l border-[var(--theme-border)] pl-3 space-y-1">
        {events.map((event, index) => {
          const metrics = asRecord(event.metrics);
          const memory = asRecord(event.memory);
          return (
            <li key={index} className={`text-[11px] ${TONE[String(event.kind)] || 'text-stone-300'}`}>
              <span className="text-stone-500 mr-2">{(Number(event.at_ms || 0) / 1000).toFixed(1)}s</span>
              {String(event.message)}
              {metrics.wall_ms != null && (
                <span className="text-stone-500">
                  {' '}[{(Number(metrics.wall_ms) / 1000).toFixed(1)}s, {metrics.tokens_per_second != null ? `${String(metrics.tokens_per_second)} tok/s` : 'speed unknown'}
                  {memory.measured_mb != null ? `, ${String(memory.measured_mb)} MB RAM` : ''}]
                </span>
              )}
              {Array.isArray(event.warnings) && event.warnings.map((warning, at) => <div key={at} className="text-amber-300">⚠ {String(warning)}</div>)}
            </li>
          );
        })}
      </ol>
      {!!(result.answer || result.message) && (
        <pre className="whitespace-pre-wrap break-words select-text text-[11px] text-stone-200 bg-black/40 border border-[var(--theme-border)] rounded p-2">{String(result.answer || result.message)}</pre>
      )}
    </div>
  );
}
