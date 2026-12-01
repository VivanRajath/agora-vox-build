import { MicIcon, PointerIcon, StopIcon, CloseIcon } from "./icons.jsx";
import VoiceOrb from "./VoiceOrb.jsx";

const STATUS = {
  idle: "Talk to Vox",
  connecting: "Connecting…",
  live: "Listening",
  ending: "Ending call…",
  error: "Talk to Vox",
};

const MODES = [
  ["oneshot", "One-shot", "One sentence, built straight away"],
  ["business", "Business", "Vox interviews you, then plans"],
];

// Relative bar heights; the live volume scales them.
const BARS = [0.45, 0.8, 1, 0.65, 0.35];

export default function VoicePanel({ voice, heard, thinking, mode, onModeChange, threeOn, threeAvailable, onThreeChange, config, aiReady, onOpenSettings, picking, onTogglePick, selection, onClearSelection, isBlank }) {
  const live = voice.state === "live";
  const connecting = voice.state === "connecting";
  const voiceReady = config?.voice_enabled;
  const level = Math.min(voice.volume || 0, 1);

  return (
    <section className="voice" aria-label="Voice">
      {isBlank && (
        <div className="mode-switch" role="radiogroup" aria-label="How to make the site">
          {MODES.map(([id, name, hint]) => (
            <button key={id} role="radio" aria-checked={mode === id} className={mode === id ? "is-on" : ""} onClick={() => onModeChange(id)}>
              <strong>{name}</strong>
              <span>{hint}</span>
            </button>
          ))}
        </div>
      )}
      {isBlank && threeAvailable && (
        <label className="three-switch">
          <input type="checkbox" checked={!!threeOn} onChange={(e) => onThreeChange(e.target.checked)} />
          <span>
            <strong>3D website</strong>
            <span>{threeOn ? "A three.js scene in the hero, built by the 3D developer" : "A flat site, no 3D scene"}</span>
          </span>
        </label>
      )}
      {(live || connecting) && <VoiceOrb voice={voice} heard={heard} thinking={thinking} />}
      <button
        className={`talk ${live ? "is-live" : ""} ${connecting ? "is-connecting" : ""} ${live && voice.speaking ? "is-speaking" : ""}`}
        onClick={live || connecting ? voice.stop : voice.start}
        disabled={!voiceReady}
      >
        <span className="talk-icon">{live ? <StopIcon /> : <MicIcon />}</span>
        <span className="talk-label">
          <strong>{!voiceReady ? "Voice is off" : live && voice.speaking ? "Vox is speaking" : STATUS[voice.state] || "Talk to Vox"}</strong>
          <span>
            {!voiceReady
              ? "Voice needs Agora and Murf keys on the server. Type below instead."
              : live
                ? "Talk any time, even over Vox. Tap to end."
                : connecting
                  ? "Allow the microphone if your browser asks."
                  : isBlank
                    ? mode === "oneshot"
                      ? "Describe the whole site in one go, e.g. a comic-book themed site for a movie theatre."
                      : "Vox asks about your business, customers and style."
                    : "Ask for any change, out loud."}
          </span>
        </span>
        <span className="meter" aria-hidden="true">
          {BARS.map((h, i) => (
            <i key={i} style={{ transform: `scaleY(${live ? 0.15 + h * level * 0.85 + 0.05 : 0.15})` }} />
          ))}
        </span>
      </button>

      {live && (
        <button className="text-btn" onClick={voice.toggleMute}>
          {voice.muted ? "Unmute my microphone" : "Mute my microphone (Vox keeps working)"}
        </button>
      )}

      {voice.error && <p className="notice is-error" role="alert">{voice.error}</p>}
      {!aiReady && (
        <p className="notice is-error">
          No AI model is set up, so changes can't be made yet.{" "}
          <button className="text-btn" onClick={onOpenSettings}>Add an API key in Settings</button>
        </p>
      )}

      <div className="target">
        <button className={`tool-btn ${picking ? "is-on" : ""}`} onClick={onTogglePick} disabled={isBlank} aria-pressed={picking}>
          <PointerIcon /> {picking ? "Click an element on the page" : "Point at an element"}
        </button>
        {selection && (
          <span className="selection" title={selection.path}>
            <span className="selection-label">{selection.label}</span>
            <button className="icon-btn small" onClick={onClearSelection} aria-label="Clear selection"><CloseIcon /></button>
          </span>
        )}
      </div>
    </section>
  );
}
