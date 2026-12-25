import React, { useEffect, useState } from 'react';
import { ThemeMode } from '../types/terminal';
import { JsonRecord, getCapabilities, getModels, getSettings, getSystemHealth } from '../services/vortexApi';
import { 
  Terminal, 
  MapPin, 
  FolderDown, 
  FileText, 
  Scale, 
  ShieldCheck, 
  Volume2, 
  VolumeX, 
  Monitor, 
  Binary, 
  Palette,
  Activity,
  LayoutGrid,
  CircleHelp,
  Info,
  History as HistoryIcon,
  Wrench,
} from 'lucide-react';
import { sound } from '../services/soundEffects';
import { RuntimeInfo, detectRuntime, onRuntimeChange } from '../services/runtime';
import { ActiveAi, onActiveAiChange } from '../services/activeAi';

interface HeaderBarProps {
  activeTab: 'terminal' | 'map' | 'out' | 'report' | 'fuzzy' | 'agent-reach';
  setActiveTab: (tab: 'terminal' | 'map' | 'out' | 'report' | 'fuzzy' | 'agent-reach') => void;
  theme: ThemeMode;
  setTheme: (theme: ThemeMode) => void;
  crtEnabled: boolean;
  setCrtEnabled: (val: boolean | ((prev: boolean) => boolean)) => void;
  matrixRainEnabled: boolean;
  setMatrixRainEnabled: (val: boolean | ((prev: boolean) => boolean)) => void;
  soundMuted: boolean;
  setSoundMuted: (val: boolean) => void;
  artifactCount: number;
  onOpenLauncher: () => void;
  onOpenPopup: (kind: string) => void;
}

