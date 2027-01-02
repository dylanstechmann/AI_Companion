import { apiFetch } from '../api.js';
import { useEffect, useRef, useState } from 'react';
import { Menu, Settings, Cpu, Bot, FileSearch, Puzzle, Globe, Bitcoin } from 'lucide-react';

export default function StatusBar({
  character,
  health,
  onHealthUpdate,
  sidebarOpen = false,
  onToggleSidebar,
  onOpenSettings,
  onOpenAgents,
  agentsRunning = false,
  onOpenResearch,
  onOpenSkills,
  onOpenBrowser,
  onOpenPayments,
  user,
  onLogout,
}) {
  const [isOnline, setIsOnline] = useState(null);
  const prevOnlineRef = useRef(null);

  // Visibility-aware health polling with abort on unmount
  useEffect(() => {
    let mounted = true;
    let activeController = null;

    const checkHealth = async () => {
      if (!mounted || document.hidden) return;
      if (activeController) activeController.abort();
      const controller = new AbortController();
      activeController = controller;

      try {
        const res = await apiFetch('/api/health', { signal: controller.signal });
        if (!mounted || controller.signal.aborted) return;
        const requestId = res.headers?.get?.('x-request-id') || '';
        if (res.ok) {
          const data = await res.json();
          onHealthUpdate(data);
          prevOnlineRef.current = true;
          setIsOnline(true);
        } else {
          let detail = '';
          try {
            const payload = await res.json();
            if (payload && typeof payload === 'object') {
              detail = ` db=${payload.database_status || '?'} chroma=${payload.chromadb_status || '?'}`;
            }
          } catch {
            // Non-JSON 5xx gateway error
          }
          if (prevOnlineRef.current !== false) {
            console.warn(
              `Health check degraded (HTTP ${res.status}${detail}${requestId ? ` request_id=${requestId}` : ''})`
            );
          }
          prevOnlineRef.current = false;
          setIsOnline(false);
          onHealthUpdate(null);
        }
      } catch (err) {
        if (err.name === 'AbortError' || !mounted) return;
        if (prevOnlineRef.current !== false) {
          console.warn(`Health check failed (network error): ${err.message || err}`);
        }
        prevOnlineRef.current = false;
        setIsOnline(false);
        onHealthUpdate(null);
      } finally {
        if (activeController === controller) activeController = null;
      }
    };

    const handleVisibilityChange = () => {
      if (!document.hidden) {
        checkHealth();
      }
    };

    checkHealth();
    const interval = setInterval(() => {
      if (!document.hidden) checkHealth();
    }, 30000);
    document.addEventListener('visibilitychange', handleVisibilityChange);

    return () => {
      mounted = false;
      clearInterval(interval);
      document.removeEventListener('visibilitychange', handleVisibilityChange);
      if (activeController) activeController.abort();
    };
  }, [onHealthUpdate]);

  const gpuStatus = health?.gpu_available ? 'GPU' : health ? 'CPU' : null;

  return (
    <div className="status-bar">
      <div className="status-bar-left">
        <button
          type="button"
          className="hamburger-btn"
          onClick={onToggleSidebar}
          aria-label="Toggle sidebar"
          aria-expanded={sidebarOpen}
          aria-controls="app-sidebar"
        >
          <Menu size={20} />
        </button>

        <div className="status-item" role="status" aria-live="polite">
          <span
            className={`status-dot ${
              isOnline === true
                ? 'status-dot-online'
                : isOnline === false
                  ? 'status-dot-offline'
                  : 'status-dot-pending'
            }`}
            aria-hidden="true"
          />
          {isOnline === null ? 'Checking…' : isOnline ? 'Connected' : 'Offline'}
        </div>

        {gpuStatus && (
          <div className="status-item">
            <Cpu size={14} />
            {gpuStatus}
          </div>
        )}
      </div>

      <div className="status-bar-right">
        {character && (
          <span className="status-character-name">{character.name}</span>
        )}

        {user && (
          <button
            type="button"
            className="status-signout-btn"
            onClick={onLogout}
            title="Sign out"
          >
            Sign out
          </button>
        )}

        {onOpenAgents && (
          <button
            type="button"
            className={`btn-icon-sm btn-ghost${agentsRunning ? ' status-bar-btn-active' : ''}`}
            onClick={onOpenAgents}
            aria-label={agentsRunning ? 'Agents (running)' : 'Agents'}
            title={agentsRunning ? 'Agent Orchestrator (running in background)' : 'Agent Orchestrator'}
          >
            <Bot size={18} aria-hidden="true" />
            {agentsRunning && <span className="status-bar-activity-dot" aria-hidden="true" />}
          </button>
        )}

        {onOpenResearch && (
          <button
            type="button"
            className="btn-icon-sm btn-ghost"
            onClick={onOpenResearch}
            aria-label="Research"
            title="Deep Research"
          >
            <FileSearch size={18} />
          </button>
        )}

        {onOpenSkills && (
          <button
            type="button"
            className="btn-icon-sm btn-ghost"
            onClick={onOpenSkills}
            aria-label="Skills"
            title="Skills"
          >
            <Puzzle size={18} />
          </button>
        )}

        {onOpenBrowser && (
          <button
            type="button"
            className="btn-icon-sm btn-ghost"
            onClick={onOpenBrowser}
            aria-label="Browser"
            title="Browser Control"
          >
            <Globe size={18} />
          </button>
        )}

        {onOpenPayments && (
          <button
            type="button"
            className="btn-icon-sm btn-ghost"
            onClick={onOpenPayments}
            aria-label="Payments"
            title="Credits & Payments"
          >
            <Bitcoin size={18} />
          </button>
        )}

        <button
          type="button"
          className="btn-icon-sm btn-ghost"
          onClick={onOpenSettings}
          aria-label="Settings"
          title="Settings"
        >
          <Settings size={18} />
        </button>
      </div>
    </div>
  );
}
