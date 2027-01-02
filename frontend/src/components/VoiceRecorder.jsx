import { apiFetch, readErrorDetail } from '../api.js';
import { useState, useRef, useEffect, useCallback } from 'react';
import { Mic, MicOff, Loader } from 'lucide-react';
import { resumeAudioContextWithTimeout } from '../utils/audioPlayback.js';
import { IDLE_BARGE_IN_STATE, createEchoTracker, evaluateBargeIn } from '../utils/speechStream.js';

const SILENCE_THRESHOLD_MS = 2000; // 2 seconds of silence after speech ends
const MAX_IDLE_CHUNK_MS = 20000; // Rotate silent/TTS buffer so chunks stay bounded
const BARGE_IN_IDLE_CHUNK_MS = 4000; // Keep pre-roll tight while AI speaks for crisp barge-in
const BARGE_IN_LULL_CHUNK_MS = 1500; // Restart sooner during a lull, where no word can be cut
const LULL_VOLUME = 2.5; // Quieter than any speech worth keeping
const BARGE_IN_COOLDOWN_MS = 1000; // Hold active speech capture while React settles stop state
const MAX_SPEECH_CHUNK_MS = 45000; // Flush continuous speech before upload limit
const MAX_CHUNK_BYTES = 8 * 1024 * 1024; // Stay safely under backend 10 MB upload cap
const VOLUME_THRESHOLD = 5; // Minimal RMS volume out of 255 to trigger speaking

function extensionForMime(mimeType) {
  const normalized = (mimeType || '').split(';')[0].trim().toLowerCase();
  if (normalized === 'audio/mp4' || normalized === 'audio/x-m4a' || normalized === 'audio/m4a') return 'mp4';
  if (normalized === 'audio/ogg') return 'ogg';
  if (normalized === 'audio/wav' || normalized === 'audio/wave') return 'wav';
  if (normalized === 'audio/mpeg' || normalized === 'audio/mp3') return 'mp3';
  return 'webm';
}