export const HeaderBar: React.FC<HeaderBarProps> = ({
  activeTab,
  setActiveTab,
  theme,
  setTheme,
  crtEnabled,
  setCrtEnabled,
  matrixRainEnabled,
  setMatrixRainEnabled,
  soundMuted,
  setSoundMuted,
  artifactCount,
  onOpenLauncher,
  onOpenPopup,
}) => {
  const [hostLabel, setHostLabel] = useState('connecting…');
  const [providerBadges, setProviderBadges] = useState<{ name: string; state: string; reason: string }[]>([]);
  const [advisorLabel, setAdvisorLabel] = useState('Advisors: …');
  const [freeOnly, setFreeOnly] = useState<boolean | null>(null);
  const [runtime, setRuntime] = useState<RuntimeInfo | null>(null);
  const [activeAiState, setActiveAiState] = useState<ActiveAi | null>(null);

  // Runtime + active-AI badges: the operator must always know whether this
  // is ● LOCAL — Linux or ☁ WEB — Vercel, and which AI answered last.
  useEffect(() => {
    void detectRuntime();
    const offRuntime = onRuntimeChange(setRuntime);
    const offAi = onActiveAiChange(setActiveAiState);
    return () => { offRuntime(); offAi(); };
  }, []);

  // One honest telemetry pass from the live sidecar (no staged cluster stats).
  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      try {
        const [healthPayload, modelsPayload, capsPayload, settingsPayload] = await Promise.all([
          getSystemHealth(), getModels(), getCapabilities(), getSettings(),
        ]);
        if (cancelled) return;
        const host = ((healthPayload.health || {}) as JsonRecord).host as JsonRecord | undefined;
        const distro = ((host || {}).distribution || {}) as JsonRecord;
        const id = String(distro.id || (host || {}).kernel || 'host');
        const arch = String((host || {}).architecture || '');
        setHostLabel(`${id}${arch ? ` ${arch}` : ''}`);
        const providers = (((modelsPayload.model || {}) as JsonRecord).providers || {}) as JsonRecord;
        setProviderBadges(['llamafile', 'gguf', 'ollama'].map((name) => {
          const detail = (providers[name] || {}) as JsonRecord;
          return { name, state: String(detail.state || 'unknown'), reason: String(detail.reason || '') };
        }));
        const probes = (capsPayload.host_probes || {}) as JsonRecord;
        const installed = Array.isArray(probes.agents_installed) ? probes.agents_installed.length : 0;
        setAdvisorLabel(installed > 0 ? `Advisors: ${installed} READY` : 'Advisors: NONE');
        const settings = (settingsPayload.settings || settingsPayload || {}) as JsonRecord;
        setFreeOnly(settings.free_only_mode !== false);
      } catch {
        if (!cancelled) {
          setHostLabel('sidecar offline');
          setProviderBadges([]);
          setAdvisorLabel('Advisors: ?');
          setFreeOnly(null);
        }
      }
    };
    void load();
    return () => { cancelled = true; };
  }, []);

  const toggleSound = () => {
    const isMuted = sound.toggleMute();
    setSoundMuted(isMuted);
    if (!isMuted) sound.playSuccess();
  };

  const themes: { id: ThemeMode; label: string; colorHex: string }[] = [
    { id: 'matrix', label: 'Matrix Phosphor', colorHex: '#00ff66' },
    { id: 'amber', label: 'Cyber Amber', colorHex: '#ffb000' },
    { id: 'cyan', label: 'Ice Cyan SOC', colorHex: '#00f0ff' },
    { id: 'crimson', label: 'Blood Strike', colorHex: '#ff3366' },
    { id: 'violet', label: 'Synthetic Violet', colorHex: '#a855f7' },
  ];

  return (
    <header className="border-b border-[var(--theme-border)] bg-[var(--theme-surface)]/90 backdrop-blur-md px-3 py-2 select-none relative z-30 transition-colors">
      <div className="flex flex-wrap items-center justify-between gap-2">
        {/* Left: Start Menu, Branding & Host Status */}
        <div className="flex items-center space-x-3 min-w-0 max-w-full overflow-x-auto no-scrollbar whitespace-nowrap">
          <button
            onClick={() => {
              onOpenLauncher();
              sound.playKeypress();
            }}
            title="Vortex Terminal start menu"
            aria-label="Open graphical UI"
            className="flex items-center gap-1 px-2 py-1 rounded bg-[var(--theme-primary)] text-black hover:opacity-90 transition-opacity cursor-pointer font-bold text-[11px] tracking-wide"
          >
            <LayoutGrid className="w-4 h-4" />
            <span>GUI</span>
          </button>
          <button
            onClick={() => {
              onOpenPopup('helpwin');
              sound.playKeypress();
            }}
            title="Vortex Terminal Help"
            aria-label="Open Help"
            className="flex items-center gap-1 px-2 py-1 rounded border border-[var(--theme-border)] text-stone-200 hover:text-[var(--theme-primary)] hover:bg-[var(--theme-border)] transition-colors cursor-pointer text-[11px] font-bold"
          >
            <CircleHelp className="w-3.5 h-3.5" />
            <span>Help</span>
          </button>
          <button
            onClick={() => {
              onOpenPopup('about');
              sound.playKeypress();
            }}
            title="About Vortex Terminal"
            aria-label="Open About"
            className="flex items-center gap-1 px-2 py-1 rounded border border-[var(--theme-border)] text-stone-200 hover:text-[var(--theme-primary)] hover:bg-[var(--theme-border)] transition-colors cursor-pointer text-[11px] font-bold"
          >
            <Info className="w-3.5 h-3.5" />
            <span>About</span>
          </button>
          <button
            onClick={() => {
              onOpenPopup('history');
              sound.playKeypress();
            }}
            title="Conversation history"
            aria-label="Open conversation history"
            className="flex items-center gap-1 px-2 py-1 rounded border border-[var(--theme-border)] text-stone-200 hover:text-[var(--theme-primary)] hover:bg-[var(--theme-border)] transition-colors cursor-pointer text-[11px] font-bold"
          >
            <HistoryIcon className="w-3.5 h-3.5" />
            <span>History</span>
          </button>
          <button
            onClick={() => {
              onOpenPopup('dependencies');
              sound.playKeypress();
            }}
            title="Present and missing host dependencies"
            aria-label="Open host dependencies"
            className="flex items-center gap-1 px-2 py-1 rounded border border-[var(--theme-border)] text-stone-200 hover:text-[var(--theme-primary)] hover:bg-[var(--theme-border)] transition-colors cursor-pointer text-[11px] font-bold"
          >
            <Wrench className="w-3.5 h-3.5" />
            <span>Dependencies</span>
          </button>
          <div className="flex items-center space-x-2">
            <div className="relative">
              <div className="w-3 h-3 rounded-full bg-[var(--theme-primary)] animate-ping absolute opacity-75" />
              <div className="w-3 h-3 rounded-full bg-[var(--theme-primary)]" />
            </div>
            <div className="font-bold tracking-widest text-sm flex items-center gap-1.5 glow-primary">
              <ShieldCheck className="w-4 h-4 text-[var(--theme-primary)] inline" />
              <span>VORTEX TERMINAL</span>
              <span className="text-xs px-1.5 py-0.5 rounded bg-[var(--theme-border)] text-xs font-mono opacity-80">
                v0.3.0
              </span>
              {/* Runtime badge: the user must always know which runtime they are in. */}
              <span
                title={runtime?.runtime === 'WEB_CLOUD'
                  ? 'WEB / CLOUD runtime: the Vercel backend answers with cloud AI. Your local Linux machine is NOT connected.'
                  : runtime?.runtime === 'LOCAL_LINUX'
                    ? 'LOCAL runtime: the sidecar runs on this Linux machine with local adapters and (when installed) local Qwen.'
                    : 'Runtime not detected yet — no backend has answered.'}
                className={`text-[10px] font-bold px-1.5 py-0.5 rounded border font-mono ${
                  runtime?.runtime === 'WEB_CLOUD'
                    ? 'bg-sky-950/80 text-sky-300 border-sky-800/60'
                    : runtime?.runtime === 'LOCAL_LINUX'
                      ? 'bg-emerald-950/80 text-emerald-400 border-emerald-800/50'
                      : 'bg-stone-900 text-stone-500 border-stone-700'
                }`}
              >
                {runtime?.runtime === 'WEB_CLOUD' ? '☁ WEB — Vercel'
                  : runtime?.runtime === 'LOCAL_LINUX' ? '● LOCAL — Linux' : '○ RUNTIME ?'}
              </span>
              {activeAiState ? (
                <span
                  title={`Last answer came from ${activeAiState.mode === 'local' ? 'the LOCAL model' : 'a CLOUD provider'}: ${activeAiState.providerName} (${activeAiState.model})${activeAiState.fallbackNote ? ` — ${activeAiState.fallbackNote}` : ''}`}
                  className={`text-[10px] font-bold px-1.5 py-0.5 rounded border font-mono ${
                    activeAiState.mode === 'local'
                      ? 'bg-emerald-950/80 text-emerald-300 border-emerald-800/50'
                      : 'bg-indigo-950/80 text-indigo-300 border-indigo-800/60'
                  }`}
                >
                  {activeAiState.mode === 'local' ? 'LOCAL' : 'CLOUD'} · {activeAiState.providerName || activeAiState.provider}
                </span>
              ) : null}
            </div>
          </div>

          <div className="hidden lg:flex items-center text-xs text-stone-400 font-mono border-l border-[var(--theme-border)] pl-3 space-x-2">
            <span className="text-[var(--theme-dim)]">operator@vortex:</span>
            <span className="text-xs text-[var(--theme-primary)]">{hostLabel}</span>
            <span className="text-xs bg-emerald-950/80 text-emerald-400 px-1 rounded border border-emerald-800/50">
              {advisorLabel}
            </span>
            {freeOnly !== null ? (
              <button
                onClick={() => onOpenPopup('providers')}
                title={freeOnly
                  ? 'Free-only mode: paid and unknown-priced AI models are blocked. Click for provider details.'
                  : 'Paid AI providers are permitted. Click for provider details.'}
                className={`text-[10px] font-bold px-1.5 py-0.5 rounded border cursor-pointer ${freeOnly
                  ? 'bg-emerald-950/80 text-emerald-400 border-emerald-800/50'
                  : 'bg-amber-950/60 text-amber-300 border-amber-800/50'}`}
              >
                {freeOnly ? 'FREE ONLY · $0' : 'PAID ALLOWED'}
              </button>
            ) : null}
          </div>

          {/* Live Local-AI Provider States */}
          <div className="hidden xl:flex items-center space-x-1.5 text-[11px] font-mono border-l border-[var(--theme-border)] pl-3">
            {providerBadges.map((provider) => (
              <div
                key={provider.name}
                className="flex items-center space-x-1 px-1.5 py-0.5 rounded bg-black/40 border border-[var(--theme-border)] text-stone-300"
                title={provider.reason || provider.state}
              >
                <span
                  className="w-1.5 h-1.5 rounded-full"
                  style={{ backgroundColor: provider.state === 'available' ? 'var(--theme-primary)' : '#525252' }}
                />
                <span className="font-medium">{provider.name}</span>
                <span className="text-stone-500 text-[10px]">({provider.state})</span>
              </div>
            ))}
          </div>
        </div>

        {/* Center / Navigation Tabs */}
        <nav className="flex items-center space-x-1 font-mono text-xs overflow-x-auto no-scrollbar min-w-0 whitespace-nowrap">
          <button
            onClick={() => {
              setActiveTab('terminal');
              sound.playKeypress();
            }}
            className={`flex items-center gap-1.5 px-2.5 py-1 rounded transition-all cursor-pointer ${
              activeTab === 'terminal'
                ? 'bg-[var(--theme-primary)] text-black font-semibold shadow-sm'
                : 'text-stone-300 hover:text-[var(--theme-primary)] hover:bg-[var(--theme-border)]'
            }`}
          >
            <Terminal className="w-3.5 h-3.5" />
            <span>Terminal</span>
          </button>

          <button
            onClick={() => {
              setActiveTab('map');
              sound.playRadarBlip();
            }}
            className={`flex items-center gap-1.5 px-2.5 py-1 rounded transition-all cursor-pointer ${
              activeTab === 'map'
                ? 'bg-[var(--theme-primary)] text-black font-semibold shadow-sm'
                : 'text-stone-300 hover:text-[var(--theme-primary)] hover:bg-[var(--theme-border)]'
            }`}
          >
            <MapPin className="w-3.5 h-3.5" />
            <span>Tactical Map</span>
          </button>

          <button
            onClick={() => {
              setActiveTab('out');
              sound.playKeypress();
            }}
            className={`flex items-center gap-1.5 px-2.5 py-1 rounded transition-all cursor-pointer relative ${
              activeTab === 'out'
                ? 'bg-[var(--theme-primary)] text-black font-semibold shadow-sm'
                : 'text-stone-300 hover:text-[var(--theme-primary)] hover:bg-[var(--theme-border)]'
            }`}
          >
            <FolderDown className="w-3.5 h-3.5" />
            <span>/out Directory</span>
            {artifactCount > 0 && (
              <span className={`text-[10px] px-1 rounded-full font-bold ${activeTab === 'out' ? 'bg-black text-[var(--theme-primary)]' : 'bg-[var(--theme-primary)] text-black'}`}>
                {artifactCount}
              </span>
            )}
          </button>

          <button
            onClick={() => {
              setActiveTab('report');
              sound.playKeypress();
            }}
            className={`flex items-center gap-1.5 px-2.5 py-1 rounded transition-all cursor-pointer ${
              activeTab === 'report'
                ? 'bg-[var(--theme-primary)] text-black font-semibold shadow-sm'
                : 'text-stone-300 hover:text-[var(--theme-primary)] hover:bg-[var(--theme-border)]'
            }`}
          >
            <FileText className="w-3.5 h-3.5" />
            <span>Report Gen</span>
          </button>

          <button
            onClick={() => {
              setActiveTab('fuzzy');
              sound.playFuzzyArbiter();
            }}
            className={`flex items-center gap-1.5 px-2.5 py-1 rounded transition-all cursor-pointer ${
              activeTab === 'fuzzy'
                ? 'bg-[var(--theme-primary)] text-black font-semibold shadow-sm'
                : 'text-stone-300 hover:text-[var(--theme-primary)] hover:bg-[var(--theme-border)]'
            }`}
          >
            <Scale className="w-3.5 h-3.5" />
            <span>Fuzzy Consensus</span>
          </button>

          <button
            onClick={() => {
              setActiveTab('agent-reach');
              sound.playKeypress();
            }}
            className={`flex items-center gap-1.5 px-2.5 py-1 rounded transition-all cursor-pointer ${
              activeTab === 'agent-reach'
                ? 'bg-[var(--theme-primary)] text-black font-semibold shadow-sm'
                : 'text-stone-300 hover:text-[var(--theme-primary)] hover:bg-[var(--theme-border)]'
            }`}
          >
            <Activity className="w-3.5 h-3.5" />
            <span className="hidden sm:inline">Agent Reach</span>
          </button>
        </nav>

        {/* Right: Controls, Audio, CRT, Rain & Theme Switcher */}
        <div className="flex items-center space-x-1.5">
          {/* Sound Toggle */}
          <button
            onClick={toggleSound}
            title={soundMuted ? 'Unmute Audio Feedback' : 'Mute Audio Feedback'}
            className="p-1.5 rounded hover:bg-[var(--theme-border)] text-stone-300 hover:text-[var(--theme-primary)] transition-colors cursor-pointer"
          >
            {soundMuted ? <VolumeX className="w-4 h-4 text-stone-500" /> : <Volume2 className="w-4 h-4 text-[var(--theme-primary)]" />}
          </button>

          {/* CRT Scanline Toggle */}
          <button
            onClick={() => {
              setCrtEnabled(prev => !prev);
              sound.playKeypress();
            }}
            title={`CRT Scanline Effects: ${crtEnabled ? 'ON' : 'OFF'}`}
            className={`p-1.5 rounded hover:bg-[var(--theme-border)] transition-colors cursor-pointer ${
              crtEnabled ? 'text-[var(--theme-primary)] bg-[var(--theme-border)]/50' : 'text-stone-500'
            }`}
          >
            <Monitor className="w-4 h-4" />
          </button>

          {/* Matrix Rain Toggle */}
          <button
            onClick={() => {
              setMatrixRainEnabled(prev => !prev);
              sound.playKeypress();
            }}
            title={`Digital Matrix Rain: ${matrixRainEnabled ? 'ON' : 'OFF'}`}
            className={`p-1.5 rounded hover:bg-[var(--theme-border)] transition-colors cursor-pointer ${
              matrixRainEnabled ? 'text-[var(--theme-primary)] bg-[var(--theme-border)]/50' : 'text-stone-500'
            }`}
          >
            <Binary className="w-4 h-4" />
          </button>

          {/* Theme Palette Chooser */}
          <div className="flex items-center space-x-1 border-l border-[var(--theme-border)] pl-1.5">
            <Palette className="w-3.5 h-3.5 text-stone-400 mr-0.5" />
            {themes.map((t) => (
              <button
                key={t.id}
                onClick={() => {
                  setTheme(t.id);
                  sound.playKeypress();
                }}
                title={t.label}
                className={`w-3.5 h-3.5 rounded-full transition-transform cursor-pointer ${
                  theme === t.id ? 'scale-125 ring-2 ring-white/70' : 'opacity-60 hover:opacity-100 hover:scale-110'
                }`}
                style={{ backgroundColor: t.colorHex }}
              />
            ))}
          </div>
        </div>
      </div>
    </header>
  );
};
