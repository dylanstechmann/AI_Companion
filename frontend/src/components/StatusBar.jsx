import { useEffect, useRef, useState } from 'react';
import { Menu, Settings, Cpu, Bot, FileSearch, Puzzle, Globe, Bitcoin } from 'lucide-react';
import {
  INITIAL_HEALTH_SNAPSHOT,
  getStatusTransitionAnnouncement,
} from '../utils/healthStatus.js';

export default function StatusBar({
  character,
  health,
  healthSnapshot = INITIAL_HEALTH_SNAPSHOT,
  sidebarOpen = false,
  onToggleSidebar,
  onOpenSettings,
  onOpenSystemHealth,
  onOpenAgents,
  agentsRunning = false,
  onOpenResearch,
  onOpenSkills,
  onOpenBrowser,
  onOpenPayments,
  user,
  onLogout,
}) {
  const [statusAnnouncement, setStatusAnnouncement] = useState('');
  const prevSnapshotRef = useRef(healthSnapshot);

  useEffect(() => {
    const announcement = getStatusTransitionAnnouncement(prevSnapshotRef.current, healthSnapshot);
    prevSnapshotRef.current = healthSnapshot;
    if (announcement) {
      setStatusAnnouncement(announcement);
    }
  }, [healthSnapshot]);

  const gpuAvailable =
    healthSnapshot.gpuAvailable !== null ? healthSnapshot.gpuAvailable : health?.gpu_available;
  const gpuStatus =
    gpuAvailable === true ? 'GPU' : gpuAvailable === false ? 'CPU' : null;
  const handleOpenHealth = onOpenSystemHealth || onOpenSettings;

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

        <span className="sr-only" role="status" aria-live="polite">
          {statusAnnouncement}
        </span>

        <button
          type="button"
          className={`status-item status-item-btn status-item-${healthSnapshot.severity}`}
          onClick={handleOpenHealth}
          aria-label={healthSnapshot.ariaLabel}
          title={healthSnapshot.summary}
        >
          <span
            className={`status-dot status-dot-${healthSnapshot.severity}`}
            aria-hidden="true"
          />
          <span>{healthSnapshot.statusLabel}</span>
        </button>

        {gpuStatus && (
          <div className="status-item">
            <Cpu size={14} aria-hidden="true" />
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
