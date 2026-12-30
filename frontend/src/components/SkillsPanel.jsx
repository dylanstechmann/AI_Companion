import { apiFetch, readErrorDetail } from '../api.js';
import useDialogFocus from '../hooks/useDialogFocus.js';
import { useState, useEffect, useCallback, useRef } from 'react';
import { X, Plus, Trash2, Code, Package, RefreshCw, Loader } from 'lucide-react';

/**
 * SkillsPanel — Skill/plugin management UI.
 * List installed skills, create new ones, and delete them.
 */
export default function SkillsPanel({ isOpen, onClose }) {
  const [skills, setSkills] = useState([]);
  const [isLoading, setIsLoading] = useState(false);
  const [showCreate, setShowCreate] = useState(false);
  const [isCreating, setIsCreating] = useState(false);
  const [deletingName, setDeletingName] = useState(null);
  const [error, setError] = useState(null);

  // Create form state
  const [newName, setNewName] = useState('');
  const [newDesc, setNewDesc] = useState('');
  const [newCode, setNewCode] = useState('');
  const [newFunctions, setNewFunctions] = useState('');
  const panelRef = useRef(null);
  const newSkillBtnRef = useRef(null);
  const listHeadingRef = useRef(null);
  const deleteBtnRefs = useRef(new Map());
  const pendingFocusRef = useRef(null);
  const fetchAbortRef = useRef(null);
  const actionAbortRef = useRef(null);
  const mountedRef = useRef(true);

  useDialogFocus(panelRef, isOpen, onClose, { disableEscape: isCreating || deletingName !== null });

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      fetchAbortRef.current?.abort();
      actionAbortRef.current?.abort();
    };
  }, []);

  const fetchSkills = useCallback(async () => {
    fetchAbortRef.current?.abort();
    const controller = new AbortController();
    fetchAbortRef.current = controller;
    setIsLoading(true);
    setError(null);
    try {
      const res = await apiFetch('/api/skills', { signal: controller.signal });
      if (!mountedRef.current || fetchAbortRef.current !== controller || controller.signal.aborted) return;
      if (!res.ok) {
        setError(await readErrorDetail(res, 'Failed to fetch skills'));
        return;
      }
      const data = await res.json();
      if (!mountedRef.current || fetchAbortRef.current !== controller || controller.signal.aborted) return;
      setSkills(data.skills || []);
    } catch (err) {
      if (err.name !== 'AbortError' && mountedRef.current && fetchAbortRef.current === controller) {
        console.error('Failed to fetch skills:', err);
        setError(err.message || 'Failed to fetch skills.');
      }
    } finally {
      if (fetchAbortRef.current === controller) {
        fetchAbortRef.current = null;
        if (mountedRef.current) setIsLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    if (!isOpen) return undefined;
    fetchSkills();
    return () => {
      fetchAbortRef.current?.abort();
      actionAbortRef.current?.abort();
    };
  }, [isOpen, fetchSkills]);

  const handleCreate = useCallback(async () => {
    if (isCreating || deletingName !== null || !newName.trim() || !newCode.trim()) return;
    actionAbortRef.current?.abort();
    const controller = new AbortController();
    actionAbortRef.current = controller;
    setIsCreating(true);
    setError(null);
    try {
      let functionsSchema = [];
      if (newFunctions.trim()) {
        functionsSchema = JSON.parse(newFunctions);
      }

      const res = await apiFetch('/api/skills', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: newName.trim(),
          description: newDesc,
          code: newCode,
          functions: functionsSchema,
        }),
        signal: controller.signal,
      });
      if (controller.signal.aborted || !mountedRef.current) return;

      if (res.ok) {
        setNewName('');
        setNewDesc('');
        setNewCode('');
        setNewFunctions('');
        setShowCreate(false);
        pendingFocusRef.current = { newSkill: true };
        await fetchSkills();
      } else {
        setError(await readErrorDetail(res, 'Failed to create skill'));
      }
    } catch (err) {
      if (err.name !== 'AbortError' && mountedRef.current) {
        setError(err.message || 'Failed to create skill.');
      }
    } finally {
      if (actionAbortRef.current === controller) {
        actionAbortRef.current = null;
      }
      if (mountedRef.current) setIsCreating(false);
    }
  }, [isCreating, deletingName, newName, newDesc, newCode, newFunctions, fetchSkills]);

  const handleDelete = useCallback(async (skillName) => {
    if (deletingName !== null || isCreating) return;
    if (!window.confirm(`Delete skill "${skillName}"?`)) return;
    const removedIdx = skills.findIndex((s) => s.name === skillName);
    const nextSkill = skills[removedIdx + 1] || skills[removedIdx - 1] || null;
    actionAbortRef.current?.abort();
    const controller = new AbortController();
    actionAbortRef.current = controller;
    setDeletingName(skillName);
    setError(null);
    try {
      const res = await apiFetch(`/api/skills/${encodeURIComponent(skillName)}`, {
        method: 'DELETE',
        signal: controller.signal,
      });
      if (controller.signal.aborted || !mountedRef.current) return;
      if (res.ok) {
        pendingFocusRef.current = nextSkill ? { skillName: nextSkill.name } : { heading: true };
        setSkills((prev) => prev.filter((s) => s.name !== skillName));
        await fetchSkills();
      } else {
        setError(await readErrorDetail(res, 'Failed to delete skill'));
      }
    } catch (err) {
      if (err.name !== 'AbortError' && mountedRef.current) {
        console.error('Delete failed:', err);
        setError(err.message || 'Failed to delete skill.');
      }
    } finally {
      if (actionAbortRef.current === controller) {
        actionAbortRef.current = null;
      }
      if (mountedRef.current) setDeletingName(null);
    }
  }, [deletingName, isCreating, skills, fetchSkills]);

  useEffect(() => {
    if (!isOpen || deletingName !== null || isCreating || !pendingFocusRef.current) return;
    const target = pendingFocusRef.current;
    pendingFocusRef.current = null;
    if (target.newSkill) {
      newSkillBtnRef.current?.focus();
      return;
    }
    const btn = target.skillName ? deleteBtnRefs.current.get(target.skillName) : null;
    if (btn && !btn.disabled && typeof btn.focus === 'function') {
      btn.focus();
    } else {
      listHeadingRef.current?.focus();
    }
  }, [isOpen, deletingName, isCreating, skills]);

  if (!isOpen) return null;

  return (
    <div
      ref={panelRef}
      tabIndex={-1}
      className="skills-panel animate-slide-in-right"
      role="dialog"
      aria-modal="true"
      aria-labelledby="skills-panel-title"
    >
      <div className="skills-panel-header">
        <h2 id="skills-panel-title" className="settings-title">Skills</h2>
        <div className="skills-header-actions">
          <button
            type="button"
            className="icon-btn"
            onClick={fetchSkills}
            disabled={isLoading}
            title="Refresh"
            aria-label="Refresh skills"
          >
            <RefreshCw size={16} className={isLoading ? 'spin' : ''} />
          </button>
          <button
            ref={newSkillBtnRef}
            type="button"
            className="icon-btn"
            onClick={() => setShowCreate(!showCreate)}
            aria-expanded={showCreate}
            title="New skill"
            aria-label="New skill"
          >
            <Plus size={20} />
          </button>
          <button
            type="button"
            className="icon-btn"
            onClick={onClose}
            disabled={isCreating || deletingName !== null}
            title="Close"
            aria-label="Close Skills"
          >
            <X size={20} />
          </button>
        </div>
      </div>

      {error && (
        <div className="error-banner" role="alert">
          <span>{error}</span>
          <button
            type="button"
            className="error-banner-close"
            onClick={() => setError(null)}
            aria-label="Dismiss error"
          >
            <X size={16} />
          </button>
        </div>
      )}

      <div className="settings-body scrollbar-custom">

        {showCreate && (
          <section className="settings-section">
            <h3 className="settings-section-title">
              <Code size={14} /> Create New Skill
            </h3>
            <div className="skill-create-form">
              <div className="settings-field">
                <label htmlFor="skill-name-input" className="settings-field-label">Name</label>
                <input
                  id="skill-name-input"
                  className="settings-input"
                  type="text"
                  placeholder="my_skill"
                  value={newName}
                  onChange={(e) => setNewName(e.target.value)}
                />
              </div>
              <div className="settings-field">
                <label htmlFor="skill-desc-input" className="settings-field-label">Description</label>
                <input
                  id="skill-desc-input"
                  className="settings-input"
                  type="text"
                  placeholder="What this skill does"
                  value={newDesc}
                  onChange={(e) => setNewDesc(e.target.value)}
                />
              </div>
              <div className="settings-field">
                <label htmlFor="skill-code-input" className="settings-field-label">Handler Code (Python)</label>
                <textarea
                  id="skill-code-input"
                  className="settings-textarea"
                  style={{ fontFamily: 'monospace', fontSize: '0.75rem', minHeight: '200px' }}
                  placeholder={'async def my_function(arg1: str) -> dict:\n    return {"result": arg1}'}
                  value={newCode}
                  onChange={(e) => setNewCode(e.target.value)}
                />
              </div>
              <div className="settings-field">
                <label htmlFor="skill-functions-input" className="settings-field-label">Functions Schema (JSON)</label>
                <textarea
                  id="skill-functions-input"
                  className="settings-textarea"
                  style={{ fontFamily: 'monospace', fontSize: '0.75rem', minHeight: '120px' }}
                  placeholder={'[\n  {\n    "name": "my_function",\n    "description": "Does something",\n    "parameters": {"type": "object", "properties": {"arg1": {"type": "string"}}, "required": ["arg1"]}\n  }\n]'}
                  value={newFunctions}
                  onChange={(e) => setNewFunctions(e.target.value)}
                />
              </div>
              <button
                type="button"
                className="settings-save-btn"
                onClick={handleCreate}
                disabled={isCreating || deletingName !== null || !newName.trim() || !newCode.trim()}
              >
                {isCreating ? <Loader size={16} className="spin" /> : <Package size={16} />}
                Create Skill
              </button>
            </div>
          </section>
        )}

        <section className="settings-section">
          <h3 ref={listHeadingRef} tabIndex={-1} className="settings-section-title">
            Installed Skills ({skills.length})
          </h3>

          {isLoading && <p className="settings-hint" role="status" aria-live="polite">Loading skills...</p>}

          {!isLoading && !error && skills.length === 0 && (
            <p className="settings-hint">
              No skills installed. Click + to create one.
            </p>
          )}

          {skills.map((skill) => (
            <div key={skill.name} className="skill-card">
              <div className="skill-card-info">
                <div className="skill-card-name">{skill.name}</div>
                <div className="skill-card-desc">{skill.description || 'No description'}</div>
                {skill.functions && (
                  <div className="skill-card-funcs">
                    {skill.functions.map((f) => (
                      <span key={f.name} className="skill-func-badge">{f.name}</span>
                    ))}
                  </div>
                )}
              </div>
              <div className="skill-card-actions">
                <button
                  ref={(el) => {
                    if (el) deleteBtnRefs.current.set(skill.name, el);
                    else deleteBtnRefs.current.delete(skill.name);
                  }}
                  type="button"
                  className="skill-delete-btn"
                  onClick={() => handleDelete(skill.name)}
                  disabled={deletingName !== null || isCreating}
                  title={`Delete ${skill.name}`}
                  aria-label={deletingName === skill.name ? `Deleting ${skill.name}…` : `Delete ${skill.name}`}
                >
                  {deletingName === skill.name ? (
                    <Loader size={14} className="spin" aria-hidden="true" />
                  ) : (
                    <Trash2 size={14} aria-hidden="true" />
                  )}
                </button>
              </div>
            </div>
          ))}
        </section>
      </div>
    </div>
  );
}
