/* Vortex Terminal popup window manager — every secondary surface opens here.
   Minimize / maximize / close + restore tray + focus order + Esc to close.
   Windows are lazy: content mounts only while the popup is open. */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';

export interface PopupSpec {
  id: string;
  title: string;
  icon?: React.ReactNode;
  content: React.ReactNode;
  width?: number;
  height?: number;
}

export interface FocusRequest {
  /** Popup id to raise (open-or-focus flows). */
  id: string;
  /** Changes on every request so repeated focuses still fire. */
  nonce: number;
}

interface WindowManagerProps {
  popups: PopupSpec[];
  onClose: (id: string) => void;
  focusRequest?: FocusRequest | null;
}

type WindowState = 'normal' | 'minimized' | 'maximized';

interface FrameState {
  windowState: WindowState;
  z: number;
  x?: number;
  y?: number;
}

const CASCADE_DX = 36;
const CASCADE_DY = 30;

/** Everything inside a window that a keyboard user can reach. */
const FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

/** Keep Tab inside the window only while the user is tabbing through it.
 *  These dialogs are non-modal, so focus is never trapped globally: moving
 *  focus elsewhere by mouse or shortcut still works. */
function containTabWithinWindow(event: React.KeyboardEvent<HTMLDivElement>): void {
  if (event.key !== 'Tab') return;
  const surface = event.currentTarget;
  const focusable = Array.from(surface.querySelectorAll<HTMLElement>(FOCUSABLE))
    .filter((element) => element.getClientRects().length > 0);
  if (focusable.length === 0) {
    event.preventDefault();
    surface.focus();
    return;
  }
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  const active = document.activeElement;
  if (event.shiftKey) {
    if (active === first || active === surface) {
      event.preventDefault();
      last.focus();
    }
    return;
  }
  if (active === last) {
    event.preventDefault();
    first.focus();
  }
}

