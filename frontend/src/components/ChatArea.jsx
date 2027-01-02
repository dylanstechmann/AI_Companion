import { apiFetch, readErrorDetail } from '../api.js';
import { classifyAvatarUrl } from '../utils/avatarUrl.js';
import { parseChatPdfIds } from '../utils/chatPdf.js';
import {
  getEffectiveStarterPrompts,
  normalizeRelationship,
  resolveCharacterVoice,
} from '../utils/companion.js';
import {
  createSentenceStreamSplitter,
  createSpeechQueue,
  removeCompanionEcho,
} from '../utils/speechStream.js';
import { getStageCaption } from '../utils/stage.js';
import { shouldFollowChat, splitInlineMarkdown } from '../utils/streamAndUi.js';
import {
  VOICE_SETTINGS_EVENT,
  getStoredItem,
  loadVoiceSettings,
  saveVoiceSetting,
  setStoredItem,
} from '../utils/voiceSettings.js';
import { memo, useEffect, useRef, useState, useCallback } from 'react';
import usePrefersReducedMotion from '../hooks/usePrefersReducedMotion.js';
import {
  Send,
  MessageSquare,
  Eye,
  EyeOff,
  Pause,
  Play,
  Square,
  Volume2,
  VolumeX,
  Sparkles,
  ChevronDown,
  ChevronUp,
  Maximize2,
  Minimize2,
  Settings,
  Zap,
  Mic,
  X,
  Loader,
} from 'lucide-react';
import VoiceRecorder from './VoiceRecorder.jsx';
import ImageCapture from './ImageCapture.jsx';
import HumanAvatar3D from './HumanAvatar3D.jsx';
import LazyLoadBoundary, { makeRetryableLazy } from './LazyLoadBoundary.jsx';
import ChatPdfDownload from './ChatPdfDownload.jsx';
import CompanionMeter from './CompanionMeter.jsx';
import InlineMarkdown from './InlineMarkdown.jsx';
import useSSE from '../hooks/useSSE.js';
import useBackgroundAudio from '../hooks/useBackgroundAudio.js';
import useSentiment from '../hooks/useSentiment.js';
import useAvatarAudio from '../hooks/useAvatarAudio.js';

const CodePanel = makeRetryableLazy(() => import('./CodePanel.jsx'));

function getBrowserVoices() {
  return typeof window !== 'undefined' && window.speechSynthesis?.getVoices
    ? window.speechSynthesis.getVoices()
    : [];
}

function resolveTTSConfig(character) {
  const browserVoices = getBrowserVoices();
  const tts = loadVoiceSettings({ browserVoices });
  const resolvedVoice = resolveCharacterVoice(character, tts, browserVoices);
  const useCloudTTS = tts.mode === 'cloud' && !resolvedVoice.useBrowser;
  return { tts, resolvedVoice, useCloudTTS };
}

async function fetchCloudTTSAudio(text, { voice, speed, signal }) {
  const res = await apiFetch('/api/tts', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text, voice, speed }),
    signal,
  });
  if (signal?.aborted) return { aborted: true };
  if (res.ok) {
    const blob = await res.blob();
    if (signal?.aborted) return { aborted: true };
    return { ok: true, blob };
  }
  const requestId = res.headers?.get?.('x-request-id') || '';
  console.warn(
    `Cloud TTS returned HTTP ${res.status}${requestId ? ` (request_id=${requestId})` : ''}; falling back to browser TTS.`,
  );
  const detail = await readErrorDetail(res, `Cloud TTS unavailable (${res.status})`);
  return {
    ok: false,
    status: res.status,
    detail,
    disableCloudStream: res.status === 402 || res.status === 501 || res.status === 503,
  };
}

function resolveRunnableLanguage(rawLang) {
  const normalized = (rawLang || '').trim().toLowerCase();
  if (normalized === 'python' || normalized === 'py') return 'python';
  if (normalized === 'js' || normalized === 'javascript') return 'javascript';
  return null;
}

function PdfAttachmentsList({ pdfIds }) {
  if (!Array.isArray(pdfIds) || pdfIds.length === 0) return null;
  return (
    <div className="chat-pdf-attachments">
      {pdfIds.map((pdfId, index) => (
        <ChatPdfDownload
          key={pdfId}
          pdfId={pdfId}
          label={pdfIds.length === 1 ? 'Download PDF' : `Download PDF ${index + 1}`}
        />
      ))}
    </div>
  );
}

function StarterChipsList({ prompts, className = 'starter-chips', disabled, onSelect }) {
  if (!Array.isArray(prompts) || prompts.length === 0) return null;
  return (
    <div className={className} role="group" aria-label="Quick prompts">
      {prompts.map((prompt) => (
        <button
          key={prompt}
          type="button"
          className="starter-chip-btn"
          onClick={(event) => onSelect(event, prompt)}
          disabled={disabled}
        >
          {prompt}
        </button>
      ))}
    </div>
  );
}

function renderMessageContent(content) {
  if (!content) return null;

  const parts = content.split(/(```[\s\S]*?```)/g);

  return parts.map((part, i) => {
    if (part.startsWith('```') && part.endsWith('```')) {
      const code = part.slice(3, -3);
      const firstNewline = code.indexOf('\n');
      const language = firstNewline > -1 ? code.slice(0, firstNewline).trim().toLowerCase() : '';
      const codeBody = firstNewline > -1 ? code.slice(firstNewline + 1) : code;
      const runnableLang = resolveRunnableLanguage(language);

      if (runnableLang) {
        return (
          <div key={i} className="code-block-wrapper">
            <pre><code>{codeBody || language}</code></pre>
            <LazyLoadBoundary
              label="code runner"
              variant="inline"
              resetKey={`${runnableLang}:${(codeBody || code).length}`}
              onRetry={CodePanel.reset}
            >
              <CodePanel language={runnableLang} code={codeBody || code} />
            </LazyLoadBoundary>
          </div>
        );
      }

      return (
        <pre key={i}><code>{codeBody || language}</code></pre>
      );
    }

    if (part.startsWith('```')) {
      const code = part.slice(3);
      const firstNewline = code.indexOf('\n');
      const language = firstNewline > -1 ? code.slice(0, firstNewline).trim().toLowerCase() : '';
      const codeBody = firstNewline > -1 ? code.slice(firstNewline + 1) : code;
      const runnableLang = resolveRunnableLanguage(language);

      if (codeBody.trim()) {
        if (runnableLang) {
          return (
            <div key={i} className="code-block-wrapper">
              <pre><code>{codeBody}</code></pre>
              <LazyLoadBoundary
                label="code runner"
                variant="inline"
                resetKey={`${runnableLang}:${codeBody.length}`}
                onRetry={CodePanel.reset}
              >
                <CodePanel language={runnableLang} code={codeBody} />
              </LazyLoadBoundary>
            </div>
          );
        }
        return (
          <pre key={i}><code>{codeBody}</code></pre>
        );
      }
    }

    return part.split('\n').map((line, j) => {
      if (!line) return <br key={`${i}-${j}`} />;
      return <p key={`${i}-${j}`}><InlineMarkdown segments={splitInlineMarkdown(line)} /></p>;
    });
  });
}

