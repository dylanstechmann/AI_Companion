import { useRef, useCallback, useEffect, useState } from 'react';
import {
  playAudioBufferWithGuard,
  resumeAudioContextWithTimeout,
  runBrowserUtterance,
} from '../utils/audioPlayback.js';

/**
 * useBackgroundAudio — Manages Web Audio + browser SpeechSynthesis with:
 * - Bounded AudioContext.resume() timeout and playback duration watchdog
 * - AbortSignal cancellation for streamed Cloud & Browser TTS queues
 * - Utterance retention + SpeechSynthesis stall watchdog
 * - MediaSession API controls for lock-screen pause/stop coordination
 * - Real-time Web Audio AnalyserNode for avatar lip-sync
 */
export default function useBackgroundAudio(
  characterName = 'AI Companion',
  { onExternalStop = null, onAudioError = null } = {},
) {
  const [isPlaying, setIsPlaying] = useState(false);
  const [isSpeaking, setIsSpeaking] = useState(false);
  const [playbackId, setPlaybackId] = useState(0);
  const audioContextRef = useRef(null);
  const audioElementRef = useRef(null);
  const silentIntervalRef = useRef(null);
  const analyserRef = useRef(null);
  const currentSourceRef = useRef(null);
  const activeBufferCancelRef = useRef(null);
  const activeSpeechCancelsRef = useRef(new Set());
  const activeUtterancesRef = useRef(new Set());
  const voicesRef = useRef([]);
  const mountedRef = useRef(true);
  const playbackGenRef = useRef(0);
  const onExternalStopRef = useRef(onExternalStop);
  const onAudioErrorRef = useRef(onAudioError);

  useEffect(() => {
    onExternalStopRef.current = onExternalStop;
  }, [onExternalStop]);

  useEffect(() => {
    onAudioErrorRef.current = onAudioError;
  }, [onAudioError]);

  const getRunningAudioContext = useCallback(async () => {
    if (!audioContextRef.current || audioContextRef.current.state === 'closed') {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) return null;
      audioContextRef.current = new AudioCtx();
    }
    const running = await resumeAudioContextWithTimeout(audioContextRef.current);
    return running ? audioContextRef.current : null;
  }, []);

  // Play silent audio to keep the app alive in background (iOS/Android)
  const startSilentKeepAlive = useCallback(() => {
    if (silentIntervalRef.current) return;

    if (!audioElementRef.current) {
      const audio = new Audio();
      audio.src = 'data:audio/wav;base64,UklGRiQAAABXQVZFZm10IBAAAAABAAEARKwAAIhYAQACABAAZGF0YQAAAAA=';
      audio.loop = true;
      audio.volume = 0.01;
      audioElementRef.current = audio;
    }

    audioElementRef.current.play().catch(() => {});

    silentIntervalRef.current = setInterval(() => {
      const ctx = audioContextRef.current;
      if (ctx && ctx.state === 'running') {
        const oscillator = ctx.createOscillator();
        const gain = ctx.createGain();
        gain.gain.value = 0;
        oscillator.connect(gain);
        gain.connect(ctx.destination);
        oscillator.start();
        oscillator.stop(ctx.currentTime + 0.001);
      }
    }, 25000);
  }, []);

  const stopSilentKeepAlive = useCallback(() => {
    if (silentIntervalRef.current) {
      clearInterval(silentIntervalRef.current);
      silentIntervalRef.current = null;
    }
    if (audioElementRef.current) {
      audioElementRef.current.pause();
    }
  }, []);

  /** Stop browser TTS playback. */
  const stopSpeaking = useCallback(() => {
    playbackGenRef.current += 1;
    const cancels = Array.from(activeSpeechCancelsRef.current);
    activeSpeechCancelsRef.current.clear();
    if (cancels.length > 0) {
      for (const cancel of cancels) cancel();
    } else if (typeof window !== 'undefined' && 'speechSynthesis' in window) {
      window.speechSynthesis.cancel();
    }
    activeUtterancesRef.current.clear();
    if (mountedRef.current) setIsSpeaking(false);
    stopSilentKeepAlive();
  }, [stopSilentKeepAlive]);

  /** Stop all cloud audio playback. */
  const stopAudio = useCallback(() => {
    playbackGenRef.current += 1;
    if (activeBufferCancelRef.current) {
      const cancel = activeBufferCancelRef.current;
      activeBufferCancelRef.current = null;
      cancel();
    } else if (currentSourceRef.current) {
      const prev = currentSourceRef.current;
      currentSourceRef.current = null;
      prev.onended = null;
      try {
        prev.stop();
      } catch {
        // Already stopped
      }
    }
    currentSourceRef.current = null;
    analyserRef.current = null;
    if (mountedRef.current) setIsPlaying(false);
    stopSilentKeepAlive();

    if (typeof navigator !== 'undefined' && 'mediaSession' in navigator) {
      navigator.mediaSession.playbackState = 'paused';
    }
  }, [stopSilentKeepAlive]);

  // Set up media session metadata and handlers
  useEffect(() => {
    if (typeof navigator === 'undefined' || !('mediaSession' in navigator)) return undefined;
    try {
      navigator.mediaSession.metadata = new MediaMetadata({
        title: 'AI Companion',
        artist: characterName,
        album: 'AI Companion',
      });
      navigator.mediaSession.setActionHandler('play', () => {
        if (currentSourceRef.current && mountedRef.current) setIsPlaying(true);
      });
      navigator.mediaSession.setActionHandler('pause', () => {
        onExternalStopRef.current?.();
        stopAudio();
        stopSpeaking();
      });
      navigator.mediaSession.setActionHandler('stop', () => {
        onExternalStopRef.current?.();
        stopAudio();
        stopSpeaking();
      });
    } catch {
      // MediaSession not fully supported
    }
    return () => {
      try {
        navigator.mediaSession.setActionHandler('play', null);
        navigator.mediaSession.setActionHandler('pause', null);
        navigator.mediaSession.setActionHandler('stop', null);
      } catch {
        // Ignore cleanup errors
      }
    };
  }, [characterName, stopAudio, stopSpeaking]);

  // Voice loading for browser TTS (addEventListener avoids overwriting sibling hooks)
  useEffect(() => {
    if (typeof window === 'undefined' || !('speechSynthesis' in window)) return undefined;

    const loadVoices = () => {
      voicesRef.current = window.speechSynthesis.getVoices();
    };

    loadVoices();
    window.speechSynthesis.addEventListener?.('voiceschanged', loadVoices);

    return () => {
      window.speechSynthesis.removeEventListener?.('voiceschanged', loadVoices);
      window.speechSynthesis.cancel();
    };
  }, []);

  /**
   * Play audio from an ArrayBuffer or Blob (cloud TTS response).
   * Returns true if playback started/completed cleanly, false if audio output was blocked.
   */
  const playAudioInternal = useCallback(async (audioData, { waitForEnd = false, signal = null } = {}) => {
    const gen = ++playbackGenRef.current;
    try {
      const speechCancels = Array.from(activeSpeechCancelsRef.current);
      activeSpeechCancelsRef.current.clear();
      if (speechCancels.length > 0) {
        for (const cancelSpeech of speechCancels) cancelSpeech();
      } else if (typeof window !== 'undefined' && 'speechSynthesis' in window) {
        window.speechSynthesis.cancel();
      }
      activeUtterancesRef.current.clear();
      if (mountedRef.current) setIsSpeaking(false);

      if (activeBufferCancelRef.current) {
        const cancelBuf = activeBufferCancelRef.current;
        activeBufferCancelRef.current = null;
        cancelBuf();
      }
      currentSourceRef.current = null;
      analyserRef.current = null;
      if (mountedRef.current) setIsPlaying(false);
      stopSilentKeepAlive();

      if (signal?.aborted) return false;

      const ctx = await getRunningAudioContext();
      if (!mountedRef.current || playbackGenRef.current !== gen || signal?.aborted) return false;
      if (!ctx) {
        console.warn('Web Audio playback skipped: AudioContext could not resume (user gesture required).');
        onAudioErrorRef.current?.('Browser blocked audio playback. Tap Listen to play.');
        return false;
      }

      let arrayBuffer;
      if (audioData instanceof Blob) {
        arrayBuffer = await audioData.arrayBuffer();
      } else if (audioData instanceof ArrayBuffer) {
        arrayBuffer = audioData;
      } else {
        throw new Error('Unsupported audio data format');
      }

      if (!mountedRef.current || playbackGenRef.current !== gen || signal?.aborted) return false;

      const audioBuffer = await ctx.decodeAudioData(arrayBuffer);
      if (!mountedRef.current || playbackGenRef.current !== gen || signal?.aborted) return false;

      const source = ctx.createBufferSource();
      source.buffer = audioBuffer;

      const analyser = ctx.createAnalyser();
      analyser.fftSize = 1024;
      analyser.smoothingTimeConstant = 0.6;
      source.connect(analyser);
      analyser.connect(ctx.destination);
      analyserRef.current = analyser;
      currentSourceRef.current = source;

      const playback = playAudioBufferWithGuard({
        source,
        durationSeconds: audioBuffer.duration,
        signal,
        waitForEnd,
        onTimeout: () => {
          console.warn('Web Audio playback watchdog fired before onended.');
        },
        onSettled: () => {
          if (currentSourceRef.current !== source || playbackGenRef.current !== gen) return;
          currentSourceRef.current = null;
          activeBufferCancelRef.current = null;
          analyserRef.current = null;
          if (mountedRef.current) setIsPlaying(false);
          stopSilentKeepAlive();
          if (typeof navigator !== 'undefined' && 'mediaSession' in navigator) {
            navigator.mediaSession.playbackState = 'paused';
          }
        },
      });
      activeBufferCancelRef.current = playback.cancel;

      if (mountedRef.current) {
        setIsPlaying(true);
        setPlaybackId((n) => n + 1);
      }
      startSilentKeepAlive();

      if (typeof navigator !== 'undefined' && 'mediaSession' in navigator) {
        navigator.mediaSession.playbackState = 'playing';
      }

      if (playback.promise) {
        await playback.promise;
      }
      return true;
    } catch (err) {
      if (playbackGenRef.current !== gen) return false;
      console.error('Audio playback error:', err);
      onAudioErrorRef.current?.('Audio playback failed.');
      if (mountedRef.current) setIsPlaying(false);
      stopSilentKeepAlive();
      return false;
    }
  }, [getRunningAudioContext, startSilentKeepAlive, stopSilentKeepAlive]);

  const playAudio = useCallback(
    (audioData, options = {}) => playAudioInternal(audioData, { ...options, waitForEnd: false }),
    [playAudioInternal],
  );

  const playAudioAndWait = useCallback(
    (audioData, options = {}) => playAudioInternal(audioData, { ...options, waitForEnd: true }),
    [playAudioInternal],
  );

  /** Speak text using the browser's built-in SpeechSynthesis. */
  const speakTextInternal = useCallback((text, options = {}, { waitForEnd = false } = {}) => {
    if (typeof window === 'undefined' || !('speechSynthesis' in window)) {
      console.warn('SpeechSynthesis not supported in this browser');
      onAudioErrorRef.current?.('Browser speech synthesis is not supported on this device.');
      return waitForEnd ? Promise.resolve() : undefined;
    }

    if (options.interrupt !== false) {
      stopAudio();
      const prevCancels = Array.from(activeSpeechCancelsRef.current);
      activeSpeechCancelsRef.current.clear();
      if (prevCancels.length > 0) {
        for (const cancelPrev of prevCancels) cancelPrev();
      } else {
        window.speechSynthesis.cancel();
      }
    } else if (currentSourceRef.current || activeBufferCancelRef.current) {
      stopAudio();
    }

    const gen = ++playbackGenRef.current;
    const voices = voicesRef.current.length
      ? voicesRef.current
      : window.speechSynthesis.getVoices();

    let handleCancel = null;
    let settledLocally = false;

    const handle = runBrowserUtterance({
      speechSynthesis: window.speechSynthesis,
      createUtterance: (cleanText) => new SpeechSynthesisUtterance(cleanText),
      text,
      rate: options.rate ?? 1.0,
      pitch: options.pitch ?? 1.0,
      volume: options.volume ?? 1.0,
      voices,
      voiceURI: options.voiceURI || '',
      lang: options.lang || '',
      signal: options.signal || null,
      waitForEnd,
      onRetainUtterance: (u) => {
        activeUtterancesRef.current.add(u);
      },
      onReleaseUtterance: (u) => {
        activeUtterancesRef.current.delete(u);
      },
      onStart: () => {
        if (!mountedRef.current) return;
        if (options.interrupt !== false && playbackGenRef.current !== gen) return;
        setIsSpeaking(true);
        startSilentKeepAlive();
      },
      onError: (event) => {
        if (options.interrupt !== false && playbackGenRef.current !== gen) return;
        if (event?.error !== 'canceled' && event?.error !== 'interrupted') {
          console.warn('Speech synthesis error:', event?.error || 'unknown');
          onAudioErrorRef.current?.('Browser speech playback failed.');
        }
      },
      onStall: ({ speaking, pending }) => {
        if (options.interrupt !== false && playbackGenRef.current !== gen) return;
        console.warn('Browser speech utterance stalled and was reset:', { speaking, pending });
      },
      onSettled: () => {
        settledLocally = true;
        if (handleCancel) {
          activeSpeechCancelsRef.current.delete(handleCancel);
        }
        if (activeSpeechCancelsRef.current.size === 0) {
          if (mountedRef.current) setIsSpeaking(false);
          if (!currentSourceRef.current) stopSilentKeepAlive();
        }
      },
    });
    handleCancel = handle.cancel;
    if (!settledLocally) {
      activeSpeechCancelsRef.current.add(handleCancel);
    }
    return handle.promise;
  }, [startSilentKeepAlive, stopAudio, stopSilentKeepAlive]);

  const speakText = useCallback(
    (text, options = {}) => {
      speakTextInternal(text, options, { waitForEnd: false });
    },
    [speakTextInternal],
  );

  const speakTextAndWait = useCallback(
    (text, options = {}) => speakTextInternal(text, options, { waitForEnd: true }),
    [speakTextInternal],
  );

  const stopAll = useCallback(() => {
    stopAudio();
    stopSpeaking();
  }, [stopAudio, stopSpeaking]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      stopAudio();
      stopSpeaking();
      stopSilentKeepAlive();
      if (audioContextRef.current) {
        audioContextRef.current.close().catch(() => {});
        audioContextRef.current = null;
      }
    };
  }, [stopAudio, stopSpeaking, stopSilentKeepAlive]);

  return {
    playAudio,
    playAudioAndWait,
    stopAudio,
    isPlaying,
    playbackId,
    speakText,
    speakTextAndWait,
    stopSpeaking,
    isSpeaking,
    stopAll,
    analyserRef,
  };
}
