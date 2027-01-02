import { apiFetch, getSession, setSession, subscribeSession, readErrorDetail } from './api.js';
import { useState, useEffect, useCallback, useRef } from 'react';
import useHealthStatus from './hooks/useHealthStatus.js';
import { loadStageMode, saveStageMode } from './utils/stage.js';
import { clearPendingPayment } from './utils/paymentSession.js';
import { X } from 'lucide-react';
import Sidebar from './components/Sidebar.jsx';
import ChatArea from './components/ChatArea.jsx';
import SettingsPanel from './components/SettingsPanel.jsx';
import StatusBar from './components/StatusBar.jsx';
import ErrorBoundary from './components/ErrorBoundary.jsx';
import AgentPanel from './components/AgentPanel.jsx';
import ResearchPanel from './components/ResearchPanel.jsx';
import SkillsPanel from './components/SkillsPanel.jsx';
import BrowserView from './components/BrowserView.jsx';
import LoginPage from './components/LoginPage.jsx';
import PaymentModal from './components/PaymentModal.jsx';
import CreateCharacterModal from './components/CreateCharacterModal.jsx';

export default function App() {
  const launchRef = useRef(null);
  if (launchRef.current === null) {
    const params = new URLSearchParams(window.location.search);
    const openCharacters = params.get('tab') === 'characters';
    const focusVoice = !openCharacters && params.get('mode') === 'voice';
    launchRef.current = {
      openCharacters,
      focusVoice,
      hadShortcutParams: params.has('tab') || params.has('mode'),
    };
  }
  const { openCharacters, focusVoice, hadShortcutParams } = launchRef.current;

  const [characters, setCharacters] = useState([]);
  const [selectedCharacterId, setSelectedCharacterId] = useState(null);
  const [charactersError, setCharactersError] = useState(null);
  const [avatarNotice, setAvatarNotice] = useState(null);
  const [showSettings, setShowSettings] = useState(false);
  const [settingsInitialSection, setSettingsInitialSection] = useState(null);
  const [showAgents, setShowAgents] = useState(false);
  const [agentsRunning, setAgentsRunning] = useState(false);
  const [showResearch, setShowResearch] = useState(false);
  const [showSkills, setShowSkills] = useState(false);
  const [showBrowser, setShowBrowser] = useState(false);
  const [showPayment, setShowPayment] = useState(false);
  const [showCreateModal, setShowCreateModal] = useState(false);
  const [sidebarOpen, setSidebarOpen] = useState(openCharacters);
  // Stage Mode hides the sidebar, so the Characters shortcut starts in the normal view.
  const [stageMode, setStageMode] = useState(() => !openCharacters && loadStageMode());
  const [isLoadingCharacters, setIsLoadingCharacters] = useState(true);

  const [session, setAuthState] = useState(getSession);
  const user = session?.user || null;

  const {
    health,
    healthSnapshot,
    isRefreshing: isRefreshingHealth,
    refreshHealth,
  } = useHealthStatus({ enabled: Boolean(user) });

  // Clean one-shot PWA shortcut query parameters from URL without reloading
  useEffect(() => {
    if (hadShortcutParams && window.history?.replaceState) {
      const cleanUrl = `${window.location.pathname}${window.location.hash}`;
      window.history.replaceState({}, '', cleanUrl);
    }
  }, [hadShortcutParams]);

  useEffect(() => subscribeSession(setAuthState), []);

  // Validate a restored tab session; apiFetch refreshes expired access tokens.
  useEffect(() => {
    if (getSession()) apiFetch('/api/auth/me').catch(() => {});
  }, []);

  const handleAuthSuccess = useCallback((userData, tokens) => {
    setSession({ ...tokens, user: userData });
  }, []);

  const handleLogout = useCallback(() => {
    clearPendingPayment();
    setSession(null);
    setCharacters([]);
    setSelectedCharacterId(null);
    setCharactersError(null);
    setAvatarNotice(null);
    setShowSettings(false);
    setSettingsInitialSection(null);
    setShowAgents(false);
    setAgentsRunning(false);
    setShowResearch(false);
    setShowSkills(false);
    setShowBrowser(false);
    setShowPayment(false);
    setShowCreateModal(false);
  }, []);

  const fetchCharacters = useCallback(async () => {
    setIsLoadingCharacters(true);
    setCharactersError(null);
    try {
      const res = await apiFetch('/api/characters');
      if (!res.ok) {
        const detail = await readErrorDetail(res, 'Could not load characters');
        setCharactersError(detail);
        return;
      }
      const data = await res.json();
      const list = Array.isArray(data) ? data : data.characters || [];
      setCharacters(list);
      if (list.length > 0) {
        setSelectedCharacterId((current) => current ?? list[0].id);
      }
    } catch (err) {
      console.warn('Could not fetch characters:', err.message);
      setCharactersError(err.message || 'Could not load characters. Check your connection.');
    } finally {
      setIsLoadingCharacters(false);
    }
  }, []);

  useEffect(() => {
    if (user) fetchCharacters();
    else {
      setCharacters([]);
      setSelectedCharacterId(null);
      setCharactersError(null);
    }
  }, [user?.id, fetchCharacters]);

  const selectedCharacter = characters.find((c) => c.id === selectedCharacterId) || null;

  const closeAllPanels = useCallback(() => {
    setSidebarOpen(false);
    setShowSettings(false);
    setSettingsInitialSection(null);
    setShowAgents(false);
    setShowResearch(false);
    setShowSkills(false);
    setShowBrowser(false);
    setShowPayment(false);
    setShowCreateModal(false);
  }, []);

  const openSettings = useCallback(() => {
    closeAllPanels();
    setSettingsInitialSection(null);
    setShowSettings(true);
  }, [closeAllPanels]);

  const openSystemHealth = useCallback(() => {
    closeAllPanels();
    setSettingsInitialSection('health');
    setShowSettings(true);
  }, [closeAllPanels]);

  const handleStageModeChange = useCallback((enabled) => {
    setStageMode(enabled);
    saveStageMode(enabled);
    if (enabled) setSidebarOpen(false);
  }, []);

  const closeSidebar = useCallback(() => setSidebarOpen(false), []);
  const closeSettings = useCallback(() => {
    setShowSettings(false);
    setSettingsInitialSection(null);
  }, []);
  const closeAgents = useCallback(() => setShowAgents(false), []);
  const closeResearch = useCallback(() => setShowResearch(false), []);
  const closeSkills = useCallback(() => setShowSkills(false), []);
  const closeBrowser = useCallback(() => setShowBrowser(false), []);
  const closePayment = useCallback(() => setShowPayment(false), []);
  const closeCreateModal = useCallback(() => setShowCreateModal(false), []);

  const handleSelectCharacter = useCallback((id) => {
    setSelectedCharacterId(id);
    setSidebarOpen(false);
  }, []);

  const handleCreateCharacter = useCallback(() => {
    closeAllPanels();
    setShowCreateModal(true);
  }, [closeAllPanels]);

  const handleConfirmCreateCharacter = useCallback(async (charData, generateImmediately) => {
    setAvatarNotice(null);
    const res = await apiFetch('/api/characters', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(charData),
    });
    if (!res.ok) {
      const detail = await readErrorDetail(res, 'Could not create character.');
      throw new Error(detail);
    }
    let created = await res.json();

    if (generateImmediately && charData.appearance_description) {
      try {
        const genRes = await apiFetch(`/api/characters/${created.id}/generate-avatar`, {
          method: 'POST',
        });
        if (genRes.ok) {
          const genData = await genRes.json();
          created = { ...created, avatar_url: genData.avatar_url };
        } else {
          const detail = await readErrorDetail(genRes, 'Avatar generation failed');
          setAvatarNotice(`Character created, but avatar generation failed: ${detail}`);
        }
      } catch (err) {
        console.warn('Avatar generation error:', err);
        setAvatarNotice('Character created, but avatar generation failed due to a network error.');
      }
    }

    setCharacters((prev) => [...prev, created]);
    setSelectedCharacterId(created.id);
    setShowCreateModal(false);
    setSidebarOpen(false);
  }, []);

  const handleUpdateCharacter = useCallback((updatedChar) => {
    setCharacters((prev) => prev.map((c) => (c.id === updatedChar.id ? updatedChar : c)));
  }, []);

  const handleRelationshipUpdate = useCallback((characterId, affection) => {
    setCharacters((prev) =>
      prev.map((c) =>
        c.id === characterId
          ? {
              ...c,
              relationship: {
                ...(c.relationship || {}),
                affection_score: affection.affection_score,
                affection_level: affection.affection_level,
                affection_label: affection.affection_label,
                next_level_score: affection.next_level_score,
                streak_days: affection.streak_days,
                interaction_count: affection.interaction_count,
                level_perk: affection.level_perk,
              },
            }
          : c
      )
    );
  }, []);

  if (!user) {
    return (
      <ErrorBoundary>
        <LoginPage onAuthSuccess={handleAuthSuccess} />
      </ErrorBoundary>
    );
  }

  return (
    <ErrorBoundary>
      <div className={`sidebar-overlay ${sidebarOpen ? 'visible' : ''}`} onClick={closeSidebar} />

      <div className={`app-layout ${stageMode ? 'app-layout-stage' : ''}`}>
        <Sidebar
          characters={characters}
          selectedCharacterId={selectedCharacterId}
          onSelect={handleSelectCharacter}
          onCreate={handleCreateCharacter}
          onClose={closeSidebar}
          isOpen={sidebarOpen}
          focusOnOpen={openCharacters && sidebarOpen}
          isLoading={isLoadingCharacters}
          hasLoadError={Boolean(charactersError)}
        />

        <main className="app-main">
          <StatusBar
            character={selectedCharacter}
            health={health}
            healthSnapshot={healthSnapshot}
            sidebarOpen={sidebarOpen}
            onToggleSidebar={() => setSidebarOpen((prev) => !prev)}
            onOpenSettings={openSettings}
            onOpenSystemHealth={openSystemHealth}
            onOpenAgents={() => { closeAllPanels(); setShowAgents(true); }}
            agentsRunning={agentsRunning && !showAgents}
            onOpenResearch={() => { closeAllPanels(); setShowResearch(true); }}
            onOpenSkills={() => { closeAllPanels(); setShowSkills(true); }}
            onOpenBrowser={() => { closeAllPanels(); setShowBrowser(true); }}
            onOpenPayments={() => { closeAllPanels(); setShowPayment(true); }}
            user={user}
            onLogout={handleLogout}
          />

          {charactersError && (
            <div className="error-banner" role="alert">
              <span>{charactersError}</span>
              <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
                <button type="button" className="btn btn-primary" onClick={fetchCharacters}>
                  Retry
                </button>
                <button
                  type="button"
                  className="error-banner-close"
                  onClick={() => setCharactersError(null)}
                  aria-label="Dismiss error"
                  title="Dismiss"
                >
                  <X size={16} />
                </button>
              </div>
            </div>
          )}

          {avatarNotice && (
            <div className="error-banner" role="status">
              <span>{avatarNotice}</span>
              <button
                type="button"
                className="error-banner-close"
                onClick={() => setAvatarNotice(null)}
                aria-label="Dismiss notice"
                title="Dismiss"
              >
                <X size={16} />
              </button>
            </div>
          )}

          <ChatArea
            character={selectedCharacter}
            characterId={selectedCharacterId}
            focusVoice={focusVoice}
            isLoadingCharacters={isLoadingCharacters}
            hasCharactersError={Boolean(charactersError)}
            onRelationshipUpdate={handleRelationshipUpdate}
            stageMode={stageMode}
            onStageModeChange={handleStageModeChange}
            onOpenSettings={openSettings}
          />
        </main>
      </div>

      {showSettings && (
        <SettingsPanel
          character={selectedCharacter}
          health={health}
          healthSnapshot={healthSnapshot}
          isRefreshingHealth={isRefreshingHealth}
          onRefreshHealth={refreshHealth}
          initialSection={settingsInitialSection}
          onClose={closeSettings}
          onUpdateCharacter={handleUpdateCharacter}
        />
      )}
      <AgentPanel
        key={user?.id}
        isOpen={showAgents}
        onClose={closeAgents}
        onRunningChange={setAgentsRunning}
      />
      {showResearch && <ResearchPanel onClose={closeResearch} />}
      {showSkills && <SkillsPanel isOpen={showSkills} onClose={closeSkills} />}
      {showBrowser && <BrowserView isOpen={showBrowser} onClose={closeBrowser} />}
      {showPayment && <PaymentModal key={user?.id} onClose={closePayment} userId={user?.id} />}
      {showCreateModal && (
        <CreateCharacterModal
          onClose={closeCreateModal}
          onCreate={handleConfirmCreateCharacter}
        />
      )}
    </ErrorBoundary>
  );
}