function formatMessageTime(timestamp) {
  if (!timestamp) return '';
  try {
    let date;
    if (typeof timestamp === 'number') {
      date = new Date(timestamp);
    } else if (typeof timestamp === 'string') {
      const normalized = timestamp.includes('T') ? timestamp : timestamp.replace(' ', 'T');
      date = new Date(normalized);
    } else {
      date = new Date(timestamp);
    }
    if (isNaN(date.getTime())) return '';
    return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  } catch {
    return '';
  }
}

const MessageRow = memo(function MessageRow({ msg, imgSrc, avatarLabel, characterName }) {
  const speakerLabel = msg.role === 'user' ? 'You:' : `${characterName || 'Assistant'}:`;
  const pdfIds = msg.role === 'assistant' ? parseChatPdfIds(msg.pdf_ids) : [];
  return (
    <div className={`message message-${msg.role}`}>
      <div className="message-avatar" aria-hidden="true">
        {avatarLabel}
      </div>
      <div>
        <div className="message-content">
          <span className="sr-only">{speakerLabel} </span>
          {imgSrc && (
            <img src={imgSrc} alt="Attached" loading="lazy" />
          )}
          {renderMessageContent(msg.content)}
          <PdfAttachmentsList pdfIds={pdfIds} />
        </div>
        <div className="message-timestamp">
          {formatMessageTime(msg.timestamp || msg.created_at)}
          {msg.interrupted && (
            <span className="message-interrupted-badge">Interrupted</span>
          )}
        </div>
      </div>
    </div>
  );
});

