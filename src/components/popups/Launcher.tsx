/* Vortex Terminal start menu — a Linux-like launcher grid. Every tile opens a real
   tab or a live sidecar-backed popup. */
import React, { useRef, useState } from 'react';
import {
  Activity, BrainCircuit, Crosshair, Database, FileText, FolderDown, History,
  ListChecks, LayoutGrid, MapPin, Monitor, Scale, Settings as SettingsIcon, Terminal as TerminalIcon,
  TerminalSquare, Wrench, Bot, Cpu, CircleHelp, Info,
} from 'lucide-react';
import { sound } from '../../services/soundEffects';

interface LauncherProps {
  onGoTab: (tab: 'terminal' | 'map' | 'out' | 'report' | 'fuzzy' | 'agent-reach') => void;
  onOpenPopup: (kind: string) => void;
  onClose: () => void;
}

interface Tile {
  label: string;
  hint: string;
  icon: React.ReactNode;
  action: () => void;
}

export const Launcher: React.FC<LauncherProps> = ({ onGoTab, onOpenPopup, onClose }) => {
  const go = (action: () => void) => () => {
    sound.playKeypress();
    onClose();
    action();
  };

  const tiles: Tile[] = [
    { label: 'GUI', hint: 'Graphical workspace', icon: <LayoutGrid className="w-5 h-5" />, action: go(() => onGoTab('terminal')) },
    { label: 'Agent Mode', hint: 'Bounded runs', icon: <Bot className="w-5 h-5" />, action: go(() => onOpenPopup('agent')) },
    { label: 'Dependencies', hint: 'Present + missing', icon: <Wrench className="w-5 h-5" />, action: go(() => onOpenPopup('dependencies')) },
    { label: 'Terminal', hint: 'Ask + run', icon: <TerminalIcon className="w-5 h-5" />, action: go(() => onGoTab('terminal')) },
    { label: 'Tactical Map', hint: 'Asset graph', icon: <MapPin className="w-5 h-5" />, action: go(() => onGoTab('map')) },
    { label: '/out', hint: 'Evidence', icon: <FolderDown className="w-5 h-5" />, action: go(() => onGoTab('out')) },
    { label: 'Reports', hint: 'Read + export', icon: <FileText className="w-5 h-5" />, action: go(() => onGoTab('report')) },
    { label: 'Fuzzy Router', hint: 'Live routing', icon: <Scale className="w-5 h-5" />, action: go(() => onGoTab('fuzzy')) },
    { label: 'Agent Reach', hint: 'Roster + caps', icon: <Bot className="w-5 h-5" />, action: go(() => onGoTab('agent-reach')) },
    { label: 'Host Shell', hint: 'Live PTY', icon: <TerminalSquare className="w-5 h-5" />, action: go(() => onOpenPopup('shell')) },
    { label: 'Remote Sessions', hint: 'Authorized desktops', icon: <Monitor className="w-5 h-5" />, action: go(() => onOpenPopup('remote')) },
    { label: 'Tasks', hint: 'Ledger', icon: <ListChecks className="w-5 h-5" />, action: go(() => onOpenPopup('tasks')) },
    { label: 'Scope', hint: 'Engagements', icon: <Crosshair className="w-5 h-5" />, action: go(() => onOpenPopup('scope')) },
    { label: 'Tools', hint: 'Inventory', icon: <Wrench className="w-5 h-5" />, action: go(() => onOpenPopup('tools')) },
    { label: 'Models', hint: 'Local AI', icon: <BrainCircuit className="w-5 h-5" />, action: go(() => onOpenPopup('models')) },
    { label: 'AI Providers', hint: 'Local + free cloud', icon: <BrainCircuit className="w-5 h-5" />, action: go(() => onOpenPopup('providers')) },
    { label: 'System', hint: 'Health', icon: <Activity className="w-5 h-5" />, action: go(() => onOpenPopup('system')) },
    { label: 'Conversations', hint: 'Threads', icon: <History className="w-5 h-5" />, action: go(() => onOpenPopup('history')) },
    { label: 'Memory', hint: 'Knowledge', icon: <Database className="w-5 h-5" />, action: go(() => onOpenPopup('memory')) },
    { label: 'Settings', hint: 'Policy', icon: <SettingsIcon className="w-5 h-5" />, action: go(() => onOpenPopup('settings')) },
    { label: 'Local AI', hint: 'Models and modes', icon: <Bot className="w-5 h-5" />, action: go(() => onOpenPopup('localai')) },
    { label: 'AI Ops', hint: 'Advisory trace', icon: <Cpu className="w-5 h-5" />, action: go(() => onOpenPopup('aiops')) },
    { label: 'Help', hint: 'Reference', icon: <CircleHelp className="w-5 h-5" />, action: go(() => onOpenPopup('helpwin')) },
    { label: 'About', hint: 'App + downloads', icon: <Info className="w-5 h-5" />, action: go(() => onOpenPopup('about')) },
  ];

  // Roving tab order across the grid: one tab stop, arrow keys to move.
  // The column count is read from the rendered grid so the arrows follow the
  // responsive 3/5-column layout instead of a hard-coded guess.
  const grid = useRef<HTMLDivElement | null>(null);
  const [active, setActive] = useState(0);
  const columns = () => {
    const style = grid.current ? getComputedStyle(grid.current).gridTemplateColumns : '';
    const count = style ? style.split(' ').filter(Boolean).length : 0;
    return count > 0 ? count : 1;
  };
  const move = (index: number) => {
    const next = (index + tiles.length) % tiles.length;
    setActive(next);
    const buttons = grid.current ? Array.from(grid.current.querySelectorAll<HTMLElement>('button')) : [];
    buttons[next]?.focus();
  };
  const onKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    const perRow = columns();
    const map: Record<string, number> = {
      ArrowRight: active + 1,
      ArrowLeft: active - 1,
      ArrowDown: active + perRow,
      ArrowUp: active - perRow,
      Home: 0,
      End: tiles.length - 1,
    };
    if (!(event.key in map)) return;
    event.preventDefault();
    move(map[event.key]);
  };

  return (
    <div className="p-4">
      <div ref={grid} role="group" aria-label="Application launchers" className="grid grid-cols-3 sm:grid-cols-5 gap-2" onKeyDown={onKeyDown}>
        {tiles.map((tile, index) => (
          <button
            key={tile.label}
            onClick={tile.action}
            tabIndex={index === active ? 0 : -1}
            onFocus={() => setActive(index)}
            className="flex flex-col items-center gap-1 p-3 rounded bg-black/50 border border-[var(--theme-border)] text-stone-300 hover:text-[var(--theme-primary)] hover:border-[var(--theme-primary)] hover:bg-black/70 transition-all cursor-pointer focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--theme-primary)]"
          >
            <span className="text-[var(--theme-primary)]">{tile.icon}</span>
            <span className="font-bold text-[11px]">{tile.label}</span>
            <span className="text-[9px] text-stone-500">{tile.hint}</span>
          </button>
        ))}
      </div>
    </div>
  );
};
