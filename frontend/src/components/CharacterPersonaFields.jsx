import { ChevronDown, ChevronUp } from 'lucide-react';
import { CLOUD_VOICES } from '../utils/voiceSettings.js';
import { composeDescribedBy, validateStarterPromptsInput } from '../utils/companion.js';

/**
 * Shared collapsible persona fields (Voice Override, Model Override, Opening Greeting,
 * and Quick-Action Prompts) reused by CreateCharacterModal and SettingsPanel.
 */
export default function CharacterPersonaFields({
  idPrefix,
  toggleLabel,
  isOpen,
  onToggle,
  voiceId,
  onVoiceIdChange,
  modelOverride,
  onModelOverrideChange,
  greeting,
  onGreetingChange,
  starterPromptsText,
  onStarterPromptsChange,
  browserVoices = [],
  disabled = false,
}) {
  const fieldsId = `${idPrefix}-persona-fields`;
  const datalistId = `${idPrefix}-voice-options`;
  const starterPromptsHelpId = `${idPrefix}-starter-prompts-help`;
  const starterPromptsErrorId = `${idPrefix}-starter-prompts-error`;
  const starterPromptValidation = validateStarterPromptsInput(starterPromptsText);

  return (
    <div className="settings-persona-section">
      <button
        type="button"
        className="settings-persona-toggle"
        aria-expanded={isOpen}
        aria-controls={fieldsId}
        onClick={onToggle}
        disabled={disabled}
      >
        <span>{toggleLabel}</span>
        {isOpen ? (
          <ChevronUp size={16} aria-hidden="true" />
        ) : (
          <ChevronDown size={16} aria-hidden="true" />
        )}
      </button>

      <div id={fieldsId} className="settings-persona-fields" hidden={!isOpen}>
        <div className="settings-field">
          <label htmlFor={`${idPrefix}-voice`} className="settings-field-label">
            Voice Override
          </label>
          <input
            id={`${idPrefix}-voice`}
            type="text"
            list={datalistId}
            className="settings-input"
            placeholder="Blank uses global TTS voice (e.g. nova)"
            value={voiceId || ''}
            onChange={(e) => onVoiceIdChange(e.target.value)}
            disabled={disabled}
            maxLength={128}
          />
          <datalist id={datalistId}>
            {CLOUD_VOICES.map((v) => (
              <option key={v.value} value={v.value}>
                {v.label}
              </option>
            ))}
            {browserVoices.map((v) => (
              <option key={v.voiceURI} value={v.voiceURI}>
                {v.name} ({v.lang})
              </option>
            ))}
          </datalist>
          <p className="settings-hint">
            For this character only. A browser voice always plays in the browser; a cloud voice such as nova needs cloud TTS.
          </p>
        </div>

        <div className="settings-field">
          <label htmlFor={`${idPrefix}-model`} className="settings-field-label">
            Model Override
          </label>
          <input
            id={`${idPrefix}-model`}
            type="text"
            className="settings-input"
            placeholder="e.g. ~x-ai/grok-latest (blank = server default)"
            value={modelOverride || ''}
            onChange={(e) => onModelOverrideChange(e.target.value)}
            disabled={disabled}
            maxLength={128}
          />
          <p className="settings-hint">
            An ID from openrouter.ai/models. Models without tool support can chat but not search the web or make PDFs.
          </p>
        </div>

        <div className="settings-field">
          <label htmlFor={`${idPrefix}-greeting`} className="settings-field-label">
            Opening Greeting
          </label>
          <textarea
            id={`${idPrefix}-greeting`}
            className="settings-textarea scrollbar-custom"
            style={{ height: '72px' }}
            placeholder="Displayed when starting a fresh conversation..."
            value={greeting || ''}
            onChange={(e) => onGreetingChange(e.target.value)}
            disabled={disabled}
            maxLength={1000}
          />
        </div>

        <div className="settings-field">
          <label htmlFor={`${idPrefix}-starters`} className="settings-field-label">
            Quick-Action Prompts
          </label>
          <textarea
            id={`${idPrefix}-starters`}
            className="settings-textarea scrollbar-custom"
            style={{ height: '80px' }}
            placeholder="One prompt per line (up to 6)"
            value={starterPromptsText}
            onChange={(e) => onStarterPromptsChange(e.target.value)}
            disabled={disabled}
            aria-invalid={Boolean(starterPromptValidation.error)}
            aria-describedby={composeDescribedBy(
              starterPromptsHelpId,
              starterPromptValidation.error && starterPromptsErrorId
            )}
          />
          <p id={starterPromptsHelpId} className="settings-hint">
            Shown as one-click chips in chat (up to 6 lines, 120 characters each).
          </p>
          {starterPromptValidation.error && (
            <p id={starterPromptsErrorId} role="alert" style={{ fontSize: '11px', color: 'var(--danger-text)' }}>
              {starterPromptValidation.error}
            </p>
          )}
        </div>
      </div>
    </div>
  );
}