export default function ChatArea({
  character,
  characterId,
  focusVoice,
  isLoadingCharacters = false,
  hasCharactersError = false,
  onRelationshipUpdate,
  stageMode = false,
  onStageModeChange = null,
  onOpenSettings = null,
}) {
  const [messages, setMessages] = useState([]);
  const [isLoadingMessages, setIsLoadingMessages] = useState(false);
  const [inputText, setInputText] = useState('');
  const [pendingImage, setPendingImage] = useState(null);
  const [pendingPreviewUrl, setPendingPreviewUrl] = useState(null);
  const [streamingText, setStreamingText] = useState('');
  const [liveAnnouncement, setLiveAnnouncement] = useState('');
  const [chatError, setChatError] = useState(null);
  const [uploadUrls, setUploadUrls] = useState({});
  const [recentAffection, setRecentAffection] = useState(null);
  const [modelEmotion, setModelEmotion] = useState(null);
  const [avatarAction, setAvatarAction] = useState(null);
  const [promptsOpen, setPromptsOpen] = useState(false);
  const [showAvatar, setShowAvatar] = useState(() => getStoredItem('show_avatar') !== 'false');
  const [avatarPaused, setAvatarPaused] = useState(() => getStoredItem('avatar_paused') === 'true');
  const prefersReducedMotion = usePrefersReducedMotion();
  const [stageHistoryOpen, setStageHistoryOpen] = useState(false);
  const [bargeInEnabled, setBargeInEnabled] = useState(() => loadVoiceSettings().bargeIn);
  const [isSpeechStreaming, setIsSpeechStreaming] = useState(false);
  const [isFetchingTTS, setIsFetchingTTS] = useState(false);
  const [isMicListening, setIsMicListening] = useState(false);

  const messagesContainerRef = useRef(null);
  const messagesHeightRef = useRef(0);
  const stageCaptionBodyRef = useRef(null);
  const stageCaptionHeightRef = useRef(0);
  const promptsToggleRef = useRef(null);
  const inputRef = useRef(null);
  const stageEnterRef = useRef(null);
  const stageExitRef = useRef(null);
  const stageHistoryBtnRef = useRef(null);
  const previousStageModeRef = useRef(stageMode);
  const messagesRef = useRef(messages);
  const isStreamingRef = useRef(false);
  const isLoadingMessagesRef = useRef(isLoadingMessages);
  const pendingVoiceRef = useRef(null);
  const ttsAbortRef = useRef(null);
  const speechQueueRef = useRef(null);
  const mountedRef = useRef(true);
  const uploadUrlsRef = useRef({});
  const attemptedUploadsRef = useRef(new Set());
  const uploadAbortRef = useRef(null);
  const localObjectUrlsRef = useRef(new Set());
  const streamingTextRef = useRef('');
  const streamRafRef = useRef(null);
  const affectionTimerRef = useRef(null);
  const actionTimerRef = useRef(null);
  const actionSeqRef = useRef(0);
  const affectionSeqRef = useRef(0);

  useEffect(() => {
    messagesRef.current = messages;
  }, [messages]);

  useEffect(() => {
    isLoadingMessagesRef.current = isLoadingMessages;
  }, [isLoadingMessages]);

  const handleExternalAudioStop = useCallback(() => {
    if (speechQueueRef.current) {
      speechQueueRef.current.cancel();
      speechQueueRef.current = null;
    }
    if (ttsAbortRef.current) {
      ttsAbortRef.current.abort();
      ttsAbortRef.current = null;
    }
    if (mountedRef.current) {
      setIsSpeechStreaming(false);
      setIsFetchingTTS(false);
    }
  }, []);

  const { startStream, isStreaming, error: sseError, clearError: clearSSEError, close } = useSSE();
  useEffect(() => {
    isStreamingRef.current = isStreaming;
  }, [isStreaming]);

  const handleAudioError = useCallback((msg) => {
    if (mountedRef.current && msg) {
      setChatError(msg);
    }
  }, []);

  const {
    playAudio,
    playAudioAndWait,
    speakText,
    speakTextAndWait,
    isSpeaking,
    isPlaying,
    playbackId,
    stopAll,
    analyserRef,
  } = useBackgroundAudio(character?.name, {
    onExternalStop: handleExternalAudioStop,
    onAudioError: handleAudioError,
  });
  const { emotion, analyze, reset: resetEmotion } = useSentiment();
  const { amplitudeRef, startSimulation, trackAnalyser, stopTracking } = useAvatarAudio();

  const activeError = chatError || sseError;

  const cancelStreamRaf = useCallback(() => {
    if (streamRafRef.current !== null) {
      cancelAnimationFrame(streamRafRef.current);
      streamRafRef.current = null;
    }
  }, []);

  const dismissError = useCallback(() => {
    setChatError(null);
    clearSSEError();
  }, [clearSSEError]);

  const stopTTSAndAudio = useCallback(() => {
    handleExternalAudioStop();
    stopAll();
  }, [handleExternalAudioStop, stopAll]);

  const revokeTrackedUrls = useCallback(() => {
    if (uploadAbortRef.current) {
      uploadAbortRef.current.abort();
      uploadAbortRef.current = null;
    }
    attemptedUploadsRef.current.clear();

    Object.values(uploadUrlsRef.current).forEach((blobUrl) => {
      URL.revokeObjectURL(blobUrl);
    });
    uploadUrlsRef.current = {};
    setUploadUrls({});

    localObjectUrlsRef.current.forEach((blobUrl) => {
      URL.revokeObjectURL(blobUrl);
    });
    localObjectUrlsRef.current.clear();
  }, []);

  // Manage pendingImage object URL cleanly so typing doesn't leak blobs
  useEffect(() => {
    if (!pendingImage) {
      setPendingPreviewUrl(null);
      return undefined;
    }
    const url = URL.createObjectURL(pendingImage);
    setPendingPreviewUrl(url);
    return () => {
      URL.revokeObjectURL(url);
    };
  }, [pendingImage]);

  // Toggle avatar visibility
  const toggleAvatar = useCallback(() => {
    const newVal = !showAvatar;
    setShowAvatar(newVal);
    setStoredItem('show_avatar', newVal);
  }, [showAvatar]);

  // Toggle avatar animation (pause to save compute)
  const toggleAvatarPause = useCallback(() => {
    const newVal = !avatarPaused;
    setAvatarPaused(newVal);
    setStoredItem('avatar_paused', newVal);
    if (newVal) stopTracking();
  }, [avatarPaused, stopTracking]);

  // Toggle Stage Mode (avatar-first live companion view that fills the app window)
  const toggleStageMode = useCallback(() => {
    if (stageMode) setStageHistoryOpen(false);
    onStageModeChange?.(!stageMode);
  }, [stageMode, onStageModeChange]);

  // The button that switched the view is gone afterwards, so hand focus to its counterpart.
  useEffect(() => {
    if (previousStageModeRef.current === stageMode) return;
    previousStageModeRef.current = stageMode;
    if (document.activeElement && document.activeElement !== document.body) return;
    (stageMode ? stageExitRef : stageEnterRef).current?.focus();
  }, [stageMode]);

  // Closing the drawer hides whatever was focused inside it.
  const closeStageHistory = useCallback(() => {
    const hadFocus = messagesContainerRef.current?.contains(document.activeElement);
    setStageHistoryOpen(false);
    if (hadFocus) stageHistoryBtnRef.current?.focus();
  }, []);

  const toggleBargeIn = useCallback(() => {
    const next = !bargeInEnabled;
    setBargeInEnabled(next);
    saveVoiceSetting('voice_barge_in', next);
  }, [bargeInEnabled]);

  // Keep barge-in toggle synced when changed in SettingsPanel or another tab
  useEffect(() => {
    const syncVoiceSettings = () => {
      setBargeInEnabled(loadVoiceSettings().bargeIn);
    };
    window.addEventListener(VOICE_SETTINGS_EVENT, syncVoiceSettings);
    window.addEventListener('storage', syncVoiceSettings);
    return () => {
      window.removeEventListener(VOICE_SETTINGS_EVENT, syncVoiceSettings);
      window.removeEventListener('storage', syncVoiceSettings);
    };
  }, []);

  // Escape closes Prompts drawer (in both Split View and Stage Mode), then Stage History, then exits Stage Mode
  useEffect(() => {
    if (!stageMode && !promptsOpen) return undefined;
    const handleEsc = (event) => {
      // A dialog or menu that this key press just closed has already claimed the event.
      if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing) return;
      if (document.querySelector('[role="dialog"]')) return;
      if (promptsOpen) {
        setPromptsOpen(false);
        promptsToggleRef.current?.focus();
      } else if (stageHistoryOpen) {
        closeStageHistory();
      } else if (stageMode) {
        toggleStageMode();
      }
    };
    window.addEventListener('keydown', handleEsc);
    return () => window.removeEventListener('keydown', handleEsc);
  }, [stageMode, promptsOpen, stageHistoryOpen, closeStageHistory, toggleStageMode]);

  // Fetch messages when character changes & abort previous streams/audio
  useEffect(() => {
    cancelStreamRaf();
    close();
    stopTTSAndAudio();
    revokeTrackedUrls();
    pendingVoiceRef.current = null;
    stageCaptionHeightRef.current = 0;
    if (stageCaptionBodyRef.current) stageCaptionBodyRef.current.scrollTop = 0;
    setMessages([]);
    streamingTextRef.current = '';
    setStreamingText('');
    setLiveAnnouncement('');
    setPendingImage(null);
    setChatError(null);
    if (affectionTimerRef.current !== null) {
      clearTimeout(affectionTimerRef.current);
      affectionTimerRef.current = null;
    }
    if (actionTimerRef.current !== null) {
      clearTimeout(actionTimerRef.current);
      actionTimerRef.current = null;
    }
    setRecentAffection(null);
    setModelEmotion(null);
    setAvatarAction(null);
    setPromptsOpen(false);
    setStageHistoryOpen(false);
    clearSSEError();
    resetEmotion();

    if (!characterId) {
      setIsLoadingMessages(false);
      return undefined;
    }

    setIsLoadingMessages(true);
    const controller = new AbortController();
    const fetchMessages = async () => {
      try {
        const res = await apiFetch(`/api/characters/${characterId}/messages?order=newest`, {
          signal: controller.signal,
        });
        if (res.ok) {
          const data = await res.json();
          const list = Array.isArray(data) ? data : data.messages || [];
          if (!controller.signal.aborted) {
            setMessages(list);
          }
        } else {
          const detail = await readErrorDetail(res, 'Could not load chat history');
          if (!controller.signal.aborted) {
            setChatError(detail);
          }
        }
      } catch (err) {
        if (err.name !== 'AbortError') {
          console.warn('Could not fetch messages:', err.message);
          setChatError(err.message || 'Could not load chat history');
        }
      } finally {
        if (!controller.signal.aborted) {
          setIsLoadingMessages(false);
        }
      }
    };

    fetchMessages();

    return () => {
      controller.abort();
    };
  }, [characterId, cancelStreamRaf, close, stopTTSAndAudio, revokeTrackedUrls, clearSSEError, resetEmotion]);

  // Cleanup tracked URLs and in-flight TTS requests on unmount
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      cancelStreamRaf();
      stopTTSAndAudio();
      revokeTrackedUrls();
      if (affectionTimerRef.current !== null) {
        clearTimeout(affectionTimerRef.current);
        affectionTimerRef.current = null;
      }
      if (actionTimerRef.current !== null) {
        clearTimeout(actionTimerRef.current);
        actionTimerRef.current = null;
      }
    };
  }, [cancelStreamRaf, stopTTSAndAudio, revokeTrackedUrls]);

  // Fetch authenticated /api/uploads/* images without aborting in-flight fetches on new messages
  useEffect(() => {
    const missingPaths = messages
      .map((m) => m.image_url)
      .filter(
        (u) =>
          typeof u === 'string' &&
          u.startsWith('/api/uploads/') &&
          !uploadUrlsRef.current[u] &&
          !attemptedUploadsRef.current.has(u)
      );

    if (missingPaths.length === 0) return;

    if (!uploadAbortRef.current) {
      uploadAbortRef.current = new AbortController();
    }
    const { signal } = uploadAbortRef.current;
    const uniquePaths = [...new Set(missingPaths)];

    uniquePaths.forEach(async (path) => {
      attemptedUploadsRef.current.add(path);
      try {
        const res = await apiFetch(path, { signal });
        if (!res.ok) return;
        const blob = await res.blob();
        if (signal.aborted) return;
        const objectUrl = URL.createObjectURL(blob);
        uploadUrlsRef.current[path] = objectUrl;
        setUploadUrls((prev) => ({ ...prev, [path]: objectUrl }));
      } catch (err) {
        if (err.name !== 'AbortError') {
          console.warn('Could not load uploaded image:', err.message);
        }
      }
    });
  }, [messages]);

  // Keep the newest message in view, unless someone scrolled up to read
  useEffect(() => {
    const el = messagesContainerRef.current;
    if (!el) return;
    if (stageMode && !stageHistoryOpen) {
      messagesHeightRef.current = 0; // A hidden list loses its position
      return;
    }
    const follow = shouldFollowChat({
      previousHeight: messagesHeightRef.current,
      scrollTop: el.scrollTop,
      clientHeight: el.clientHeight,
    });
    messagesHeightRef.current = el.scrollHeight;
    if (follow) el.scrollTop = el.scrollHeight;
  }, [messages, streamingText, stageMode, stageHistoryOpen]);

  // Keep Stage Mode live captions scrolled to the latest streamed line unless user scrolled up
  useEffect(() => {
    const el = stageCaptionBodyRef.current;
    if (!el || !stageMode || stageHistoryOpen) {
      stageCaptionHeightRef.current = 0;
      return;
    }
    if (!isStreaming) {
      stageCaptionHeightRef.current = el.scrollHeight;
      return;
    }
    const follow = shouldFollowChat({
      previousHeight: stageCaptionHeightRef.current,
      scrollTop: el.scrollTop,
      clientHeight: el.clientHeight,
    });
    stageCaptionHeightRef.current = el.scrollHeight;
    if (follow) el.scrollTop = el.scrollHeight;
  }, [streamingText, isStreaming, stageMode, stageHistoryOpen]);

  // Avatar lip sync during TTS (re-binds on playbackId when a new cloud clip starts).
  const avatarVisible = showAvatar || stageMode;
  useEffect(() => {
    if (!avatarVisible || avatarPaused || prefersReducedMotion) {
      stopTracking();
      return;
    }
    if (isPlaying && analyserRef?.current) {
      trackAnalyser(analyserRef.current);
    } else if (isSpeaking || isPlaying) {
      startSimulation();
    } else {
      stopTracking();
    }
  }, [avatarVisible, avatarPaused, prefersReducedMotion, isSpeaking, isPlaying, playbackId, startSimulation, trackAnalyser, stopTracking, analyserRef]);

  const speakResponse = useCallback(async (text, { force = false } = {}) => {
    const { tts, resolvedVoice, useCloudTTS } = resolveTTSConfig(character);
    if ((!tts.enabled && !force) || !text) return;

    handleExternalAudioStop();

    if (useCloudTTS) {
      const controller = new AbortController();
      ttsAbortRef.current = controller;
      if (mountedRef.current) setIsFetchingTTS(true);
      try {
        const result = await fetchCloudTTSAudio(text, {
          voice: resolvedVoice.voice,
          speed: tts.rate,
          signal: controller.signal,
        });
        if (result.aborted || controller.signal.aborted) return;
        if (result.ok) {
          await playAudio(result.blob, { signal: controller.signal });
          return;
        }
        if (mountedRef.current) {
          setChatError(`${result.detail}. Falling back to browser speech.`);
        }
      } catch (err) {
        if (err.name === 'AbortError' || controller.signal.aborted) return;
        console.warn('Cloud TTS error, falling back to browser TTS:', err);
        if (mountedRef.current) {
          setChatError('Cloud TTS failed. Falling back to browser speech.');
        }
      } finally {
        if (ttsAbortRef.current === controller) {
          ttsAbortRef.current = null;
        }
        if (mountedRef.current) setIsFetchingTTS(false);
      }
    }

    speakText(text, { rate: tts.rate, voiceURI: resolvedVoice.voiceURI });
  }, [character, handleExternalAudioStop, playAudio, speakText]);

  const stopGenerationInternal = useCallback(() => {
    cancelStreamRaf();
    close();
    stopTTSAndAudio();
    const partial = streamingTextRef.current;
    if (partial.trim()) {
      setMessages((prev) => [...prev, {
        id: `msg-${Date.now()}-partial`,
        role: 'assistant',
        content: partial,
        interrupted: true,
        timestamp: new Date().toISOString(),
      }]);
      setLiveAnnouncement(partial);
      streamingTextRef.current = '';
      setStreamingText('');
    }
  }, [cancelStreamRaf, close, stopTTSAndAudio]);

  const handleStopGenerating = useCallback(() => {
    stopGenerationInternal();
    inputRef.current?.focus();
  }, [stopGenerationInternal]);

  const handleBargeIn = useCallback(() => {
    if (isStreaming) {
      stopGenerationInternal();
    } else {
      stopTTSAndAudio();
    }
    setLiveAnnouncement('Interrupted. Listening…');
  }, [isStreaming, stopGenerationInternal, stopTTSAndAudio]);

  const handleSend = useCallback((overrideText = null) => {
    const text = typeof overrideText === 'string' ? overrideText.trim() : inputText.trim();
    if (!text && !pendingImage) return;
    if (!characterId || isStreaming || isLoadingMessages) return;

    dismissError();
    stopTTSAndAudio();
    cancelStreamRaf();
    setLiveAnnouncement('');
    setPromptsOpen(false);
    setModelEmotion(null);
    if (actionTimerRef.current !== null) {
      clearTimeout(actionTimerRef.current);
      actionTimerRef.current = null;
    }
    setAvatarAction(null);

    let localImageUrl = null;
    if (pendingImage) {
      localImageUrl = URL.createObjectURL(pendingImage);
      localObjectUrlsRef.current.add(localImageUrl);
    }

    const userMessage = {
      id: `msg-${Date.now()}`,
      role: 'user',
      content: text,
      image_url: localImageUrl,
      timestamp: new Date().toISOString(),
    };
    messagesHeightRef.current = 0; // Show the sent message, even to someone who scrolled up
    stageCaptionHeightRef.current = 0;
    if (stageCaptionBodyRef.current) stageCaptionBodyRef.current.scrollTop = 0;
    // The server saves the greeting as the first message once this one is answered.
    const greeting = isLoadingMessages ? '' : (character?.greeting || '').trim();
    setMessages((prev) => [
      ...(prev.length === 0 && greeting
        ? [{ id: 'greeting', role: 'assistant', content: greeting, timestamp: userMessage.timestamp }]
        : prev),
      userMessage,
    ]);
    if (typeof overrideText !== 'string') setInputText('');
    streamingTextRef.current = '';
    setStreamingText('');
    if (inputRef.current) inputRef.current.style.height = 'auto';

    let url = '/api/chat';
    let payload = { character_id: characterId, message: text, stream_format: 'json' };

    if (pendingImage) {
      const formData = new FormData();
      formData.append('message', text || "What's in this image?");
      formData.append('character_id', String(characterId));
      formData.append('stream_format', 'json');
      formData.append('file', pendingImage);
      setPendingImage(null);
      url = '/api/chat/image';
      payload = formData;
    }

    let accumulated = '';
    let pdfIds = [];
    let affectionUpdate = null;
    let receivedModelEmotion = false;

    const { tts, resolvedVoice, useCloudTTS } = resolveTTSConfig(character);
    const shouldStreamTTS = tts.enabled && (useCloudTTS ? tts.streamCloud : tts.streamBrowser);

    let speechSplitter = null;
    let speechQueue = null;
    let cloudStreamDisabled = false;
    let cloudFallbackNotified = false;
    if (shouldStreamTTS) {
      speechSplitter = createSentenceStreamSplitter({
        minChars: useCloudTTS ? 60 : 18,
        maxChars: 240,
      });
      speechQueue = createSpeechQueue({
        prepareSegment: useCloudTTS
          ? async (sentence, signal) => {
              if (cloudStreamDisabled) {
                return { type: 'browser', text: sentence };
              }
              try {
                const result = await fetchCloudTTSAudio(sentence, {
                  voice: resolvedVoice.voice,
                  speed: tts.rate,
                  signal,
                });
                if (result.aborted || signal?.aborted) return null;
                if (result.ok) {
                  return { type: 'audio', blob: result.blob };
                }
                if (result.disableCloudStream) {
                  cloudStreamDisabled = true;
                }
                if (!cloudFallbackNotified && mountedRef.current) {
                  cloudFallbackNotified = true;
                  setChatError(`${result.detail}. Falling back to browser speech.`);
                }
                return { type: 'browser', text: sentence };
              } catch (err) {
                if (err.name === 'AbortError' || signal?.aborted) return null;
                console.warn('Streamed Cloud TTS error, falling back to browser TTS:', err);
                if (!cloudFallbackNotified && mountedRef.current) {
                  cloudFallbackNotified = true;
                  setChatError('Cloud TTS failed. Falling back to browser speech.');
                }
                return { type: 'browser', text: sentence };
              }
            }
          : null,
        speakSegment: async (sentence, prepared, signal) => {
          if (signal?.aborted) return;
          if (prepared && prepared.type === 'audio' && prepared.blob) {
            await playAudioAndWait(prepared.blob, { signal });
            return;
          }
          const spokenText = (prepared && prepared.text) || sentence;
          if (!spokenText) return;
          await speakTextAndWait(spokenText, {
            rate: tts.rate,
            voiceURI: resolvedVoice.voiceURI,
            interrupt: false,
            signal,
          });
        },
        onStateChange: (active) => {
          if (mountedRef.current) {
            setIsSpeechStreaming(active);
          }
        },
      });
      speechQueueRef.current = speechQueue;
    }

    startStream(
      url,
      payload,
      (chunk) => {
        if (chunk.pdfIds) {
          pdfIds = chunk.pdfIds;
          return;
        }
        if (chunk.emotion) {
          if (chunk.emotion.character_id === characterId) {
            receivedModelEmotion = true;
            resetEmotion();
            setModelEmotion(chunk.emotion.emotion);
            if (chunk.emotion.action) {
              if (actionTimerRef.current !== null) {
                clearTimeout(actionTimerRef.current);
              }
              actionSeqRef.current += 1;
              setAvatarAction({ name: chunk.emotion.action, key: actionSeqRef.current });
              actionTimerRef.current = setTimeout(() => {
                actionTimerRef.current = null;
                setAvatarAction(null);
              }, 1800);
            }
          }
          return;
        }
        if (chunk.affection) {
          affectionUpdate = chunk.affection;
          onRelationshipUpdate?.(chunk.affection.character_id, chunk.affection);
          if (chunk.affection.delta !== 0 || chunk.affection.leveled_up) {
            if (affectionTimerRef.current !== null) {
              clearTimeout(affectionTimerRef.current);
            }
            affectionSeqRef.current += 1;
            setRecentAffection({
              characterId: chunk.affection.character_id,
              delta: chunk.affection.delta,
              leveledUp: chunk.affection.leveled_up,
              key: affectionSeqRef.current,
            });
            affectionTimerRef.current = setTimeout(() => {
              affectionTimerRef.current = null;
              setRecentAffection(null);
            }, 5000);
          }
          return;
        }
        const deltaText = chunk.text ?? '';
        accumulated += deltaText;
        streamingTextRef.current = accumulated;
        if (
          speechSplitter &&
          speechQueue &&
          speechQueueRef.current === speechQueue &&
          deltaText
        ) {
          const readySentences = speechSplitter.feed(deltaText);
          for (const sentence of readySentences) {
            speechQueue.enqueue(sentence);
          }
        }
        if (streamRafRef.current === null) {
          streamRafRef.current = requestAnimationFrame(() => {
            streamRafRef.current = null;
            setStreamingText(streamingTextRef.current);
          });
        }
      },
      () => {
        cancelStreamRaf();
        if (accumulated || pdfIds.length > 0) {
          setMessages((prev) => [...prev, {
            id: `msg-${Date.now()}-resp`,
            role: 'assistant',
            content: accumulated,
            pdf_ids: pdfIds,
            timestamp: new Date().toISOString(),
          }]);
        }
        if (accumulated) {
          const levelNote = affectionUpdate?.leveled_up
            ? ` Relationship leveled up to Level ${affectionUpdate.affection_level} ${affectionUpdate.affection_label}.`
            : '';
          setLiveAnnouncement(`${accumulated}${levelNote}`);
          if (!receivedModelEmotion) {
            analyze(accumulated);
          }
          if (speechSplitter && speechQueue) {
            if (speechQueueRef.current === speechQueue) {
              const remaining = speechSplitter.flush();
              for (const sentence of remaining) {
                speechQueue.enqueue(sentence);
              }
            }
          } else {
            speakResponse(accumulated);
          }
        }
        streamingTextRef.current = '';
        setStreamingText('');
      },
      {
        onError: () => {
          cancelStreamRaf();
          stopTTSAndAudio();
          const partial = streamingTextRef.current;
          if (partial.trim()) {
            setMessages((prev) => [...prev, {
              id: `msg-${Date.now()}-partial`,
              role: 'assistant',
              content: partial,
              interrupted: true,
              timestamp: new Date().toISOString(),
            }]);
            streamingTextRef.current = '';
            setStreamingText('');
          }
        },
      }
    );
  }, [
    inputText,
    pendingImage,
    character,
    characterId,
    isLoadingMessages,
    isStreaming,
    dismissError,
    stopTTSAndAudio,
    cancelStreamRaf,
    startStream,
    speakResponse,
    playAudioAndWait,
    speakTextAndWait,
    analyze,
    resetEmotion,
    onRelationshipUpdate,
  ]);

  // Chips disappear once used, so a keyboard user would lose their place in the page.
  const handleStarterChip = (event, prompt) => {
    handleSend(prompt);
    if (event.detail === 0) inputRef.current?.focus();
  };

  // The caption's Listen button goes away while speaking, for the same reason.
  const handleCaptionListen = (event, text) => {
    speakResponse(text, { force: true });
    if (event.detail === 0) inputRef.current?.focus();
  };

  const handleKeyDown = (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      handleSend();
    }
  };

  const handleInput = (e) => {
    setInputText(e.target.value);
    const el = e.target;
    el.style.height = 'auto';
    el.style.height = Math.min(el.scrollHeight, 150) + 'px';
  };

  const handleVoiceMessage = useCallback((text, { mayContainEcho = false } = {}) => {
    let ownWords = text;
    if (mayContainEcho) {
      const currentMessages = messagesRef.current;
      let lastReply = character?.greeting || '';
      for (let i = currentMessages.length - 1; i >= 0; i -= 1) {
        if (currentMessages[i].role === 'assistant') {
          lastReply = currentMessages[i].content || '';
          break;
        }
      }
      ownWords = removeCompanionEcho(text, lastReply);
    }
    if (!ownWords) return;
    if (isStreamingRef.current || isLoadingMessagesRef.current) {
      pendingVoiceRef.current = ownWords;
      return;
    }
    handleSend(ownWords);
  }, [character, handleSend]);

  useEffect(() => {
    if (isStreaming || isLoadingMessages || !characterId || !pendingVoiceRef.current) return;
    const queued = pendingVoiceRef.current;
    pendingVoiceRef.current = null;
    handleSend(queued);
  }, [isStreaming, isLoadingMessages, characterId, handleSend]);

  const handleImageSelect = useCallback((file) => { setPendingImage(file); }, []);

  const resolveImageSrc = (imageUrl) => {
    if (!imageUrl) return null;
    if (imageUrl.startsWith('/api/uploads/')) {
      return uploadUrls[imageUrl] || null;
    }
    return imageUrl;
  };

  const isAISpeaking = isSpeaking || isPlaying || isSpeechStreaming || isFetchingTTS;
  const effectiveAvatarUrl = character?.avatar_3d_url || character?.avatar_url || null;
  const avatarKind = classifyAvatarUrl(effectiveAvatarUrl);
  const is2DPortraitAvatar = avatarKind === 'image';
  const effectiveAvatarPaused = avatarPaused || prefersReducedMotion;
  const assistantAvatarLabel = character?.avatar_emoji || character?.name?.charAt(0) || 'A';
  const activeEmotion = modelEmotion || emotion;
  const greetingText = typeof character?.greeting === 'string' ? character.greeting.trim() : '';
  const starterChips = getEffectiveStarterPrompts(character);
  const relationship = character?.companion_mode
    ? normalizeRelationship(character.relationship)
    : null;
  const stageAffectionDelta =
    recentAffection && recentAffection.characterId === character?.id
      ? recentAffection
      : null;

  const isLoadingConversation = isLoadingMessages || (isLoadingCharacters && !character);
  const stageCaption = getStageCaption({
    messages,
    isStreaming,
    streamingText,
    greeting: greetingText,
  });
  const stageCaptionCanSpeak = Boolean(!isStreaming && !isLoadingConversation && stageCaption.text.trim());
  // Stage Mode hides the sidebar, so it cannot be the place to look.
  const chooseCharacterHint = stageMode
    ? 'Exit Stage to choose a character.'
    : 'Choose a character from the sidebar to start chatting.';

  return (
    <div
      className={`chat-area ${stageMode ? 'chat-area-stage' : ''}`}
      data-active-emotion={activeEmotion}
      data-stage-mode={stageMode ? 'true' : 'false'}
    >
      {activeError && (
        <div className="error-banner" role="alert">
          <span>{activeError}</span>
          <button
            type="button"
            className="error-banner-close"
            onClick={dismissError}
            aria-label="Dismiss error"
            title="Dismiss"
          >
            <X size={16} />
          </button>
        </div>
      )}

      <div className="sr-only" role="status" aria-live="polite" aria-atomic="true">
        {liveAnnouncement}
      </div>

      {!stageMode && character?.companion_mode && (
        <CompanionMeter
          key={character.id}
          character={character}
          recentUpdate={recentAffection}
        />
      )}

      <div className="chat-with-avatar">
        {/* Split-view avatar visibility & Stage Mode controls */}
        {!stageMode && (
          <div className="avatar-view-controls">
            <button
              type="button"
              className="avatar-toggle-btn"
              onClick={toggleAvatar}
              title={showAvatar ? 'Hide avatar' : 'Show avatar'}
              aria-label={showAvatar ? 'Hide avatar' : 'Show avatar'}
            >
              {showAvatar ? <EyeOff size={16} aria-hidden="true" /> : <Eye size={16} aria-hidden="true" />}
            </button>
            <button
              ref={stageEnterRef}
              type="button"
              className="avatar-stage-btn"
              onClick={toggleStageMode}
              title="Enter Stage Mode (fills the window)"
              aria-label="Enter Stage Mode"
            >
              <Maximize2 size={15} aria-hidden="true" />
              <span className="avatar-stage-btn-label">Stage</span>
            </button>
          </div>
        )}

        {/* Avatar Panel — stays mounted across Split View & Stage Mode so 3D WebGL never reloads */}
        {avatarVisible && (
          <div className="avatar-panel">
            {stageMode && <div className="stage-mood-backdrop" aria-hidden="true" />}
            <HumanAvatar3D
              emotion={activeEmotion}
              action={avatarAction}
              amplitudeRef={amplitudeRef}
              isStreaming={isStreaming}
              isPaused={avatarPaused}
              isCompanion={Boolean(character?.companion_mode)}
              stageMode={stageMode}
              characterName={character?.name}
              avatarUrl={effectiveAvatarUrl}
            />
            {stageMode && <div className="stage-bottom-scrim" aria-hidden="true" />}
            {!stageMode && (
              <div className="avatar-footer">
                <div className="avatar-info">
                  <span className="avatar-name">{character?.name || 'AI'}</span>
                  <span className="avatar-emotion">
                    {activeEmotion}
                    {avatarAction?.name ? ` · ${avatarAction.name}` : ''}
                  </span>
                  {!is2DPortraitAvatar && (
                    <span className="avatar-zoom-hint">
                      Scroll = zoom · Right-drag = pan · Left-drag = rotate
                    </span>
                  )}
                </div>
                <button
                  type="button"
                  className="avatar-pause-btn"
                  onClick={toggleAvatarPause}
                  disabled={prefersReducedMotion}
                  aria-label={
                    prefersReducedMotion
                      ? 'Avatar animation paused by system reduced motion preference'
                      : effectiveAvatarPaused
                        ? 'Resume avatar animation'
                        : 'Pause avatar animation'
                  }
                  title={
                    prefersReducedMotion
                      ? 'Paused (system Reduced Motion is enabled)'
                      : effectiveAvatarPaused
                        ? 'Resume animation'
                        : 'Pause animation (save compute)'
                  }
                >
                  {prefersReducedMotion || !effectiveAvatarPaused ? (
                    <Pause size={14} aria-hidden="true" />
                  ) : (
                    <Play size={14} aria-hidden="true" />
                  )}
                  {prefersReducedMotion ? 'Reduced motion' : effectiveAvatarPaused ? 'Resume' : 'Pause'}
                </button>
              </div>
            )}
          </div>
        )}

        {/* Stage Mode Floating Top HUD */}
        {stageMode && (
          <div className="stage-top-bar">
            <div className="stage-identity-pill">
              <h1 className="stage-char-name">{character?.name || 'AI Companion'}</h1>
              <span className="stage-emotion-pill">
                {activeEmotion}
                {avatarAction?.name ? ` · ${avatarAction.name}` : ''}
              </span>
              {relationship && (
                <span
                  className="stage-level-pill"
                  title={`Affection ${relationship.affection_score}/100`}
                >
                  Lv.{relationship.affection_level} · {relationship.affection_label}
                  {stageAffectionDelta && stageAffectionDelta.delta !== 0 && (
                    <span
                      key={stageAffectionDelta.key}
                      className={`stage-delta-badge ${stageAffectionDelta.delta > 0 ? 'positive' : 'negative'}`}
                    >
                      {stageAffectionDelta.delta > 0
                        ? `+${stageAffectionDelta.delta}`
                        : stageAffectionDelta.delta}
                    </span>
                  )}
                </span>
              )}
            </div>

            <div className="stage-controls">
              <button
                ref={stageHistoryBtnRef}
                type="button"
                className={`stage-ctrl-btn ${stageHistoryOpen ? 'active' : ''}`}
                onClick={() => setStageHistoryOpen((prev) => !prev)}
                aria-expanded={stageHistoryOpen}
                aria-controls="stage-history-panel"
                aria-label="Conversation history"
                title={stageHistoryOpen ? 'Hide conversation history' : 'Show conversation history'}
              >
                <MessageSquare size={15} aria-hidden="true" />
                <span className="stage-ctrl-label">History</span>
                {messages.length > 0 && (
                  <span className="stage-count-badge">{messages.length}</span>
                )}
              </button>
              <button
                type="button"
                className={`stage-ctrl-btn ${bargeInEnabled ? 'active' : ''}`}
                onClick={toggleBargeIn}
                aria-pressed={bargeInEnabled}
                aria-label="Voice barge-in"
                title={bargeInEnabled ? 'Voice barge-in is on (speak to interrupt)' : 'Voice barge-in is off'}
              >
                <Zap size={15} aria-hidden="true" />
                <span className="stage-ctrl-label">Barge-in</span>
              </button>
              <button
                type="button"
                className="stage-ctrl-btn"
                onClick={toggleAvatarPause}
                disabled={prefersReducedMotion}
                aria-label={
                  prefersReducedMotion
                    ? 'Avatar animation paused by system reduced motion preference'
                    : effectiveAvatarPaused
                      ? 'Resume avatar animation'
                      : 'Pause avatar animation'
                }
                title={
                  prefersReducedMotion
                    ? 'Paused (system Reduced Motion is enabled)'
                    : effectiveAvatarPaused
                      ? 'Resume animation'
                      : 'Pause animation'
                }
              >
                {prefersReducedMotion || !effectiveAvatarPaused ? (
                  <Pause size={15} aria-hidden="true" />
                ) : (
                  <Play size={15} aria-hidden="true" />
                )}
                <span className="stage-ctrl-label">
                  {prefersReducedMotion ? 'Reduced' : effectiveAvatarPaused ? 'Resume' : 'Pause'}
                </span>
              </button>
              {onOpenSettings && (
                <button
                  type="button"
                  className="stage-ctrl-btn"
                  onClick={onOpenSettings}
                  aria-label="Settings"
                  title="Settings"
                >
                  <Settings size={15} aria-hidden="true" />
                  <span className="stage-ctrl-label">Settings</span>
                </button>
              )}
              <button
                ref={stageExitRef}
                type="button"
                className="stage-ctrl-btn stage-exit-btn"
                onClick={toggleStageMode}
                aria-label="Exit Stage Mode"
                title="Exit Stage Mode (Esc)"
              >
                <Minimize2 size={15} aria-hidden="true" />
                <span className="stage-ctrl-label">Exit</span>
              </button>
            </div>
          </div>
        )}

        {/* Chat Messages — full column in Split View, collapsible frosted History Drawer in Stage Mode */}
        <div
          id={stageMode ? 'stage-history-panel' : undefined}
          ref={messagesContainerRef}
          tabIndex={0}
          className={`chat-messages ${stageMode ? 'stage-history-drawer' : ''}`}
          role="region"
          aria-label="Conversation history"
          hidden={stageMode && !stageHistoryOpen}
        >
          {stageMode && (
            <div className="stage-history-header">
              <span className="stage-history-title">Conversation History</span>
              <button
                type="button"
                className="icon-btn stage-history-close"
                onClick={closeStageHistory}
                aria-label="Close conversation history"
                title="Close history"
              >
                <X size={16} aria-hidden="true" />
              </button>
            </div>
          )}
          {(isLoadingMessages || (isLoadingCharacters && !character)) && (
            <div className="chat-empty" role="status" aria-live="polite">
              <p className="chat-empty-subtitle">
                {isLoadingCharacters && !character ? 'Loading characters…' : 'Loading conversation…'}
              </p>
            </div>
          )}

          {!isLoadingMessages && !(isLoadingCharacters && !character) && messages.length === 0 && !isStreaming && (
            <div className="chat-empty">
              <div className="chat-empty-icon" aria-hidden="true">
                <MessageSquare size={36} />
              </div>
              <h2 className="chat-empty-title">
                {character
                  ? `Chat with ${character.name}`
                  : hasCharactersError
                    ? 'Characters Unavailable'
                    : 'Select a Character'}
              </h2>
              <p className="chat-empty-subtitle">
                {character
                  ? character.description || 'Start a conversation to begin.'
                  : hasCharactersError
                    ? 'Could not load characters. Use Retry above to try again.'
                    : chooseCharacterHint}
              </p>

              {character && greetingText && (
                <div className="chat-greeting-card" role="region" aria-label={`${character.name} greeting`}>
                  <div className="chat-greeting-header">
                    <span className="chat-greeting-avatar" aria-hidden="true">
                      {assistantAvatarLabel}
                    </span>
                    <span className="chat-greeting-name">{character.name}</span>
                    <button
                      type="button"
                      className="chat-greeting-listen-btn"
                      onClick={() => speakResponse(greetingText, { force: true })}
                      disabled={isFetchingTTS}
                      aria-label={`Listen to ${character.name}'s greeting`}
                      title="Listen to greeting"
                    >
                      {isFetchingTTS ? <Loader size={14} className="spin" aria-hidden="true" /> : <Volume2 size={14} aria-hidden="true" />}
                      {isFetchingTTS ? ' Loading…' : ' Listen'}
                    </button>
                  </div>
                  <div className="chat-greeting-body">
                    {renderMessageContent(greetingText)}
                  </div>
                </div>
              )}

              {character && (
                <StarterChipsList
                  prompts={starterChips}
                  className="starter-chips starter-chips-empty"
                  disabled={isStreaming}
                  onSelect={handleStarterChip}
                />
              )}
            </div>
          )}

          {messages.map((msg) => (
            <MessageRow
              key={msg.id}
              msg={msg}
              imgSrc={resolveImageSrc(msg.image_url)}
              avatarLabel={msg.role === 'user' ? 'Y' : assistantAvatarLabel}
              characterName={character?.name}
            />
          ))}

          {isStreaming && streamingText.trim() && (
            <div className="message message-assistant">
              <div className="message-avatar" aria-hidden="true">
                {assistantAvatarLabel}
              </div>
              <div>
                <div className="message-content">
                  <span className="sr-only">{character?.name || 'Assistant'}: </span>
                  {renderMessageContent(streamingText)}
                  <span className="streaming-cursor" aria-hidden="true" />
                </div>
              </div>
            </div>
          )}

          {isStreaming && !streamingText.trim() && (
            <div className="message message-assistant" role="status" aria-live="polite">
              <div className="message-avatar" aria-hidden="true">
                {assistantAvatarLabel}
              </div>
              <span className="sr-only">
                {character ? `${character.name} is typing…` : 'Assistant is typing…'}
              </span>
              <div className="typing-indicator" aria-hidden="true">
                <div className="typing-dot" />
                <div className="typing-dot" />
                <div className="typing-dot" />
              </div>
            </div>
          )}

        </div>

        {/* Transparent spacer so pointer drag/wheel orbits the 3D avatar when History is closed */}
        {stageMode && !stageHistoryOpen && <div className="stage-canvas-spacer" aria-hidden="true" />}
      </div>

      {/* Input Area — pinned below messages in Split View, frosted floating dock in Stage Mode */}
      <div className="chat-input-area">
        {/* Stage Mode Floating Live Captions & Empty Quick Prompts */}
        {stageMode && !stageHistoryOpen && (
          <div className="stage-caption-dock">
            <div className="stage-caption-card" role="region" aria-label="Live companion captions">
              <div className="stage-caption-header">
                <span className="stage-caption-speaker">
                  {character?.name || (hasCharactersError ? 'Characters Unavailable' : 'Select a Character')}
                </span>
                <div className="stage-caption-actions">
                  {stageCaption.interrupted && (
                    <span className="message-interrupted-badge">Interrupted</span>
                  )}
                  {isMicListening && (
                    <span className="stage-live-pill listening" role="status">
                      <Mic size={12} aria-hidden="true" />
                      {isStreaming || isAISpeaking
                        ? bargeInEnabled
                          ? 'Barge-in ready'
                          : 'Mic paused'
                        : 'Listening'}
                    </span>
                  )}
                  {stageCaptionCanSpeak && !isAISpeaking && (
                    <button
                      type="button"
                      className="stage-caption-listen-btn"
                      onClick={(event) => handleCaptionListen(event, stageCaption.text)}
                      aria-label={`Listen to ${character?.name || 'companion'}'s reply`}
                      title="Speak caption aloud"
                    >
                      <Volume2 size={14} aria-hidden="true" />
                      <span>Listen</span>
                    </button>
                  )}
                </div>
              </div>

              {stageCaption.userEcho && (
                <p className="stage-caption-user-echo" title={stageCaption.userEcho}>
                  You: {stageCaption.userEcho}
                </p>
              )}

              <div
                ref={stageCaptionBodyRef}
                tabIndex={0}
                role="region"
                aria-label="Caption text"
                className="stage-caption-body scrollbar-custom"
              >
                {isLoadingConversation ? (
                  <p className="stage-caption-muted" role="status" aria-live="polite">
                    {isLoadingCharacters && !character ? 'Loading characters…' : 'Loading conversation…'}
                  </p>
                ) : isStreaming && streamingText.trim() ? (
                  <div className="stage-caption-text">
                    {renderMessageContent(streamingText)}
                    <span className="streaming-cursor" aria-hidden="true" />
                  </div>
                ) : isStreaming ? (
                  <div role="status" aria-live="polite">
                    <span className="sr-only">
                      {character ? `${character.name} is typing…` : 'Assistant is typing…'}
                    </span>
                    <div className="typing-indicator" aria-hidden="true">
                      <div className="typing-dot" />
                      <div className="typing-dot" />
                      <div className="typing-dot" />
                    </div>
                  </div>
                ) : stageCaption.text || stageCaption.pdfIds.length > 0 ? (
                  <div className="stage-caption-text">
                    {renderMessageContent(stageCaption.text)}
                    <PdfAttachmentsList pdfIds={stageCaption.pdfIds} />
                  </div>
                ) : (
                  <p className="stage-caption-muted">
                    {stageCaption.unanswered
                      ? 'No reply yet.'
                      : character
                        ? character.description || 'Tap the mic or type below to talk.'
                        : hasCharactersError
                          ? 'Could not load characters. Use Retry above to try again.'
                          : chooseCharacterHint}
                  </p>
                )}
              </div>
            </div>

            {character && !isLoadingConversation && messages.length === 0 && !isStreaming && (
              <StarterChipsList
                prompts={starterChips}
                className="starter-chips stage-starter-chips"
                disabled={isStreaming}
                onSelect={handleStarterChip}
              />
            )}
          </div>
        )}

        {isAISpeaking && (
          <div className="audio-status-bar animate-fade-in">
            <span className="audio-status-label" role="status" aria-live="polite">
              {isFetchingTTS && !isSpeaking && !isPlaying
                ? 'Loading speech…'
                : character
                  ? `${character.name} is speaking…`
                  : 'Speaking…'}
              {isMicListening && bargeInEnabled ? ' (speak to interrupt)' : ''}
            </span>
            <button
              type="button"
              className="audio-stop-btn"
              onClick={() => {
                stopTTSAndAudio();
                inputRef.current?.focus();
              }}
              title="Stop speaking"
            >
              <VolumeX size={14} aria-hidden="true" /> Stop Audio
            </button>
          </div>
        )}

        {pendingImage && pendingPreviewUrl && (
          <div className="chat-input-preview animate-fade-in">
            <img
              src={pendingPreviewUrl}
              alt="Preview"
              className="image-preview-thumb"
            />
            <button
              type="button"
              className="image-preview-remove"
              onClick={() => {
                setPendingImage(null);
                inputRef.current?.focus();
              }}
              title="Remove image"
              aria-label="Remove image"
            >✕</button>
          </div>
        )}

        {character && messages.length > 0 && starterChips.length > 0 && (
          <div className="chat-prompts-bar">
            <button
              ref={promptsToggleRef}
              type="button"
              className="chat-prompts-toggle"
              aria-expanded={promptsOpen}
              aria-controls="chat-prompts-drawer"
              onClick={() => setPromptsOpen((prev) => !prev)}
            >
              <Sparkles size={13} aria-hidden="true" />
              <span>Prompts</span>
              {promptsOpen ? (
                <ChevronUp size={14} aria-hidden="true" />
              ) : (
                <ChevronDown size={14} aria-hidden="true" />
              )}
            </button>
            <div
              id="chat-prompts-drawer"
              className="chat-prompts-drawer"
              hidden={!promptsOpen}
            >
              <StarterChipsList
                prompts={starterChips}
                className="starter-chips"
                disabled={isStreaming}
                onSelect={handleStarterChip}
              />
            </div>
          </div>
        )}

        <div className="chat-input-row">
          <ImageCapture onImageSelect={handleImageSelect} disabled={!characterId || isStreaming} />
          <div className="chat-input-wrapper">
            <textarea
              ref={inputRef}
              className="chat-input"
              aria-label="Message input"
              placeholder={character ? `Message ${character.name}...` : 'Select a character to start...'}
              value={inputText}
              onChange={handleInput}
              onKeyDown={handleKeyDown}
              rows={1}
              disabled={!characterId}
            />
          </div>
          <VoiceRecorder
            onVoiceMessage={handleVoiceMessage}
            onError={setChatError}
            isStreaming={isStreaming}
            isAISpeaking={isAISpeaking}
            isCompanionAudible={isSpeaking || isPlaying}
            bargeInEnabled={bargeInEnabled}
            onBargeIn={handleBargeIn}
            onListeningChange={setIsMicListening}
            disabled={!characterId}
            characterId={characterId}
            focusOnOpen={focusVoice}
          />
          {isStreaming ? (
            <button
              type="button"
              className="stop-btn"
              onClick={handleStopGenerating}
              title="Stop generating"
              aria-label="Stop generating"
            >
              <Square size={15} /> Stop
            </button>
          ) : (
            <button
              type="button"
              className="send-btn"
              onClick={() => handleSend()}
              disabled={(!inputText.trim() && !pendingImage) || !characterId || isLoadingMessages}
              title={isLoadingMessages ? 'Loading conversation…' : 'Send message'}
              aria-label="Send message"
            >
              <Send size={20} />
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
