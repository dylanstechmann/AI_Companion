import { useState } from 'react';
import { ChevronDown, ChevronUp, Flame, Heart } from 'lucide-react';
import {
  AFFECTION_LEVELS,
  normalizeRelationship,
  pointsToNextLevel,
} from '../utils/companion.js';

export default function CompanionMeter({ character, recentUpdate = null }) {
  const [showDetails, setShowDetails] = useState(false);

  if (!character?.companion_mode) return null;

  const rel = normalizeRelationship(character.relationship);
  const remaining = pointsToNextLevel(rel);
  const nextTier = AFFECTION_LEVELS.find((tier) => tier.level === rel.affection_level + 1) || null;
  const activeDelta =
    recentUpdate && recentUpdate.characterId === character.id ? recentUpdate : null;
  const detailsId = `companion-tier-details-${character.id}`;

  return (
    <section className="companion-meter" aria-label="Companion relationship">
      <div className="companion-meter-row">
        <div className="companion-meter-primary">
          <div className="companion-hearts" aria-hidden="true">
            {AFFECTION_LEVELS.map((tier) => {
              const filled = tier.level <= rel.affection_level;
              return (
                <Heart
                  key={tier.level}
                  size={15}
                  className={`companion-heart ${filled ? 'filled' : ''} ${
                    activeDelta?.leveledUp && tier.level === rel.affection_level ? 'pulse' : ''
                  }`}
                />
              );
            })}
          </div>

          <span className="companion-level-label">
            Lv. {rel.affection_level} · {rel.affection_label}
          </span>

          {rel.streak_days >= 2 && (
            <span className="companion-streak-pill" title={`${rel.streak_days}-day conversation streak`}>
              <Flame size={12} aria-hidden="true" />
              <span aria-hidden="true">{rel.streak_days}d</span>
              <span className="sr-only">{rel.streak_days}-day conversation streak</span>
            </span>
          )}

          {activeDelta && (activeDelta.delta !== 0 || activeDelta.leveledUp) && (
            <span
              key={activeDelta.key}
              className={`companion-delta-pill ${
                activeDelta.delta < 0 ? 'negative' : 'positive'
              }`}
              role="status"
            >
              {activeDelta.leveledUp ? (
                <>
                  <span className="sr-only">Affection </span>Level {rel.affection_level}!
                </>
              ) : (
                <>
                  <span className="sr-only">Affection </span>
                  {activeDelta.delta > 0 ? `+${activeDelta.delta}` : `${activeDelta.delta}`}
                </>
              )}
            </span>
          )}
        </div>

        <div className="companion-meter-right">
          <div className="companion-progress-wrap">
            <div
              className="companion-progress-track"
              role="progressbar"
              aria-label="Affection progress"
              aria-valuenow={rel.affection_score}
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuetext={`Level ${rel.affection_level} ${rel.affection_label}, ${rel.affection_score} out of 100`}
            >
              <div
                className="companion-progress-fill"
                style={{ width: `${rel.affection_score}%` }}
              />
            </div>
            <span className="companion-score-text">{rel.affection_score}/100</span>
          </div>

          <button
            type="button"
            className="companion-details-btn"
            onClick={() => setShowDetails((open) => !open)}
            aria-expanded={showDetails}
            aria-controls={detailsId}
            aria-label={showDetails ? 'Hide companion levels' : 'Show companion levels'}
            title={showDetails ? 'Hide levels' : 'View levels'}
          >
            <span>Levels</span>
            {showDetails ? (
              <ChevronUp size={14} aria-hidden="true" />
            ) : (
              <ChevronDown size={14} aria-hidden="true" />
            )}
          </button>
        </div>
      </div>

      <div id={detailsId} className="companion-tier-details" hidden={!showDetails}>
        <div className="companion-tier-summary">
          <span>
            {nextTier
              ? `${remaining} pt${remaining === 1 ? '' : 's'} to Lv. ${nextTier.level} (${nextTier.label})`
              : 'Max relationship level reached'}
          </span>
          <span>
            {rel.interaction_count} exchange{rel.interaction_count === 1 ? '' : 's'}
          </span>
        </div>
        <div className="companion-tier-grid">
          {AFFECTION_LEVELS.map((tier) => {
            const unlocked = tier.level <= rel.affection_level;
            const current = tier.level === rel.affection_level;
            const statusText = current ? 'Current' : unlocked ? 'Unlocked' : 'Locked';
            return (
              <div
                key={tier.level}
                className={`companion-tier-item ${unlocked ? 'unlocked' : 'locked'} ${
                  current ? 'current' : ''
                }`}
              >
                <div className="companion-tier-head">
                  <span>
                    Lv. {tier.level} · {tier.label}
                    <span className="sr-only"> ({statusText})</span>
                  </span>
                  <span className="companion-tier-range">{tier.minScore}+</span>
                </div>
                <div className="companion-tier-perk">{tier.perk}</div>
              </div>
            );
          })}
        </div>
      </div>
    </section>
  );
}
