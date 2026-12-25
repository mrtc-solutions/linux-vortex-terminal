/* Local AI orchestrator: models, modes, interaction timeline, configuration.
   Every value comes from the sidecar, which reads it live from Ollama. */
import { useCallback, useEffect, useRef, useState } from 'react';
import type { KeyboardEvent as ReactKeyboardEvent } from 'react';
import { apiGet, apiPost, JsonRecord } from '../../services/vortexApi';
import { AI_MODES, AiMode, getLocalAi, getLocalAiRun, localAiAction } from '../../services/localAi';
import { AiTimeline } from '../AiTimeline';
import { DangerButton, EmptyLine, ErrorLine, GhostButton, PrimaryButton, Section, StateBadge, asRecord, inputCls } from './common';

const TABS = ['Models', 'Run', 'Configuration', 'Environment'] as const;
const text = (value: unknown, fallback = '—') => (value === null || value === undefined || value === '' ? fallback : String(value));
const list = (value: unknown) => (Array.isArray(value) ? value : []);
const BUSY_DOWNLOAD = ['queued', 'preparing', 'starting', 'started', 'running', 'downloading', 'pulling', 'verifying', 'cancelling'];

export function LocalAi() {
  const [tab, setTab] = useState<(typeof TABS)[number]>('Models');
  const [data, setData] = useState<JsonRecord>({});
  const [environment, setEnvironment] = useState<JsonRecord>({});
  const [runs, setRuns] = useState<JsonRecord[]>([]);
  const [run, setRun] = useState<JsonRecord>({});
  const [request, setRequest] = useState('');
  const [mode, setMode] = useState<'' | AiMode>('');
  const [preview, setPreview] = useState<JsonRecord>({});
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const alive = useRef(true);
  const runId = String(run.id || '');
  const selected = useRef('');
  const activeTabIndex = Math.max(0, TABS.indexOf(tab));

  // Roving tab order: one tab stop for the whole tablist, arrow keys to move.
  const onTabKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    const keys = ['ArrowRight', 'ArrowLeft', 'Home', 'End'];
    if (!keys.includes(event.key)) return;
    event.preventDefault();
    let next = activeTabIndex;
    if (event.key === 'ArrowRight') next = (activeTabIndex + 1) % TABS.length;
    if (event.key === 'ArrowLeft') next = (activeTabIndex - 1 + TABS.length) % TABS.length;
    if (event.key === 'Home') next = 0;
    if (event.key === 'End') next = TABS.length - 1;
    setTab(TABS[next]);
    const buttons = Array.from(event.currentTarget.querySelectorAll<HTMLElement>('[role="tab"]'));
    buttons[next]?.focus();
  };

  const refresh = useCallback(async () => {
    try {
      const [status, history] = await Promise.all([getLocalAi(), apiGet<JsonRecord>('/api/local-ai/runs')]);
      if (!alive.current) return;
      setData(asRecord(status.local_ai));
      setRuns(list(history.runs).map(asRecord));
      if (runId) {
        const detail = await getLocalAiRun(runId);
        // A slow answer must not replace a run selected in the meantime.
        if (alive.current && selected.current === runId) setRun(asRecord(detail.run));
      }
    } catch (err) { if (alive.current) setError(err instanceof Error ? err.message : String(err)); }
  }, [runId]);

  useEffect(() => {
    alive.current = true;
    selected.current = runId;
    void refresh();
    const timer = window.setInterval(() => void refresh(), 2000);
    return () => { alive.current = false; window.clearInterval(timer); };
  }, [refresh, runId]);
  useEffect(() => {
    if (tab !== 'Environment') return;
    apiGet<JsonRecord>('/api/local-ai/environment')
      .then((payload) => setEnvironment(asRecord(payload.environment)))
      .catch((err: unknown) => setError(err instanceof Error ? err.message : String(err)));
  }, [tab]);

  const act = async (label: string, action: () => Promise<unknown>) => {
    setBusy(label); setError('');
    try { await action(); await refresh(); } catch (err) { setError(err instanceof Error ? err.message : String(err)); } finally { setBusy(''); }
  };
  const save = (key: string, value: unknown) => act(key, () => apiPost('/api/settings', { [key]: value }));

  const ollama = asRecord(data.ollama);
  const models = list(data.models).map(asRecord);
  const config = asRecord(data.config);
  const benchmark = asRecord(data.benchmark);
  const capabilities = asRecord(data.capabilities);
  const benchmarking = benchmark.state === 'running';

  const select = (key: string, label: string, options: string[], empty: string) => (
    <label key={key} className="block text-[11px]">{label}
      <select className={inputCls} value={String(config[key] || '')} disabled={!!busy} onChange={(event) => void save(key, event.target.value)}>
        <option value="">{empty}</option>
        {options.map((name) => <option key={name} value={name}>{name}</option>)}
      </select>
    </label>
  );
  const number = (key: string, label: string, min: number, max: number) => (
    <label key={key} className="block text-[11px]">{label} ({min}–{max})
      <input key={String(config[key])} type="number" min={min} max={max} defaultValue={Number(config[key] ?? min)} className={inputCls} disabled={!!busy}
        onBlur={(event) => { const next = Number(event.target.value); if (Number.isFinite(next) && next !== config[key]) void save(key, Math.max(min, Math.min(max, Math.round(next)))); }} />
    </label>
  );
  const toggle = (key: string, label: string) => (
    <label key={key} className="flex items-center gap-2 text-[11px]">
      <input type="checkbox" checked={config[key] === true} disabled={!!busy} onChange={(event) => void save(key, event.target.checked)} />{label}
    </label>
  );

  return (
    <div className="p-4 space-y-3 text-stone-300 text-xs">
      <div className="flex flex-wrap items-center gap-2">
        <StateBadge state={ollama.state === 'healthy' ? 'available' : text(ollama.state, 'checking')} />
        <span>Ollama {text(ollama.version, 'not reachable')} · loopback only</span>
        {asRecord(data.gate).busy === true && <span className="text-amber-300">Working: {text(asRecord(data.gate).holder)}</span>}
      </div>
      {!!ollama.reason && <ErrorLine message={String(ollama.reason)} />}
      <ErrorLine message={error} />
      <div role="tablist" aria-label="Local AI sections" className="flex gap-1" onKeyDown={onTabKeyDown}>
        {TABS.map((name, index) => <GhostButton
          key={name}
          id={`localai-tab-${index}`}
          role="tab"
          aria-selected={tab === name}
          aria-controls="localai-panel"
          tabIndex={tab === name ? 0 : -1}
          className={tab === name ? 'text-[var(--theme-primary)] border-[var(--theme-primary)]' : ''}
          onClick={() => setTab(name)}
        >{name}</GhostButton>)}
      </div>

      <div role="tabpanel" id="localai-panel" aria-labelledby={`localai-tab-${activeTabIndex}`} tabIndex={0} className="space-y-3 outline-none">

      {tab === 'Models' && <Section title="Registered local models">
        <p className="text-stone-400">Intended roles are not proof of ability. A model is used only after it passes a benchmark and you approve it.</p>
        {benchmark.state !== undefined && benchmark.state !== 'idle' && <div className="border border-[var(--theme-border)] rounded p-2">
          Benchmark of {text(benchmark.name)}: {text(benchmark.state)} · {text(benchmark.done, '0')}/{text(benchmark.total, '0')} {benchmarking ? text(benchmark.case, '') : ''}
          {!!benchmark.error && <div className="text-rose-300">{String(benchmark.error)}</div>}
          {benchmarking && <DangerButton className="ml-2" onClick={() => void act('cancel', () => localAiAction('benchmark/cancel'))}>Cancel benchmark</DangerButton>}
        </div>}
        {!models.length && <EmptyLine message="Reading the registry…" />}
        {models.map((model) => {
          const name = String(model.name);
          const download = asRecord(model.download);
          const downloading = BUSY_DOWNLOAD.includes(String(download.status));
          const memory = asRecord(model.memory);
          const results = Object.entries(asRecord(model.benchmarks)).map(([key, value]) => [key, asRecord(value)] as const);
          const go = (action: string, body: JsonRecord = {}) => void act(`${action} ${name}`, () => localAiAction(action, { name, ...body }));
          return <article key={name} aria-label={name} className="border border-[var(--theme-border)] rounded p-2 space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <b className="break-all">{name}</b><StateBadge state={text(model.state_label)} />
              {model.loaded === true && model.state !== 'loaded' && <StateBadge state="Loaded" />}
            </div>
            <div className="text-stone-400">{text(model.purpose)}</div>
            <div className="text-[11px]">Intended: {list(model.intended).map((key) => text(capabilities[String(key)], String(key))).join(', ')}
              {' · '}Validated: {list(model.validated).map((key) => text(capabilities[String(key)], String(key))).join(', ') || 'nothing yet'}</div>
            <div className="text-[11px] text-stone-400">
              Disk {memory.disk_mb ? `${String(memory.disk_mb)} MB` : `about ${text(model.download_estimate_gb)} GB to download`}
              {' · '}RAM {memory.required_mb ? `${String(memory.required_mb)} MB (${String(memory.basis)})` : 'unknown until installed'}
              {' · '}Speed {model.tokens_per_second ? `${String(model.tokens_per_second)} tok/s` : 'not measured'}
              {' · '}Typical answer {model.median_latency_ms ? `${(Number(model.median_latency_ms) / 1000).toFixed(1)} s` : 'not measured'}
            </div>
            {results.map(([key, item]) => <details key={key} className="text-[11px]"><summary>{text(capabilities[key], key)}: {String(item.passed)}/{String(item.total)} {item.validated ? 'passed' : 'not enough to validate'}</summary>
              {list(item.cases).map(asRecord).map((entry) => <div key={String(entry.id)} className={entry.passed ? 'text-emerald-300' : 'text-rose-300'}>{String(entry.id)}: {entry.passed ? 'pass' : `fail — ${text(entry.reply, 'no reply').slice(0, 160)}`}</div>)}
            </details>)}
            {model.approval_stale === true && <div className="text-amber-300">The model changed after approval. Benchmark and approve it again.</div>}
            {!!model.error && <div className="text-rose-300">{String(model.error)}</div>}
            {downloading && <div>
              <progress aria-label={`Download of ${name}`} className="w-full" max={100} value={download.percent != null ? Number(download.percent) : undefined} />
              <span>{text(download.status)}{download.percent != null ? ` ${Math.round(Number(download.percent))}%` : ''}</span>
            </div>}
            <div className="flex flex-wrap gap-1">
              {!model.installed && !downloading && <PrimaryButton disabled={!!busy || ollama.state !== 'healthy'} onClick={() => go('pull')}>Download</PrimaryButton>}
              {downloading && <DangerButton onClick={() => void act('cancel', () => apiPost('/api/ollama/models/cancel', { name }))}>Cancel download</DangerButton>}
              {model.available === true && <>
                {model.loaded === true ? <GhostButton disabled={!!busy} onClick={() => go('unload')}>Unload</GhostButton> : <GhostButton disabled={!!busy || !model.enabled} onClick={() => go('load')}>Load</GhostButton>}
                <GhostButton disabled={!!busy || benchmarking || !model.enabled} onClick={() => go('benchmark')}>Benchmark</GhostButton>
                {model.approved === true ? <GhostButton disabled={!!busy} onClick={() => go('approve', { value: false })}>Withdraw approval</GhostButton>
                  : <PrimaryButton disabled={!!busy || !list(model.validated).length || !model.enabled} title="Needs a passed benchmark" onClick={() => go('approve', { value: true })}>Approve for routing</PrimaryButton>}
              </>}
              <GhostButton disabled={!!busy} onClick={() => go('enable', { value: !model.enabled })}>{model.enabled ? 'Disable' : 'Enable'}</GhostButton>
            </div>
            {busy.endsWith(name) && <div className="text-amber-300">{busy}…</div>}
          </article>;
        })}
      </Section>}

      {tab === 'Run' && <Section title="Ask the local models">
        <textarea aria-label="Local AI request" rows={5} className={inputCls} value={request} onChange={(event) => { setRequest(event.target.value); setPreview({}); }}
          placeholder={'Question on the first line. Paste logs or code below it; they become the evidence.'} />
        <select aria-label="Mode for this task" className={inputCls} value={mode} onChange={(event) => { setMode(event.target.value as '' | AiMode); setPreview({}); }}>
          <option value="">Default ({text(config.local_ai_mode, 'auto')})</option>
          {AI_MODES.map((item) => <option key={item.id} value={item.id}>{item.label} — {item.help}</option>)}
        </select>
        <div className="flex gap-1">
          <PrimaryButton disabled={!!busy || !request.trim()} onClick={() => void act('run', async () => {
            const reply = await localAiAction<{ run?: JsonRecord }>('runs', { request, ...(mode ? { ai_mode: mode } : {}) });
            setRun(asRecord(reply.run));
          })}>Run</PrimaryButton>
          <GhostButton disabled={!!busy || !request.trim()} onClick={() => void act('explain', async () => {
            const reply = await localAiAction<{ decision?: JsonRecord }>('explain', { request, ...(mode ? { ai_mode: mode } : {}) });
            setPreview(asRecord(reply.decision));
          })}>Which mode would be used?</GhostButton>
          {run.state === 'running' && <DangerButton onClick={() => void act('stop', () => localAiAction('cancel', { run_id: runId }))}>Stop</DangerButton>}
        </div>
        {!!preview.mode && <p>{String(preview.reason)} Eligible: {list(preview.eligible).map(String).join(', ') || 'none'}.</p>}
        {!!runId && <AiTimeline run={run} />}
        <Section title="Recent runs">
          {!runs.length && <EmptyLine message="No local AI run is recorded." />}
          {runs.map((item) => <GhostButton key={String(item.id)} className="block w-full text-left" onClick={() => setRun(item)}>
            {new Date(String(item.started_at)).toLocaleString()} · {text(item.mode, 'none').toUpperCase()} · {text(item.task_type)} · {String(item.state)} · {String(item.source)}
          </GhostButton>)}
        </Section>
      </Section>}

      {tab === 'Configuration' && <Section title="Configuration">
        <fieldset className="space-y-1"><legend className="text-[11px]">Default mode</legend>
          {AI_MODES.map((item) => <label key={item.id} className="flex gap-2 text-[11px]">
            <input type="radio" name="default-ai-mode" checked={config.local_ai_mode === item.id} disabled={!!busy} onChange={() => void save('local_ai_mode', item.id)} />
            <span><b>{item.label}</b> {item.help}</span></label>)}
        </fieldset>
        {select('local_ai_preferred_model', 'Preferred model for Fast', models.map((item) => String(item.name)), 'Fastest eligible model')}
        {toggle('local_ai_allow_fallback', 'Fast may use another approved model if the first one is unavailable (always recorded)')}
        {select('local_ai_fallback_model', 'Preferred fallback', models.map((item) => String(item.name)), 'Next best eligible model')}
        {['coding', 'security_coding', 'security_analysis', 'ids'].map((kind) => select(`local_ai_specialist_${kind}`, `Preferred specialist: ${text(capabilities[kind === 'ids' ? 'ids_risk' : kind], kind)}`, models.map((item) => String(item.name)), 'Best benchmark result'))}
        {number('local_ai_council_participants', 'Council: most models', 2, 3)}
        {number('local_ai_council_timeout_seconds', 'Council: time limit in seconds', 60, 1800)}
        {toggle('local_ai_council_summary', 'Council: let a validated summariser reword the result')}
        {number('local_ai_timeout_seconds', 'Time limit per model in seconds', 20, 900)}
        {number('local_ai_memory_reserve_mb', 'RAM to keep free in MB', 256, 8192)}
        {number('local_ai_context_tokens', 'Context limit in tokens', 1024, 4096)}
        {number('local_ai_max_output_tokens', 'Answer limit in tokens', 64, 1024)}
        {number('local_ai_max_retries', 'Retries of an unusable answer', 0, 2)}
      </Section>}

      {tab === 'Environment' && <Section title="This computer">
        {!environment.kernel && <EmptyLine message="Checking…" />}
        {!!environment.kernel && <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
          {[['System', `${text(environment.distribution)} · ${text(environment.architecture)}`], ['CPU cores', text(environment.cpu_cores)],
            ['RAM', `${text(environment.ram_available_mb)} of ${text(environment.ram_total_mb)} MB free`], ['Disk free', `${text(environment.disk_free_gb)} GB`],
            ['GPU', asRecord(environment.gpu).usable_for_inference ? 'Usable GPU found' : 'CPU only'],
            ['Ollama program', text(asRecord(environment.ollama).path, 'not installed')], ['Ollama service', text(asRecord(environment.ollama).service)],
            ['Ollama API', `${text(asRecord(environment.ollama).api_state)} · ${text(asRecord(environment.ollama).endpoint)}`],
          ].map(([key, value]) => <div key={key} className="contents"><dt className="text-stone-500">{key}</dt><dd className="break-all">{value}</dd></div>)}
        </dl>}
      </Section>}
      </div>
    </div>
  );
}