export default function VoiceRecorder({
  onVoiceMessage,
  onError,
  isStreaming,
  isAISpeaking = false,
  isCompanionAudible = false,
  bargeInEnabled = true,
  onBargeIn = null,
  onListeningChange = null,
  disabled = false,
  characterId = null,
  focusOnOpen = false,
}) {
  const [isMuted, setIsMuted] = useState(true);
  const [isProcessing, setIsProcessing] = useState(false);

  const buttonRef = useRef(null);
  const hasAutoFocusedRef = useRef(false);
  const streamRef = useRef(null);
  const trackEndedHandlerRef = useRef(null);
  const mediaRecorderRef = useRef(null);
  const activeChunkMetaRef = useRef(null);
  const watchdogTimerRef = useRef(null);
  const mountedRef = useRef(true);
  const isStartingRef = useRef(false);
  const stopGenerationRef = useRef(0);
  const sttControllersRef = useRef(new Set());
  const sttQueueChainRef = useRef(Promise.resolve());
  const sttPendingCountRef = useRef(0);
  const prevAiActiveRef = useRef(false);
  const characterIdRef = useRef(characterId);

  // VAD refs
  const audioContextRef = useRef(null);
  const analyserRef = useRef(null);
  const requestAnimationFrameRef = useRef(null);
  const isSpeakingRef = useRef(false);
  const lastSpokeTimeRef = useRef(0);
  const chunkStartedAtRef = useRef(0);
  const bargeInStateRef = useRef(IDLE_BARGE_IN_STATE);
  const echoTrackerRef = useRef(null);
  const bargeInCooldownUntilRef = useRef(0);

  // Ref-wrap callbacks and streaming state so long-lived VAD/recorder closures never go stale
  const isStreamingRef = useRef(isStreaming);
  useEffect(() => {
    isStreamingRef.current = isStreaming;
  }, [isStreaming]);

  const isAISpeakingRef = useRef(isAISpeaking);
  useEffect(() => {
    isAISpeakingRef.current = isAISpeaking;
  }, [isAISpeaking]);

  // Narrower than isAISpeaking, which also covers the silence between two sentences.
  const isCompanionAudibleRef = useRef(isCompanionAudible);
  useEffect(() => {
    isCompanionAudibleRef.current = isCompanionAudible;
  }, [isCompanionAudible]);

  const bargeInEnabledRef = useRef(bargeInEnabled);
  useEffect(() => {
    bargeInEnabledRef.current = bargeInEnabled;
  }, [bargeInEnabled]);

  const onBargeInRef = useRef(onBargeIn);
  useEffect(() => {
    onBargeInRef.current = onBargeIn;
  }, [onBargeIn]);

  const onListeningChangeRef = useRef(onListeningChange);
  useEffect(() => {
    onListeningChangeRef.current = onListeningChange;
  }, [onListeningChange]);

  useEffect(() => {
    onListeningChangeRef.current?.(!isMuted);
  }, [isMuted]);

  const onVoiceMessageRef = useRef(onVoiceMessage);
  useEffect(() => {
    onVoiceMessageRef.current = onVoiceMessage;
  }, [onVoiceMessage]);

  const onErrorRef = useRef(onError);
  useEffect(() => {
    onErrorRef.current = onError;
  }, [onError]);

  // One-shot focus when launched via PWA ?mode=voice once the button is enabled
  useEffect(() => {
    if (focusOnOpen && !disabled && !hasAutoFocusedRef.current) {
      hasAutoFocusedRef.current = true;
      buttonRef.current?.focus();
    }
  }, [focusOnOpen, disabled]);

  const abortInFlightSTT = useCallback(() => {
    sttControllersRef.current.forEach((ctrl) => ctrl.abort());
    sttControllersRef.current.clear();
    if (mountedRef.current) setIsProcessing(false);
  }, []);

  // Discard any in-flight STT request and rotate an active MediaRecorder chunk when
  // switching characters so transcripts never route to the wrong character or get dropped.
  const rotateRecorderOnCharSwitchRef = useRef(null);
  useEffect(() => {
    if (characterIdRef.current !== characterId) {
      characterIdRef.current = characterId;
      abortInFlightSTT();
      if (streamRef.current) {
        isSpeakingRef.current = false;
        rotateRecorderOnCharSwitchRef.current?.();
      }
    }
  }, [characterId, abortInFlightSTT]);

  const sendAudioToServer = useCallback((audioBlob, { mayContainEcho = false } = {}) => {
    if (audioBlob.size < 500) return Promise.resolve();
    if (sttPendingCountRef.current >= 2) {
      return Promise.resolve();
    }

    const myGen = stopGenerationRef.current;
    const targetCharacterId = characterIdRef.current;
    sttPendingCountRef.current += 1;

    const task = async () => {
      let controller = null;
      try {
        if (
          !mountedRef.current ||
          stopGenerationRef.current !== myGen ||
          characterIdRef.current !== targetCharacterId
        ) {
          return;
        }

        controller = new AbortController();
        sttControllersRef.current.add(controller);
        if (mountedRef.current) setIsProcessing(true);

        const ext = extensionForMime(audioBlob.type);
        const formData = new FormData();
        formData.append('file', audioBlob, `recording.${ext}`);

        const response = await apiFetch('/api/stt', {
          method: 'POST',
          body: formData,
          signal: controller.signal,
        });

        if (
          controller.signal.aborted ||
          !mountedRef.current ||
          stopGenerationRef.current !== myGen ||
          characterIdRef.current !== targetCharacterId
        ) {
          return;
        }

        if (!response.ok) {
          const requestId = response.headers?.get?.('x-request-id') || '';
          console.warn(
            `STT returned HTTP ${response.status}${requestId ? ` (request_id=${requestId})` : ''}.`,
          );
          const detail = await readErrorDetail(response, 'Voice transcription failed');
          if (
            controller.signal.aborted ||
            !mountedRef.current ||
            stopGenerationRef.current !== myGen ||
            characterIdRef.current !== targetCharacterId
          ) {
            return;
          }
          onErrorRef.current?.(detail);
          return;
        }

        const data = await response.json();
        if (
          controller.signal.aborted ||
          !mountedRef.current ||
          stopGenerationRef.current !== myGen ||
          characterIdRef.current !== targetCharacterId
        ) {
          return;
        }
        if (data.text && data.text.trim()) {
          onVoiceMessageRef.current?.(data.text.trim(), { mayContainEcho });
        }
      } catch (error) {
        if (error.name === 'AbortError') return;
        console.error('Error processing audio:', error);
        if (
          mountedRef.current &&
          !controller?.signal.aborted &&
          stopGenerationRef.current === myGen &&
          characterIdRef.current === targetCharacterId
        ) {
          onErrorRef.current?.(error.message || 'Voice transcription failed.');
        }
      } finally {
        if (controller) {
          sttControllersRef.current.delete(controller);
        }
        if (stopGenerationRef.current === myGen) {
          sttPendingCountRef.current = Math.max(0, sttPendingCountRef.current - 1);
        }
        if (mountedRef.current) {
          setIsProcessing(sttControllersRef.current.size > 0 || sttPendingCountRef.current > 0);
        }
      }
    };

    const next = sttQueueChainRef.current.then(task, task);
    sttQueueChainRef.current = next;
    return next;
  }, []);

  const stopListening = useCallback(() => {
    stopGenerationRef.current += 1;
    isStartingRef.current = false;
    prevAiActiveRef.current = false;
    sttPendingCountRef.current = 0;
    abortInFlightSTT();

    if (requestAnimationFrameRef.current) {
      cancelAnimationFrame(requestAnimationFrameRef.current);
      requestAnimationFrameRef.current = null;
    }
    if (watchdogTimerRef.current) {
      clearInterval(watchdogTimerRef.current);
      watchdogTimerRef.current = null;
    }
    if (mediaRecorderRef.current && mediaRecorderRef.current.state !== 'inactive') {
      mediaRecorderRef.current.onstop = null;
      try {
        mediaRecorderRef.current.stop();
      } catch {
        // Already inactive
      }
    }
    mediaRecorderRef.current = null;
    activeChunkMetaRef.current = null;
    isSpeakingRef.current = false;
    bargeInStateRef.current = IDLE_BARGE_IN_STATE;
    echoTrackerRef.current = null;
    bargeInCooldownUntilRef.current = 0;

    if (streamRef.current) {
      const endedHandler = trackEndedHandlerRef.current;
      streamRef.current.getTracks().forEach((track) => {
        if (endedHandler && typeof track.removeEventListener === 'function') {
          track.removeEventListener('ended', endedHandler);
        }
        track.stop();
      });
      streamRef.current = null;
    }
    trackEndedHandlerRef.current = null;
    if (audioContextRef.current) {
      audioContextRef.current.close().catch(() => {});
      audioContextRef.current = null;
    }
    analyserRef.current = null;
    if (mountedRef.current) setIsMuted(true);
  }, [abortInFlightSTT]);

  useEffect(() => {
    if (disabled && !isMuted) {
      stopListening();
    }
  }, [disabled, isMuted, stopListening]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      stopListening();
      onListeningChangeRef.current?.(false);
    };
  }, [stopListening]);

  const startRecordingChunk = useCallback(() => {
    if (!streamRef.current) return;

    if (mediaRecorderRef.current && mediaRecorderRef.current.state !== 'inactive') {
      const oldRecorder = mediaRecorderRef.current;
      mediaRecorderRef.current = null;
      oldRecorder.onstop = null;
      try {
        oldRecorder.stop();
      } catch {
        // Ignore stop race
      }
    }

    const recorder = new MediaRecorder(streamRef.current);
    const recorderGen = stopGenerationRef.current;
    const recorderCharId = characterIdRef.current;
    const chunks = [];
    const chunkMeta = { hasSpeech: false, bytes: 0, mayContainEcho: false };
    mediaRecorderRef.current = recorder;
    activeChunkMetaRef.current = chunkMeta;
    chunkStartedAtRef.current = Date.now();
    bargeInCooldownUntilRef.current = 0;

    recorder.ondataavailable = (event) => {
      if (event.data.size > 0) {
        chunks.push(event.data);
        chunkMeta.bytes += event.data.size;
        if (
          chunkMeta.bytes >= MAX_CHUNK_BYTES &&
          mediaRecorderRef.current === recorder &&
          recorder.state === 'recording'
        ) {
          isSpeakingRef.current = false;
          mediaRecorderRef.current = null;
          recorder.stop();
          startRecordingChunk();
        }
      }
    };

    recorder.onstop = async () => {
      if (
        !mountedRef.current ||
        stopGenerationRef.current !== recorderGen ||
        characterIdRef.current !== recorderCharId
      ) {
        return;
      }
      // Discard silence-only chunks cleanly without hitting /api/stt
      if (!chunkMeta.hasSpeech || chunks.length === 0) return;
      const mimeType = recorder.mimeType || 'audio/webm';
      const audioBlob = new Blob(chunks, { type: mimeType });
      await sendAudioToServer(audioBlob, { mayContainEcho: chunkMeta.mayContainEcho });
    };

    recorder.onerror = (event) => {
      console.warn('MediaRecorder error:', event?.error?.name || event?.name || 'unknown');
      if (mountedRef.current) {
        onErrorRef.current?.('Microphone recording stopped unexpectedly.');
      }
      stopListening();
    };

    // 1s timeslices ensure ondataavailable tracks size even if rAF is throttled in background tabs
    try {
      recorder.start(1000);
    } catch (err) {
      console.warn('MediaRecorder start failed:', err?.name || 'unknown');
      if (mountedRef.current) {
        onErrorRef.current?.('Microphone stream ended unexpectedly.');
      }
      stopListening();
    }
  }, [sendAudioToServer, stopListening]);

  useEffect(() => {
    rotateRecorderOnCharSwitchRef.current = startRecordingChunk;
  }, [startRecordingChunk]);

  const startVADLoop = useCallback(() => {
    if (!analyserRef.current) return;
    const dataArray = new Uint8Array(analyserRef.current.fftSize);

    const flushAndRotate = () => {
      if (mediaRecorderRef.current && mediaRecorderRef.current.state === 'recording') {
        const completedRecorder = mediaRecorderRef.current;
        mediaRecorderRef.current = null;
        completedRecorder.stop();
        startRecordingChunk();
      }
    };

    // Timer watchdog caps chunk duration even when rAF pauses in background tabs
    if (watchdogTimerRef.current) clearInterval(watchdogTimerRef.current);
    watchdogTimerRef.current = setInterval(() => {
      if (!streamRef.current || !mediaRecorderRef.current) return;
      if (mediaRecorderRef.current.state !== 'recording') return;
      const age = Date.now() - chunkStartedAtRef.current;
      const hasSpeech = Boolean(activeChunkMetaRef.current?.hasSpeech);
      const aiActive = isStreamingRef.current || isAISpeakingRef.current;
      const idleCap =
        aiActive && bargeInEnabledRef.current ? BARGE_IN_IDLE_CHUNK_MS : MAX_IDLE_CHUNK_MS;
      if (hasSpeech && age >= MAX_SPEECH_CHUNK_MS) {
        isSpeakingRef.current = false;
        flushAndRotate();
      } else if (!hasSpeech && bargeInStateRef.current.loudMs === 0 && age >= idleCap) {
        startRecordingChunk();
      }
    }, 1000);

    const checkVolume = () => {
      if (!streamRef.current || !analyserRef.current) return;

      analyserRef.current.getByteTimeDomainData(dataArray);

      let sum = 0;
      for (let i = 0; i < dataArray.length; i++) {
        const val = dataArray[i] - 128;
        sum += val * val;
      }
      const rms = Math.sqrt(sum / dataArray.length);
      const now = Date.now();
      const aiActive = isStreamingRef.current || isAISpeakingRef.current;
      const prevAiActive = prevAiActiveRef.current;
      prevAiActiveRef.current = aiActive;
      const inBargeInCapture = now < bargeInCooldownUntilRef.current;
      // Kept up to date in every state, so that the level is known before it is needed.
      const threshold = echoTrackerRef.current?.update({
        rms,
        now,
        audible: isCompanionAudibleRef.current && !inBargeInCapture,
      });

      if (
        isCompanionAudibleRef.current &&
        echoTrackerRef.current?.isHeard() &&
        activeChunkMetaRef.current
      ) {
        activeChunkMetaRef.current.mayContainEcho = true;
      }

      // Rotate the idle buffer right when the companion finishes speaking normally so
      // speaker playback does not stay in the buffer and leak into the user's next turn.
      if (
        prevAiActive &&
        !aiActive &&
        !inBargeInCapture &&
        !activeChunkMetaRef.current?.hasSpeech &&
        mediaRecorderRef.current &&
        mediaRecorderRef.current.state === 'recording'
      ) {
        startRecordingChunk();
      }

      if (aiActive && !inBargeInCapture) {
        if (bargeInEnabledRef.current && onBargeInRef.current) {
          const result = evaluateBargeIn({
            rms,
            now,
            state: bargeInStateRef.current,
            threshold,
          });
          bargeInStateRef.current = result.state;
          if (result.triggered) {
            // Preserve the interrupting utterance in the active chunk and stop AI output.
            bargeInCooldownUntilRef.current = now + BARGE_IN_COOLDOWN_MS;
            isSpeakingRef.current = true;
            lastSpokeTimeRef.current = now;
            if (activeChunkMetaRef.current) {
              activeChunkMetaRef.current.hasSpeech = true;
              activeChunkMetaRef.current.mayContainEcho = Boolean(echoTrackerRef.current?.isHeard());
            }
            onBargeInRef.current();
          } else {
            isSpeakingRef.current = false;
            lastSpokeTimeRef.current = now;
            if (activeChunkMetaRef.current) {
              activeChunkMetaRef.current.hasSpeech = false;
            }
            const chunkAge = now - chunkStartedAtRef.current;
            if (
              bargeInStateRef.current.loudMs === 0 &&
              mediaRecorderRef.current &&
              mediaRecorderRef.current.state === 'recording' &&
              (chunkAge > BARGE_IN_IDLE_CHUNK_MS ||
                (chunkAge > BARGE_IN_LULL_CHUNK_MS && rms < LULL_VOLUME))
            ) {
              startRecordingChunk();
            }
          }
        } else {
          bargeInStateRef.current = IDLE_BARGE_IN_STATE;
          isSpeakingRef.current = false;
          lastSpokeTimeRef.current = now;
          if (activeChunkMetaRef.current) {
            activeChunkMetaRef.current.hasSpeech = false;
          }
          if (
            mediaRecorderRef.current &&
            mediaRecorderRef.current.state === 'recording' &&
            now - chunkStartedAtRef.current > MAX_IDLE_CHUNK_MS
          ) {
            startRecordingChunk();
          }
        }
      } else {
        if (!aiActive) {
          bargeInCooldownUntilRef.current = 0;
        }
        bargeInStateRef.current = IDLE_BARGE_IN_STATE;
        if (rms > VOLUME_THRESHOLD) {
          isSpeakingRef.current = true;
          lastSpokeTimeRef.current = now;
          if (activeChunkMetaRef.current) {
            activeChunkMetaRef.current.hasSpeech = true;
          }
          if (now - chunkStartedAtRef.current >= MAX_SPEECH_CHUNK_MS) {
            isSpeakingRef.current = false;
            flushAndRotate();
          }
        } else if (isSpeakingRef.current) {
          if (now - lastSpokeTimeRef.current > SILENCE_THRESHOLD_MS) {
            isSpeakingRef.current = false;
            flushAndRotate();
          }
        } else if (
          mediaRecorderRef.current &&
          mediaRecorderRef.current.state === 'recording' &&
          !activeChunkMetaRef.current?.hasSpeech &&
          now - chunkStartedAtRef.current > MAX_IDLE_CHUNK_MS
        ) {
          // Periodically drop silent chunks so MediaRecorder never grows unbounded
          startRecordingChunk();
        }
      }

      requestAnimationFrameRef.current = requestAnimationFrame(checkVolume);
    };

    checkVolume();
  }, [startRecordingChunk]);

  const startListening = async () => {
    if (disabled || isStartingRef.current) return;
    if (!navigator.mediaDevices?.getUserMedia) {
      onErrorRef.current?.('Microphone recording is not supported in this browser.');
      setIsMuted(true);
      return;
    }

    isStartingRef.current = true;
    const myGen = stopGenerationRef.current;

    let localStream = null;
    let localAudioContext = null;
    let localTrackEnded = null;

    const cleanupLocalResources = () => {
      if (localStream) {
        if (localTrackEnded) {
          localStream.getAudioTracks().forEach((track) => {
            track.removeEventListener?.('ended', localTrackEnded);
          });
        }
        localStream.getTracks().forEach((track) => track.stop());
      }
      if (localAudioContext && localAudioContext.state !== 'closed') {
        localAudioContext.close().catch(() => {});
      }
    };

    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });
      localStream = stream;

      // If component unmounted or stopListening() ran while awaiting mic permission, release tracks immediately.
      if (!mountedRef.current || stopGenerationRef.current !== myGen) {
        cleanupLocalResources();
        return;
      }

      const handleTrackEnded = () => {
        if (!mountedRef.current || stopGenerationRef.current !== myGen) return;
        onErrorRef.current?.('Microphone disconnected. Hands-free mode paused.');
        stopListening();
      };
      localTrackEnded = handleTrackEnded;

      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      const audioContext = new AudioCtx();
      localAudioContext = audioContext;
      if (audioContext.state !== 'running') {
        const resumed = await resumeAudioContextWithTimeout(audioContext);
        if (!mountedRef.current || stopGenerationRef.current !== myGen) {
          cleanupLocalResources();
          return;
        }
        if (!resumed) {
          console.warn('Microphone AudioContext could not resume within timeout.');
          onErrorRef.current?.('Browser paused microphone audio. Tap the microphone again.');
          cleanupLocalResources();
          return;
        }
      }

      streamRef.current = stream;
      trackEndedHandlerRef.current = handleTrackEnded;
      stream.getAudioTracks().forEach((track) => {
        track.addEventListener?.('ended', handleTrackEnded);
      });
      audioContextRef.current = audioContext;

      const source = audioContext.createMediaStreamSource(stream);
      const analyser = audioContext.createAnalyser();
      // About 43 ms of sound per reading; shorter ones dip between the pulses of one vowel.
      analyser.fftSize = 2048;
      source.connect(analyser);
      analyserRef.current = analyser;
      echoTrackerRef.current = createEchoTracker();

      startRecordingChunk();
      startVADLoop();
      setIsMuted(false);
    } catch (err) {
      if (!mountedRef.current || stopGenerationRef.current !== myGen) {
        cleanupLocalResources();
        return;
      }
      console.error('Error accessing microphone:', err);
      onErrorRef.current?.('Could not access microphone. Please check permissions.');
      cleanupLocalResources();
      stopListening();
    } finally {
      if (stopGenerationRef.current === myGen) {
        isStartingRef.current = false;
      }
    }
  };

  const toggleMute = () => {
    if (disabled) return;
    if (isMuted) {
      startListening();
    } else {
      stopListening();
    }
  };

  return (
    <>
      <button
        ref={buttonRef}
        type="button"
        className={`icon-btn ${!isMuted ? 'recording glow-danger' : ''}`}
        onClick={toggleMute}
        disabled={disabled}
        aria-pressed={!isMuted}
        aria-busy={isProcessing}
        title={
          isProcessing
            ? 'Transcribing… click to mute'
            : isMuted
              ? 'Unmute for hands-free mode'
              : 'Mute microphone'
        }
        aria-label="Hands-free microphone"
      >
        {isProcessing ? (
          <Loader className="icon spin" aria-hidden="true" />
        ) : !isMuted ? (
          <Mic className="icon danger pulse-glow" aria-hidden="true" />
        ) : (
          <MicOff className="icon" aria-hidden="true" />
        )}
      </button>
      <span className="sr-only" role="status" aria-live="polite">
        {isProcessing ? 'Transcribing voice message…' : ''}
      </span>
    </>
  );
}