export const WindowManager: React.FC<WindowManagerProps> = ({ popups, onClose, focusRequest }) => {
  const [frames, setFrames] = useState<Record<string, FrameState>>({});
  const [viewport, setViewport] = useState({ width: window.innerWidth, height: window.innerHeight });
  useEffect(() => {
    const resize = () => setViewport({ width: window.innerWidth, height: window.innerHeight });
    window.addEventListener('resize', resize);
    return () => window.removeEventListener('resize', resize);
  }, []);
  const drag = useRef<{ id: string; x: number; y: number; left: number; top: number } | null>(null);
  const zCounter = useRef(50);
  // Focus bookkeeping: each window remembers the control that opened it so the
  // keyboard user is returned to a sensible place when it closes.
  const windowNodes = useRef<Record<string, HTMLDivElement | null>>({});
  const invokers = useRef<Record<string, HTMLElement | null>>({});
  const openOrder = useRef<string[]>([]);

  const bringToFront = useCallback((id: string) => {
    zCounter.current += 1;
    const z = zCounter.current;
    setFrames((prev) => ({
      ...prev,
      [id]: { ...prev[id], windowState: prev[id]?.windowState || 'normal', z },
    }));
  }, []);

  // Move focus into a window when it opens, and hand focus back to the control
  // that opened it when it closes. Non-modal: nothing is trapped globally.
  useEffect(() => {
    const ids = popups.map((popup) => popup.id);
    const previous = openOrder.current;
    const added = ids.filter((id) => !previous.includes(id));
    const removed = previous.filter((id) => !ids.includes(id));
    for (const id of added) {
      const active = document.activeElement;
      invokers.current[id] = active instanceof HTMLElement ? active : null;
    }
    for (const id of removed) {
      const invoker = invokers.current[id] || null;
      delete invokers.current[id];
      // Restore only when focus was actually lost with the closing window,
      // never stealing it from a control the user has since moved to.
      const active = document.activeElement;
      const focusWasLost = !active || active === document.body;
      if (invoker && focusWasLost && document.contains(invoker)) invoker.focus();
    }
    openOrder.current = ids;
    if (added.length === 0) return;
    const newest = added[added.length - 1];
    const frameId = requestAnimationFrame(() => {
      const node = windowNodes.current[newest];
      if (node && !node.contains(document.activeElement)) node.focus();
    });
    return () => cancelAnimationFrame(frameId);
  }, [popups]);

  // New popups arrive on top; drop state for closed ones.
  useEffect(() => {
    setFrames((prev) => {
      const next: Record<string, FrameState> = {};
      for (const popup of popups) {
        if (prev[popup.id]) {
          next[popup.id] = prev[popup.id];
        } else {
          zCounter.current += 1;
          next[popup.id] = { windowState: 'normal', z: zCounter.current };
        }
      }
      return next;
    });
  }, [popups]);

  // Open-or-focus: raise and restore the requested window without adding a
  // duplicate. Used by the remote-session list and the launcher tiles.
  useEffect(() => {
    if (!focusRequest || !popups.some((popup) => popup.id === focusRequest.id)) return;
    setFrames((prev) => {
      zCounter.current += 1;
      return {
        ...prev,
        [focusRequest.id]: {
          ...prev[focusRequest.id],
          windowState: prev[focusRequest.id]?.windowState === 'minimized' ? 'normal' : (prev[focusRequest.id]?.windowState || 'normal'),
          z: zCounter.current,
        },
      };
    });
    // focusRequest.nonce is the trigger; the popup list is read at that moment.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [focusRequest?.nonce]);

  // Esc closes the topmost normal/maximized window.
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented || popups.length === 0) return;
      if (event.target instanceof Element && event.target.closest('input, textarea, select, [contenteditable="true"]')) return;
      const ordered = [...popups].sort(
        (a, b) => (frames[b.id]?.z || 0) - (frames[a.id]?.z || 0),
      );
      const top = ordered.find((popup) => frames[popup.id]?.windowState !== 'minimized');
      if (top) onClose(top.id);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [popups, frames, onClose]);

  const setState = useCallback((id: string, windowState: WindowState) => {
    if (windowState === 'minimized') {
      setFrames((prev) => ({
        ...prev,
        [id]: { ...prev[id], windowState, z: prev[id]?.z || 50 },
      }));
      return;
    }
    zCounter.current += 1;
    const z = zCounter.current;
    setFrames((prev) => ({ ...prev, [id]: { ...prev[id], windowState, z } }));
  }, []);

  const minimized = useMemo(
    () => popups.filter((popup) => frames[popup.id]?.windowState === 'minimized'),
    [popups, frames],
  );

  if (popups.length === 0) return null;

  return (
    <>
      {popups.map((popup, index) => {
        const frame = frames[popup.id] || { windowState: 'normal' as WindowState, z: 50 + index };
        const isMinimized = frame.windowState === 'minimized';
        const maximized = frame.windowState === 'maximized';
        const offsetX = (index % 6) * CASCADE_DX;
        const offsetY = (index % 6) * CASCADE_DY;
        const width = Math.min(popup.width || 640, viewport.width - 32);
        const height = Math.min(popup.height || 480, viewport.height - 32);
        const left = Math.max(16, Math.min(frame.x ?? (viewport.width - width) / 2 + offsetX, viewport.width - width - 16));
        const top = Math.max(16, Math.min(frame.y ?? viewport.height * .46 - height / 2 + offsetY, viewport.height - height - 16));
        return (
          <div
            key={popup.id}
            className="fixed inset-0 z-50 pointer-events-none"
            style={{ zIndex: 50 + frame.z, display: isMinimized ? 'none' : 'block' }}
            onMouseDown={() => bringToFront(popup.id)}
          >
            <div
              role="dialog"
              aria-modal="false"
              aria-label={popup.title}
              tabIndex={-1}
              ref={(node) => { windowNodes.current[popup.id] = node; }}
              onKeyDown={(event) => containTabWithinWindow(event)}
              className="pointer-events-auto absolute flex flex-col rounded-lg overflow-hidden bg-[var(--theme-surface)] border border-[var(--theme-border)] box-glow-strong font-mono outline-none"
              style={maximized
                ? { left: 12, right: 12, top: 12, bottom: 12 }
                : {
                    left,
                    top,
                    width: `${width}px`,
                    height: `${height}px`,
                    maxWidth: 'calc(100vw - 32px)',
                    maxHeight: 'calc(100vh - 32px)',
                  }}
            >
              {/* Titlebar */}
              <div
                onPointerDown={(event) => {
                  if (maximized || event.button !== 0 || (event.target as Element).closest('button')) return;
                  event.currentTarget.setPointerCapture(event.pointerId);
                  drag.current = { id: popup.id, x: event.clientX, y: event.clientY, left, top };
                  bringToFront(popup.id);
                }}
                onPointerMove={(event) => {
                  const d = drag.current;
                  if (!d || d.id !== popup.id) return;
                  const x = Math.max(16, Math.min(d.left + event.clientX - d.x, viewport.width - width - 16));
                  const y = Math.max(16, Math.min(d.top + event.clientY - d.y, viewport.height - height - 16));
                  setFrames(prev => ({ ...prev, [popup.id]: { ...prev[popup.id], x, y } }));
                }}
                onPointerUp={() => { drag.current = null; }}
                onPointerCancel={() => { drag.current = null; }}
                style={{ touchAction: 'none' }}
                className="flex items-center justify-between px-3 py-2 border-b border-[var(--theme-border)] bg-black/40 select-none shrink-0">
                <div className="flex items-center gap-2 min-w-0 text-xs font-bold tracking-wider text-[var(--theme-primary)]">
                  {popup.icon}
                  <span className="glow-primary truncate">{popup.title}</span>
                </div>
                <div className="flex items-center gap-1 shrink-0">
                  <button
                    onClick={() => setState(popup.id, 'minimized')}
                    title="Minimise"
                    aria-label="Minimize window"
                    className="h-6 px-1.5 rounded text-stone-400 hover:text-[var(--theme-primary)] hover:bg-[var(--theme-border)] transition-colors cursor-pointer text-[10px] leading-none font-bold flex items-center gap-1"
                  >
                    <span aria-hidden="true">—</span>
                    <span>Minimise</span>
                  </button>
                  <button
                    onClick={() => setState(popup.id, maximized ? 'normal' : 'maximized')}
                    title={maximized ? 'Restore' : 'Maximise'}
                    aria-label={maximized ? 'Restore window' : 'Maximize window'}
                    aria-pressed={maximized}
                    className="h-6 px-1.5 rounded text-stone-400 hover:text-[var(--theme-primary)] hover:bg-[var(--theme-border)] transition-colors cursor-pointer text-[10px] leading-none font-bold flex items-center gap-1"
                  >
                    <span aria-hidden="true">{maximized ? '❐' : '□'}</span>
                    <span>{maximized ? 'Restore' : 'Maximise'}</span>
                  </button>
                  <button
                    onClick={() => onClose(popup.id)}
                    title="Exit"
                    aria-label="Close window"
                    className="h-6 px-1.5 rounded text-stone-400 hover:text-rose-400 hover:bg-rose-950/40 transition-colors cursor-pointer text-[10px] leading-none font-bold flex items-center gap-1"
                  >
                    <span aria-hidden="true">×</span>
                    <span>Exit</span>
                  </button>
                </div>
              </div>
              {/* Content */}
              <div className="flex-1 overflow-y-auto text-xs">
                {popup.content}
              </div>
            </div>
          </div>
        );
      })}

      {/* Restore tray for minimized windows */}
      {minimized.length > 0 && (
        <div
          role="group"
          aria-label="Minimized windows"
          className="fixed bottom-3 left-1/2 -translate-x-1/2 z-[500] max-w-[calc(100vw-24px)] max-h-[30vh] overflow-auto flex flex-wrap items-center gap-1.5 px-2 py-1.5 rounded-lg bg-black/80 border border-[var(--theme-border)] box-glow font-mono"
        >
          {minimized.map((popup) => (
            <button
              key={popup.id}
              onClick={() => setState(popup.id, 'normal')}
              className="flex items-center gap-1.5 px-2.5 py-1 rounded text-[11px] text-stone-300 hover:text-[var(--theme-primary)] hover:bg-[var(--theme-border)] transition-colors cursor-pointer"
              title={`Restore ${popup.title}`}
            >
              <span className="w-1.5 h-1.5 rounded-full bg-[var(--theme-primary)] animate-soft-pulse" />
              {popup.icon}
              <span>{popup.title}</span>
            </button>
          ))}
        </div>
      )}
    </>
  );
};
