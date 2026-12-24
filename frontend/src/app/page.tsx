"use client";
import { apiFetch, parseUIEvent } from '@/i18n/api';

import { getFormatLocale } from '@/i18n/core';

import { t as uiText } from '@/i18n/core';
import { useLocale } from '@/i18n/useLocale';


import { useState, useRef, useEffect, ChangeEvent, useCallback, useMemo, memo, ReactNode, useSyncExternalStore } from 'react';
import ReactMarkdown, { defaultUrlTransform, Components } from 'react-markdown';
import type { PluggableList } from 'unified';
import remarkBreaks from 'remark-breaks';
import remarkGfm from 'remark-gfm';
import rehypeRaw from 'rehype-raw';
import rehypeSanitize, { defaultSchema } from 'rehype-sanitize';
import styles from './page.module.css';
import Sidebar from '@/components/Sidebar';
import ChatOptions from '@/components/ChatOptions';
import ChatInput, { type ChatInputHandle } from '@/components/ChatInput';
import ToolModeSelector, { TOOL_MODE_SELECTED } from '@/components/ToolModeSelector';
import { buildPreSpellsFromUI } from '@/lib/preSpells';
import { describeChatProgress, progressTextForStatusEvent, type ChatProgressParams, type ChatProgressPhase } from '@/lib/chatProgress';
import { buildPollUrl, buildPollingCursor, resolveChatViewTarget, type PollingCursor } from '@/lib/chatPolling';
import { formatCost } from '@/lib/formatCost';
import { prepareMessageMarkdown } from '@/lib/messageMarkdown';
import SaiverseMarkdownImage from '@/components/SaiverseMarkdownImage';
import { rehypeBodyEmote } from '@/lib/rehypeBodyEmote';
import { fetchAllTableRows } from '@/lib/dbTable';
import { SHUTDOWN_STARTED_EVENT, UPDATE_STARTED_EVENT, isStableCaughtUp, requestChannelSwitch } from '@/lib/releaseChannel';
import RightSidebar from '@/components/RightSidebar';
import RoomView from '@/components/RoomView';
import { useBuildingDetails } from '@/lib/useBuildingDetails';
import { useRightSidebarBesideWidth, useRoomViewColumn, useRoomViewOverlayWidth } from '@/lib/roomViewPlacement';
import { useRoomViewAutoSwitch } from '@/lib/useRoomViewAutoSwitch';
import { useRoomViewAutoSwitchSetting } from '@/lib/useRoomViewAutoSwitchSetting';
import { useRoomViewLiveMirror } from '@/lib/useRoomViewLiveMirror';
import { USER_SCROLL_KEYS, isUserScrollInputActive, nextScrolledBack, resolveRoomViewSpeakerId, resolveRoomViewVoicedId } from '@/lib/roomViewAutoSwitch';
import { getPlayingAudioMessageId, getPlayingAudioMessageIdServerSnapshot, subscribeAudioPlayback } from '@/lib/clientActions/playAudio';
import { getVoicedMessageId, getVoicedMessageIdServerSnapshot, subscribeVoicePlayback } from '@/lib/voiceLevelMeter';
import CityMap from '@/components/CityMap';
import cityMapStyles from '@/components/CityMap.module.css';
import PeopleModal from '@/components/PeopleModal';
import TutorialWizard from '@/components/tutorial/TutorialWizard';
import SaiverseLink from '@/components/SaiverseLink';
import ItemReferenceModal from '@/components/ItemReferenceModal';
import ContextPreviewModal, { ContextPreviewData } from '@/components/ContextPreviewModal';
import VoiceCallModal from '@/components/VoiceCallModal';
import PlaybookPermissionDialog, { PermissionRequestData } from '@/components/PlaybookPermissionDialog';
import SpellConfirmDialog, { SpellConfirmData } from '@/components/SpellConfirmDialog';
import ChronicleConfirmDialog, { ChronicleConfirmData } from '@/components/ChronicleConfirmDialog';
import ModalOverlay from '@/components/common/ModalOverlay';
import { Send, Plus, Paperclip, Eye, X, Info, Users, Menu, Copy, Check, SlidersHorizontal, ChevronDown, AlertTriangle, ArrowUpCircle, Loader, Power, RefreshCw, Square, Bell, Map as MapIcon, CornerDownRight, RotateCcw, Undo2, Image as ImageIcon, MessagesSquare } from 'lucide-react';
import { shouldShowMovementMessage } from '@/lib/movementNotices';
import { useMovementNoticeSettings } from '@/hooks/useMovementNoticeSettings';
import { useMovementNoticeAutoScroll } from '@/hooks/useMovementNoticeAutoScroll';
import { useActivityTracker } from '@/hooks/useActivityTracker';
import { useAddonEvents } from '@/hooks/useAddonEvents';
import { useRuntimeAlerts } from '@/hooks/useRuntimeAlerts';
import RuntimeAlertCards from '@/components/RuntimeAlertCards';
import { useActiveClientTab } from '@/hooks/useActiveClientTab';
import { useClientActions } from '@/hooks/useClientActions';
import { ActiveClientIndicator } from '@/components/ActiveClientIndicator';
import AddonBubbleButtons, { BubbleButtonDef } from '@/components/AddonBubbleButtons';
import PhaseWorkDetails from '@/components/PhaseWorkDetails';
import SystemAlertBanner from '@/components/SystemAlertBanner';
import HistoryContinuation from '@/components/HistoryContinuation';
import {
    appendStreamingPhaseChunk,
    coerceOutputPhases,
    computePulseChainFlags,
    normalizePhaseKind,
    OutputPhaseEntry,
    selectRoomViewCaptionText,
    splitDisplayPhases,
} from '@/lib/messagePhases';

// Allow className on HTML elements used by thinking blocks (<details>, <div>, <summary>)
const sanitizeSchema = {
    ...defaultSchema,
    tagNames: [...(defaultSchema.tagNames || []), 'svg', 'path', 'polyline', 'circle'],
    attributes: {
        ...defaultSchema.attributes,
        details: [...(defaultSchema.attributes?.details || []), 'className'],
        div: [...(defaultSchema.attributes?.div || []), 'className'],
        summary: [...(defaultSchema.attributes?.summary || []), 'className'],
        span: [...(defaultSchema.attributes?.span || []), 'className'],
        code: [...(defaultSchema.attributes?.code || []), 'className'],
        svg: ['width', 'height', 'viewBox', 'fill', 'stroke', 'strokeWidth', 'stroke-width', 'className'],
        path: ['d', 'fill', 'stroke', 'strokeWidth', 'stroke-width'],
    },
    protocols: {
        ...defaultSchema.protocols,
        href: [...(defaultSchema.protocols?.href || []), 'saiverse'],
        src: [...(defaultSchema.protocols?.src || []), 'saiverse'],
    },
};

// Stable module-level constants — passing fresh arrays/functions to ReactMarkdown each render
// causes it to remount its rendered tree, which makes <img> tags re-fetch on every keystroke.
const MARKDOWN_REMARK_PLUGINS: PluggableList = [remarkGfm, remarkBreaks];
// rehypeBodyEmote runs after sanitizing on the HTML tree so code stays verbatim;
// the span it adds only ever contains one of its fixed allowlisted names.
const MARKDOWN_REHYPE_PLUGINS: PluggableList = [rehypeRaw, [rehypeSanitize, sanitizeSchema], rehypeBodyEmote];
const markdownUrlTransform = (url: string) =>
    url.startsWith('saiverse://') ? url : defaultUrlTransform(url);

// Message body renderer. memo skips re-parsing Markdown when page.tsx re-renders
// for unrelated state (content, components, personaId, and buildingId are unchanged).
const MessageMarkdown = memo(function MessageMarkdown({
    content,
    components,
    personaId,
    buildingId,
}: {
    content: string;
    components: Components;
    personaId?: string;
    buildingId?: string;
}) {
    const resolvedComponents = useMemo<Components>(() => {
        if (!personaId && !buildingId) return components;
        return {
            ...components,
            img: ({ src, alt }) => (
                <SaiverseMarkdownImage
                    src={src}
                    alt={alt}
                    className={styles.markdownImage}
                    context={{ personaId, buildingId }}
                />
            ),
        };
    }, [components, personaId, buildingId]);

    return (
        <ReactMarkdown
            remarkPlugins={MARKDOWN_REMARK_PLUGINS}
            rehypePlugins={MARKDOWN_REHYPE_PLUGINS}
            urlTransform={markdownUrlTransform}
            components={resolvedComponents}
        >{prepareMessageMarkdown(content)}</ReactMarkdown>
    );
});

interface MessageImage {
    url: string;
    mime_type?: string;
}

interface MessageLLMUsage {
    model: string;
    model_display_name?: string;
    input_tokens: number;
    output_tokens: number;
    cached_tokens?: number;  // Tokens served from cache
    cost_usd?: number;
    currency?: string;
}

interface MessageLLMUsageTotal {
    total_input_tokens: number;
    total_output_tokens: number;
    total_cached_tokens?: number;  // Total cached tokens across all calls
    total_cost_usd: number;
    call_count: number;
    models_used: string[];
    currency?: string;
}

// 「エラーで発言できなかった」の host の行が持つ、画面だけに出す詳細
// (api/routes/chat.py の ChatMessageFailureDetail)。message は LLMError の
// 利用者向けの文、またはサーバーの文言キー (apiFetch が訳して文になる)。
// 設計: docs/intent/no_utterance_error_notice.md
interface MessageFailureDetail {
    error_code: string;
    message?: unknown;
    technical_detail?: string | null;
    model?: string | null;
}

interface Message {
    id?: string;
    role: 'user' | 'assistant' | 'system' | 'host';
    is_movement_notice?: boolean;
    building_id?: string | null;
    content: string;
    timestamp?: string; // ISO string
    avatar?: string;
    sender?: string;
    persona_id?: string; // assistant メッセージで発話ペルソナを識別 (アドオン bubble button context 等で使用)
    pulse_id?: string; // 同一 Pulse の連続 Beat 視覚グルーピング用
    output_phases?: OutputPhaseEntry[]; // Phase 分け応答 (commentary / final_answer)
    images?: MessageImage[];
    audios?: MessageImage[];   // 音声添付。MessageImage と同じ {url, mime_type} 形式を流用
    videos?: MessageImage[];   // 動画添付
    llm_usage?: MessageLLMUsage;
    llm_usage_total?: MessageLLMUsageTotal;
    // Error information
    isError?: boolean;
    errorCode?: string;
    errorDetail?: string;
    // エラー札だけが持つ。返事が途中で止まり、ペルソナの発言に「続きの生成」を
    // 出した回の、その発言の id (サーバーの error イベントの
    // interrupted_message_id)。この回はユーザーの発言の後ろに返事が並んでいる
    // ので「再送」は出さず、札の案内も「続きの生成」を指す。
    // 設計: docs/intent/reply_stop_exit.md
    interruptedMessageId?: string;
    // エラー札だけが持つ。上の発言が返事の部屋ではなく、スペルでペルソナが
    // 移った先の部屋にある回の、その部屋 (interrupted_building_id / _name)。
    // この部屋では押せないので、札は「その部屋へ行って押す」を案内する。
    interruptedBuildingId?: string;
    interruptedBuildingName?: string;
    // Warning information
    isWarning?: boolean;
    warningCode?: string;
    // Info notification (e.g. stream interrupted)
    isInfo?: boolean;
    // この発言は言い切っていない (生成が中断された)。立っている間だけ
    // 「続きの生成」ボタンを出す。サーバーの metadata["_interrupted"] 由来。
    interrupted?: boolean;
    // host の行だけが持つ。エラーで発言できなかった回の原因の詳細。
    failure_detail?: MessageFailureDetail | null;
    // この発言に返事が来なかった。立っている間だけ「再送」ボタンを出す。
    // 発言そのものは残っているので、押しても送り直しにはならない (応答だけ)。
    needsRetry?: boolean;
    // 取り消しが「もう読まれている」で断られた印。断られても応答はまだ
    // 生まれていないので needsRetry は残す — 消すと、応答を得る唯一の手段
    // (再送) まで一緒に失われる。消えるのは「取り消す」だけ。
    withdrawBlocked?: boolean;
    // やり直しても結果が変わらない印 (応答できる相手がいない等)。
    // needsRetry と混ぜない: 「返事が来ていない」と「やり直す余地がある」は
    // 別の事実で、混ぜると相手が居ない部屋で**誰も読んでいない発言の
    // 「取り消す」まで消える**。消えるのは「再送」だけ。
    retryUseless?: boolean;
    // Reasoning (thinking) from LLM
    reasoning?: string;
    // 自動想起 (記憶アーキv2 §4.5): この Pulse で末尾注入された「ふと浮かんだ記憶」ブロック。
    // 想起の本文 (タグ無し) を保持し、スペル結果と同じ折りたたみで表示する。
    auto_recall?: string;
    // このターンは記憶の想起の判定が時間内に終わらず、従来の方式で想起した。
    // サーバーの reflex_fallback イベント由来の**表示専用**の印で、会話履歴にも
    // 建物の記録にもペルソナの記憶にも残らない (docs/intent/reflex_judgment.md)。
    // 画面を開き直すと消えるのは仕様 — 続いているかどうかはグローバル設定の警告で分かる。
    _reflexFallback?: boolean;
    // Activity trace (exec/tool steps before final response)
    activity_trace?: ActivityEntry[];
    // Streaming state
    _streaming?: boolean;
    _streamingThinking?: string;
    _streamingPhases?: OutputPhaseEntry[];
    _activities?: ActivityEntry[];
    // Stable React key for live-streamed bubbles so assigning DB `id` later
    // via `speak_persisted` / `syncAfterResponse` never unmounts/remounts the card.
    _clientKey?: string;
    // Pulse identifier — groups say + activity events from the same pulse together
    _pulse_id?: string;
    // 生成中の吹き出しを作ったペルソナ。sender は表示名なので同名のペルソナを
    // 見分けられない。取り消しイベント (streaming_discard) が「自分が流した
    // 吹き出しだけ」を消すための同定に使う
    // (docs/issues/pulse_beats_merge_into_single_record.md)。
    _persona_id?: string;
}

let _clientBubbleSeq = 0;
function nextClientBubbleKey(): string {
    _clientBubbleSeq += 1;
    return `stream-${_clientBubbleSeq}`;
}

interface ActivityEntry {
    action: 'exec' | 'tool' | 'memorize';
    name: string;
    playbook?: string;
    status?: string;
}

/** その吹き出しを喋ったペルソナの ID。同定できないときは undefined。
 *
 * 出どころが二つあるので、ここで一本化する — 履歴とポーリング由来の吹き出しは
 * `persona_id` を持ち、生成中およびライブの発言は `_persona_id` を持つ。
 * ユーザーの発言・システム通知・エラーカードは「誰の発言か」を持たないので、
 * 名乗りが無いものとして扱う (連続判定では必ず仕切り直しになる)。
 */
function bubbleSpeakerId(msg?: Message): string | undefined {
    if (!msg || msg.role !== 'assistant' || msg.isError) return undefined;
    return msg.persona_id || msg._persona_id || undefined;
}

// File attachment types for upload
interface FileAttachment {
    id: string;             // unique key for React + async state replace
    name: string;
    type: 'image' | 'document' | 'audio' | 'video' | 'unknown';
    mimeType: string;
    // Inline base64 (image/audio/document). Empty for video — see below.
    base64?: string;
    // Video flow uploads via multipart to /api/media/upload-video to avoid
    // base64 ballooning browser memory, then references the saved file by
    // saiverse:// URI. previewUrl is a blob URL used for the optimistic in-
    // message preview (released by the browser on tab unload).
    uri?: string;           // saiverse://video/<filename>
    previewUrl?: string;    // blob URL for inline <video> preview
    uploading?: boolean;    // video multipart upload still in flight
    error?: string;         // upload failure message (chip turns red)
}

// File type detection
const TEXT_EXTENSIONS = new Set(['txt', 'md', 'py', 'js', 'ts', 'tsx', 'json', 'yaml', 'yml', 'csv',
    'html', 'css', 'xml', 'log', 'sh', 'bat', 'sql', 'java', 'c', 'cpp',
    'h', 'hpp', 'go', 'rs', 'rb', 'swift', 'kt', 'scala', 'r', 'lua', 'pl', 'pdf']);
const IMAGE_EXTENSIONS = new Set(['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp']);
const AUDIO_EXTENSIONS = new Set(['wav', 'mp3', 'ogg', 'oga', 'opus', 'aac', 'flac', 'aiff', 'm4a']);
const VIDEO_EXTENSIONS = new Set(['mp4', 'webm', 'mov', 'avi', 'mpeg', 'mpg', '3gp', 'mkv', 'flv', 'wmv']);

function getFileType(filename: string, mimeType: string): 'image' | 'document' | 'audio' | 'video' | 'unknown' {
    const ext = filename.split('.').pop()?.toLowerCase() || '';
    if (IMAGE_EXTENSIONS.has(ext) || mimeType.startsWith('image/')) {
        return 'image';
    }
    if (AUDIO_EXTENSIONS.has(ext) || mimeType.startsWith('audio/')) {
        return 'audio';
    }
    if (VIDEO_EXTENSIONS.has(ext) || mimeType.startsWith('video/')) {
        return 'video';
    }
    if (TEXT_EXTENSIONS.has(ext) || mimeType.startsWith('text/')) {
        return 'document';
    }
    return 'unknown';
}

/**
 * キャッシュヒットの点。
 *
 * その発言を作った生成が「温まったコンテキスト」から生まれたときだけ、
 * メッセージの足元に小さい点を常時出す。ホバー (キーボードなら focus) で
 * トークンの三つ組 — 入力 / うちキャッシュ読み / 出力 — を実数で見せる。
 *
 * **冷えているときは何も出さない。** 冷えの警告を出しても受け手に打てる手が
 * なく、サーバー側の一時的な不調でも冷えるため (2026-08-19 まはー裁定)。
 * 見えるのは「効いている」だけ。
 *
 * 数字の出どころは既存の building message metadata (llm_usage /
 * llm_usage_total) で、新しい API は要らない。
 */
function CacheHitDot({ usage, total }: {
    usage?: MessageLLMUsage;
    total?: MessageLLMUsageTotal;
}) {
    useLocale();
    // 複数コールの Pulse は合算を、単発は単発の実数を見せる (足元の使用量
    // チップと同じ選び方)。ライブの say イベントは合算しか運ばないので、
    // 単発が無いときも合算へ落とす。
    const useTotal = !!total && (!usage || total.call_count > 1);
    const cached = useTotal ? (total?.total_cached_tokens ?? 0) : (usage?.cached_tokens ?? 0);
    if (!cached) return null;
    const input = useTotal ? (total?.total_input_tokens ?? 0) : (usage?.input_tokens ?? 0);
    const output = useTotal ? (total?.total_output_tokens ?? 0) : (usage?.output_tokens ?? 0);
    const label = uiText("app.page.text001", { p1: input.toLocaleString(getFormatLocale()), p2: cached.toLocaleString(getFormatLocale()), p3: output.toLocaleString(getFormatLocale()) });
    return (
        <span className={styles.cacheDotWrap} tabIndex={0} role="img" aria-label={label}>
            <span className={styles.cacheDot} />
            <div className={styles.cacheDotTooltip}>
                <div data-i18n="app.page.text002">{uiText("app.page.text002")}{input.toLocaleString(getFormatLocale())} {uiText("app.page.label001")}</div>
                <div data-i18n="app.page.text003">{uiText("app.page.text003")}{cached.toLocaleString(getFormatLocale())} {uiText("app.page.label002")}</div>
                <div data-i18n="app.page.text004">{uiText("app.page.text004")}{output.toLocaleString(getFormatLocale())} {uiText("app.page.label003")}</div>
            </div>
        </span>
    );
}

/** アドオンがメッセージに紐付けるメタデータ: { message_id: { addon_name: { key: value } } } */
type AddonMetadataMap = Record<string, Record<string, Record<string, unknown>>>;

export default function Home() {
    useLocale();
    // Enable user presence tracking (heartbeat + visibility)
    useActivityTracker();

    // アクティブクライアントタブ (最後にユーザー操作があったタブ) 判定
    const { isActive: isActiveClientTab, tabId: activeClientTabId } = useActiveClientTab();

    // アドオン: メッセージごとのメタデータ { message_id: { addon_name: { key: value } } }
    // ref が読み出しの本体で、state は描画用のミラー。client action の executor は
    // SSE ハンドラから同期的に呼ばれるため、再描画を待つ state からは最新値を読めない
    // (useCallback に閉じ込めると初回レンダーの {} を掴んだままになる)。
    // 更新は必ず updateAddonMetadata() 経由で ref と同時に行うこと。
    const addonMetadataRef = useRef<AddonMetadataMap>({});
    const [addonMetadata, setAddonMetadata] = useState<AddonMetadataMap>({});
    const updateAddonMetadata = useCallback(
        (updater: (prev: AddonMetadataMap) => AddonMetadataMap) => {
            const next = updater(addonMetadataRef.current);
            addonMetadataRef.current = next;
            setAddonMetadata(next);
        },
        [],
    );

    // addon metadata lookup (client action executor に渡すため useClientActions から使われる)
    const getAddonMetadata = useCallback(
        (messageId: string | undefined, addonName: string) => {
            if (!messageId) return {};
            return addonMetadataRef.current[messageId]?.[addonName] ?? {};
        },
        [],
    );

    // client_actions (addon.json の ui_extensions.client_actions) ディスパッチャ
    const { dispatch: dispatchClientActions } = useClientActions({
        isActiveTab: isActiveClientTab,
        getAddonMetadata,
    });

    // Backend connection status
    const [backendConnected, setBackendConnected] = useState(true);

    // 動作中に見つけた、部屋に結びつかない警告 (右下に閉じるまで残す。
    // docs/intent/runtime_alerts.md)。常設 SSE の runtime_alert はここへ渡し、
    // アドオンの受け手 (dispatchClientActions) には流さない。
    const {
        alerts: runtimeAlerts,
        handleEvent: handleRuntimeAlertEvent,
        refetch: refetchRuntimeAlerts,
        dismiss: dismissRuntimeAlert,
    } = useRuntimeAlerts(backendConnected);

    // アドオンSSEイベント購読：audio_ready など非同期完了イベントを受信してメタデータを更新
    useAddonEvents(useCallback((event) => {
        if (event.message_id && event.data && event.event !== 'audio_preempt') {
            updateAddonMetadata((prev) => ({
                ...prev,
                [event.message_id!]: {
                    ...(prev[event.message_id!] ?? {}),
                    [event.addon]: {
                        ...(prev[event.message_id!]?.[event.addon] ?? {}),
                        ...event.data,
                    },
                },
            }));
        }
        // 同時に client_actions をディスパッチ (event.data 経由で URL 等を解決)
        dispatchClientActions(event);
    }, [dispatchClientActions, updateAddonMetadata]), {
        onRuntimeAlert: handleRuntimeAlertEvent,
        // SSE が切れていた間の警告は届かないので、繋ぎ直したら一覧を取り直す
        onOpen: refetchRuntimeAlerts,
    });

    const [messages, setMessages] = useState<Message[]>([]);
    const { settings: movementNoticeSettings } = useMovementNoticeSettings();
    // Input text lives inside ChatInput (see components/ChatInput.tsx); page.tsx
    // only tracks emptiness for the send button.
    const chatInputRef = useRef<ChatInputHandle>(null);
    const [isInputEmpty, setIsInputEmpty] = useState(true);
    // 応答を待つ間の表示文。null 以外は「応答待ち」の印も兼ねる (送信ボタン等を閉じる)。
    const [loadingStatus, setLoadingStatus] = useState<string | null>(null);
    // 記憶の整理の表示より前に出ていた「いま何をしているか」。整理の完了を 2 秒
    // 見せた後はここへ戻す (整理の間に次の段階が届いていればそれが入っている)。
    const progressLabelRef = useRef<string | null>(null);
    // 段階の表示 (文言は lib/chatProgress.ts)。開発用の名前は出さない。
    const showProgressLabel = (label: string | null) => {
        if (!label) return;
        progressLabelRef.current = label;
        setLoadingStatus(label);
    };
    const showProgress = (phase: ChatProgressPhase, params?: ChatProgressParams) => {
        showProgressLabel(describeChatProgress(phase, params));
    };
    // metabolism 完了メッセージを 2 秒見せてから元の表示に戻す遅延タイマー。
    // ストリームが閉じる finally / cancelled でクリアしないと、後始末で
    // loadingStatus=null にした後にこのタイマーが発火してスピナーが復活し、
    // 二度と消えなくなる (記憶整理が応答の最後の処理だった場合に多発)。
    const metabolismStatusTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
    const [permissionRequest, setPermissionRequest] = useState<PermissionRequestData | null>(null);
    const [spellConfirm, setSpellConfirm] = useState<SpellConfirmData | null>(null);
    const [chronicleConfirm, setChronicleConfirm] = useState<ChronicleConfirmData | null>(null);
    const messagesEndRef = useRef<HTMLDivElement>(null);
    const chatAreaRef = useRef<HTMLDivElement>(null); // Ref for the scrollable area
    // 過去のログを遡って読んでいる最中か。ルームビューへの自動の切り替えを止めるのに使う。
    // handleScroll で nextScrolledBack (roomViewAutoSwitch.ts) を見て、値が変わったときだけ
    // state を更新する (スクロールのたびに描き直さない)。true にするのは利用者の操作による
    // スクロールのときだけで、その操作 (wheel・touchmove・ポインタが押されている間・
    // スクロールのキー) は state ではなく ref に覚える。
    const [isScrolledBack, setIsScrolledBack] = useState(false);
    const isScrolledBackRef = useRef(false);
    const userScrollPointerDownRef = useRef(false);
    const lastUserScrollInputAtRef = useRef<number | null>(null);
    const markUserScrollInput = useCallback(() => {
        lastUserScrollInputAtRef.current = performance.now();
    }, []);
    // 入力欄。ルームビューをログに重ねている間、入力欄の高さの分だけ下を空ける。
    const inputAreaRef = useRef<HTMLDivElement>(null);
    const [inputAreaHeight, setInputAreaHeight] = useState(0);
    const [isHistoryLoaded, setIsHistoryLoaded] = useState(false);

    // Pagination State
    const [hasMore, setHasMore] = useState(false);
    const historyRequestGenerationRef = useRef(0);
    const [isLoadingMore, setIsLoadingMore] = useState(false);
    const previousScrollHeightRef = useRef<number>(0);
    const isProcessingRef = useRef(false); // Suppress polling during active request

    // 自分の名前とアバター。送信直後の吹き出し (サーバーの行が届く前) と、
    // 名乗りの無いユーザーの行に使う。/api/user/status を読むたびに更新する —
    // 起動時の一回だけだと、起動時に繋がらなかった回やプロフィールを変えた後に
    // 「あなた」(旧 "You") のまま残る。
    const [userIdentity, setUserIdentity] = useState<{ name: string; avatar: string }>({ name: '', avatar: '' });
    const rememberUserIdentity = useCallback((data: { display_name?: unknown; avatar?: unknown } | null | undefined) => {
        if (!data) return;
        setUserIdentity(prev => {
            const name = typeof data.display_name === 'string' && data.display_name.trim()
                ? data.display_name : prev.name;
            const avatar = 'avatar' in data
                ? (typeof data.avatar === 'string' ? data.avatar : '')
                : prev.avatar;
            // 5 秒おきの状態の追従でも呼ばれるので、変わらないときは同じ物を返して再描画させない
            return name === prev.name && avatar === prev.avatar ? prev : { name, avatar };
        });
    }, []);

    // New States
    const [isLeftOpen, setIsLeftOpen] = useState(false);
    const [isOptionsOpen, setIsOptionsOpen] = useState(false);
    const [isInfoOpen, setIsInfoOpen] = useState(false); // Default closed to prevent mobile flash
    // isInfoOpen の初期の決定 (下の最初の useEffect の、幅 768px 以上なら開く処理) が
    // 済んだか。済むまでは overlayMode を false にする (描き始めた直後の一瞬だけ
    // 切り替えのボタンが出るのを防ぐ)。
    const [isInfoOpenDecided, setIsInfoOpenDecided] = useState(false);
    const [moveTrigger, setMoveTrigger] = useState(0); // To trigger RightSidebar refresh
    const [copiedMessageId, setCopiedMessageId] = useState<string | null>(null); // Track which message was copied
    const [usageTooltipId, setUsageTooltipId] = useState<string | null>(null); // Track which message's usage tooltip is open
    // 取り消しの進行中。ボタンを disabled にするための state と、連打を**同期的に**
    // 弾くための ref を両方持つ。state だけだと、再描画が挟まる前の 2 発目が
    // まだ null を見て通り抜け、/withdraw が 2 回飛ぶ。
    const [withdrawingId, setWithdrawingId] = useState<string | null>(null);
    const withdrawingRef = useRef<string | null>(null);
    // アドオン: 有効なバブルボタン定義
    const [addonBubbleButtons, setAddonBubbleButtons] = useState<BubbleButtonDef[]>([]);

    // Resolve item links independently of the currently displayed Building.
    const [linkItemId, setLinkItemId] = useState<string | null>(null);
    const handleOpenItemFromLink = useCallback((itemId: string) => {
        setLinkItemId(itemId);
    }, []);

    // 移動イベント (「〜が○○へ移動しました」) の行き先の部屋名リンクのクリック先。
    // 実体は下の viewBuilding (サイドバーで部屋をクリックしたときと同じ表示切り替え)
    // だが、あちらの定義はこの位置より後ろなので ref 経由で最新の実装を呼ぶ。
    // markdownComponents に安定した関数を渡すためでもある (毎レンダー新しい関数を
    // 渡すと <img> が再マウントされて再取得が走る)。
    const viewBuildingRef = useRef<(buildingId: string) => void>(() => { });
    const handleNavigateBuildingFromLink = useCallback(async (buildingId: string) => {
        if (!buildingId) return;
        // 消えた部屋のリンクを踏んでも画面を壊さない。
        // /api/info/details は知らない building_id に対して id:"unknown" を返すので、
        // 切り替える前にここで弾く (弾いたときは表示を一切変えない)。
        try {
            const res = await fetch(`/api/info/details?building_id=${encodeURIComponent(buildingId)}`);
            if (!res.ok) return;
            const data = await res.json();
            if (!data?.id || data.id === 'unknown') return;
        } catch {
            return;
        }
        viewBuildingRef.current(buildingId);
    }, []);

    // Stable components map for ReactMarkdown — reconstructing this on every render
    // remounts <img> tags and re-fetches their src on every keystroke.
    const markdownComponents = useMemo<Components>(() => ({
        a: ({ href, children }) => (
            <SaiverseLink
                href={href}
                onOpenItem={handleOpenItemFromLink}
                onNavigateBuilding={handleNavigateBuildingFromLink}
            >{children as ReactNode}</SaiverseLink>
        ),
        img: ({ src, alt }) => (
            <SaiverseMarkdownImage
                src={src}
                alt={alt}
                className={styles.markdownImage}
            />
        ),
    }), [handleOpenItemFromLink, handleNavigateBuildingFromLink]);

    // Copy message content to clipboard
    const handleCopyMessage = useCallback(async (messageId: string, content: string) => {
        try {
            await navigator.clipboard.writeText(content);
            setCopiedMessageId(messageId);
            // Reset after 2 seconds
            setTimeout(() => setCopiedMessageId(null), 2000);
        } catch (err) {
            console.error('Failed to copy:', err);
        }
    }, []);

    // アドオン一覧を取得してバブルボタン定義を構築する
    useEffect(() => {
        apiFetch('/api/addon/')
            .then((r) => r.ok ? r.json() : [])
            .then((addons: Array<{
                addon_name: string;
                is_enabled: boolean;
                ui_extensions?: {
                    bubble_buttons?: Array<{
                        id: string;
                        icon: string;
                        label: string;
                        action?: string;
                        tool?: string;
                        metadata_key?: string;
                        show_when?: string;
                    }>;
                };
            }>) => {
                const buttons: BubbleButtonDef[] = [];
                for (const addon of addons) {
                    if (!addon.is_enabled) continue;
                    for (const btn of addon.ui_extensions?.bubble_buttons ?? []) {
                        buttons.push({ ...btn, addon_name: addon.addon_name });
                    }
                }
                setAddonBubbleButtons(buttons);
            })
            .catch(() => {/* addon APIが無い環境では無視 */});
    }, []);

    useEffect(() => {
        // Detect mobile device (touch-based or narrow screen)
        const checkMobile = () => {
            const isTouchDevice = 'ontouchstart' in window || navigator.maxTouchPoints > 0;
            const isNarrowScreen = window.innerWidth < 768;
            setIsMobile(isTouchDevice || isNarrowScreen);
        };
        checkMobile();
        window.addEventListener('resize', checkMobile);

        // Open Info sidebar by default on Desktop
        if (window.innerWidth >= 768) {
            setIsInfoOpen(true);
        }
        setIsInfoOpenDecided(true);

        return () => window.removeEventListener('resize', checkMobile);
    }, []);

    const [isPeopleModalOpen, setIsPeopleModalOpen] = useState(false);
    const [selectedPlaybook, setSelectedPlaybook] = useState<string | null>(null);
    const [playbookArgs, setPlaybookArgs] = useState<Record<string, any>>({});
    const [selectedModel, setSelectedModel] = useState<string>(''); // Model ID selected in Chat Options
    const [selectedModelDisplayName, setSelectedModelDisplayName] = useState<string>(''); // Model display name
    const [selectedModelRateLimit, setSelectedModelRateLimit] = useState<{ rpd: number; reset_timezone: string } | null>(null); // Rate limit config for selected model
    const [rpdUsage, setRpdUsage] = useState<{ used: number; limit: number } | null>(null); // Current RPD usage
    const [isDragOver, setIsDragOver] = useState(false); // Drag & drop state
    const [attachments, setAttachments] = useState<FileAttachment[]>([]); // Multiple attachments
    const fileInputRef = useRef<HTMLInputElement>(null);
    const [showPlusMenu, setShowPlusMenu] = useState(false);
    const [showContextPreview, setShowContextPreview] = useState(false);
    const [contextPreviewData, setContextPreviewData] = useState<ContextPreviewData | null>(null);
    const [contextPreviewLoading, setContextPreviewLoading] = useState(false);
    // 通話モード (docs/intent/voice_call.md)。 相手のペルソナと部屋は、 通話を
    // 始めた瞬間の組み合わせで固定する (通話中に別の部屋を見て回っても切れない)。
    const [voiceCallTarget, setVoiceCallTarget] = useState<{ personaId: string; personaName: string; buildingId: string } | null>(null);
    // 通話モードは実験的機能 (2026-09-16 まはー裁定: 会話がまだ浅く、人格が
    // 出ているとは言い難い)。入口は開発者モードのときだけ見せる。
    const [voiceCallAvailable, setVoiceCallAvailable] = useState(false);
    useEffect(() => {
        let cancelled = false;
        apiFetch('/api/config/developer-mode')
            .then(res => (res.ok ? res.json() : null))
            .then(data => { if (!cancelled && data) setVoiceCallAvailable(Boolean(data.enabled)); })
            .catch(() => { /* 判定できないときは非表示のまま */ });
        const onToggle = (event: Event) => {
            setVoiceCallAvailable(Boolean((event as CustomEvent).detail));
        };
        window.addEventListener('saiverse-developer-mode', onToggle);
        return () => { cancelled = true; window.removeEventListener('saiverse-developer-mode', onToggle); };
    }, []);
    const plusMenuRef = useRef<HTMLDivElement>(null);
    const [isMobile, setIsMobile] = useState(false);
    const [currentBuildingName, setCurrentBuildingName] = useState<string>('SAIVerse');
    const [currentBuildingId, setCurrentBuildingId] = useState<string | null>(null);
    const currentBuildingIdRef = useRef<string | null>(null);
    // ルームビュー (docs/intent/screen_avatar.md 設計 1)。幅 2000px 以上では
    // チャットのすぐ右にくっつけたUI区画として置き (チャットと合わせて中央に揃える)、
    // それ未満では右サイドバーの中に置く。
    const isRoomViewColumn = useRoomViewColumn();
    // 右サイドバーを出せない幅 (overlayMode) では、ログとルームビューを切り替える
    // (設計 1、必ず守ること 8)。幅 1100px 未満で、右サイドバーがチャットの横に
    // 並んでいない (768px 以下の引き出す形か、閉じている) 間だけ。
    const isRoomViewOverlayWidth = useRoomViewOverlayWidth();
    const isRightSidebarBesideWidth = useRightSidebarBesideWidth();
    const overlayMode = isInfoOpenDecided && isRoomViewOverlayWidth && !(isRightSidebarBesideWidth && isInfoOpen);
    // speaking: 文字が流れている (本文のある _streaming の assistant の吹き出しがある) か、
    // いま見ているログの吹き出しの読み上げの音声が鳴っている (playAudio.ts の再生の列) 間。
    // 考えている途中 (_streamingThinking だけ) やスペルの実行中の表示だけの間は数えない。
    const streamingSpeech = useMemo(() => {
        for (let i = messages.length - 1; i >= 0; i--) {
            const m = messages[i];
            if (m.role === 'assistant' && m._streaming && typeof m.content === 'string' && m.content.length > 0) return m;
        }
        return undefined;
    }, [messages]);
    // 鳴っている音声の messageId (audio_ready の message_id = 建物の記録の行の id で、
    // 吹き出しの id と同じ)。その id の吹き出しが messages の中にあるときだけ数える —
    // 別の部屋の吹き出しの音声や、messageId の無い音声では切り替えない。
    const playingAudioMessageId = useSyncExternalStore(
        subscribeAudioPlayback, getPlayingAudioMessageId, getPlayingAudioMessageIdServerSnapshot,
    );
    const audioSpeech = useMemo(
        () => (playingAudioMessageId ? messages.find(m => m.id === playingAudioMessageId) : undefined),
        [playingAudioMessageId, messages],
    );
    const audioPlaying = !!audioSpeech;
    const speaking = !!streamingSpeech || audioPlaying;
    // 喋っている間に自動でルームビューへ切り替えるか (グローバル設定、既定 OFF)。
    const roomViewAutoSwitch = useRoomViewAutoSwitchSetting();
    const roomViewSwitch = useRoomViewAutoSwitch({
        enabled: overlayMode,
        autoSwitch: roomViewAutoSwitch,
        speaking,
        audioPlaying,
        // 入力している最中 (入力欄に文字がある・添付がある) か、過去のログを遡って読んでいる最中
        userBusy: !isInputEmpty || attachments.length > 0 || isScrolledBack,
        resetKey: currentBuildingId,
    });
    const showRoomOverlay = overlayMode && roomViewSwitch.view === 'room';
    // 部屋の詳細 (GET /api/info/details) は右サイドバーとルームビューの両方が使うので、
    // ここで一度だけ取得する。10 秒ごとの取り直しは、右サイドバーが開いているか、
    // ルームビューが画面に出ている間 (UI区画か、ログに重ねている間) だけ動く。
    const [roomViewShownPersonaId, setRoomViewShownPersonaId] = useState<string | undefined>(undefined);
    const [roomViewLiveHasViewers, setRoomViewLiveHasViewers] = useState(false);

    const { details: buildingDetails, refetchDetails: refetchBuildingDetails } = useBuildingDetails({
        currentBuildingId,
        refreshTrigger: moveTrigger,
        sidebarOpen: isInfoOpen,
        pollActive: isInfoOpen || isRoomViewColumn || showRoomOverlay || roomViewLiveHasViewers,
    });
    // ルームビューに出すペルソナ: 文字が流れている吹き出し (streamingSpeech) の持ち主、
    // 無ければ読み上げの音声が鳴っている吹き出し (audioSpeech) の持ち主、それも無ければ
    // 末尾から見て最初の assistant の吹き出しの持ち主 (resolveRoomViewSpeakerId)。
    // 字幕と speaking が使うのと同じ streamingSpeech / audioSpeech から決める —
    // 本文の無い生成中の吹き出し (考えている途中・スペルの実行中) は、ここでも
    // 「文字が流れている」に数えない。数えると、A の音声が鳴っている間に B が
    // 考え始めただけで、A の声・字幕に B の姿が組み合わさる。
    const roomViewSpeakerId = useMemo(() => {
        let lastSpeakerId: string | undefined;
        for (let i = messages.length - 1; i >= 0 && !lastSpeakerId; i--) {
            lastSpeakerId = bubbleSpeakerId(messages[i]);
        }
        return resolveRoomViewSpeakerId(bubbleSpeakerId(streamingSpeech), bubbleSpeakerId(audioSpeech), lastSpeakerId);
    }, [messages, streamingSpeech, audioSpeech]);
    // いま喋っているペルソナ: speaking の間の roomViewSpeakerId。ルームビューの 3D アバターは、
    // このペルソナのときだけ口を開け閉めする (docs/intent/screen_avatar.md 設計 3)。
    const roomViewSpeakingId = speaking ? roomViewSpeakerId : undefined;
    // 声が鳴っているペルソナ: 自動で鳴る声 (playAudio.ts) と、吹き出しの「音声を再生」ボタンで
    // 鳴らした声のうち、最後に鳴り始めたものの吹き出しの持ち主 (lib/voiceLevelMeter.ts)。
    // ルームビューの 3D アバターは、このペルソナのときだけ口の開きを声の音量に合わせる
    // (docs/intent/screen_avatar.md 設計 3)。ルームビューの切り替えと speaking は、今までどおり
    // audioSpeech から決めるので、この値では変わらない。
    const voicedMessageId = useSyncExternalStore(
        subscribeVoicePlayback, getVoicedMessageId, getVoicedMessageIdServerSnapshot,
    );
    const roomViewVoicedId = useMemo(() => {
        if (!voicedMessageId) return undefined;
        const bubble = messages.find(m => m.id === voicedMessageId);
        // 流し込みの途中の吹き出しは、発言が保存されるまで id を持たない。音声のアドオンは
        // その前から声を鳴らし始めるので、id の合う吹き出しが無い間は、まだ id を持たない
        // 流し込み中の吹き出しを、その声の吹き出しとして扱う (resolveRoomViewVoicedId)。
        return resolveRoomViewVoicedId(
            bubble ? { speakerId: bubbleSpeakerId(bubble) } : undefined,
            streamingSpeech && !streamingSpeech.id ? bubbleSpeakerId(streamingSpeech) : undefined,
        );
    }, [voicedMessageId, messages, streamingSpeech]);
    // 「{名前} が喋っています」の印に出す名前。部屋にいるペルソナの名前、無ければ
    // 吹き出しの表示名。どちらも分からなければ undefined (名前なしの文言を出す)。
    const roomViewSpeakerName = useMemo(() => {
        if (!roomViewSpeakerId) return undefined;
        const occupant = buildingDetails?.occupants.find(o => o.id === roomViewSpeakerId);
        if (occupant?.name) return occupant.name;
        for (let i = messages.length - 1; i >= 0; i--) {
            if (bubbleSpeakerId(messages[i]) === roomViewSpeakerId && messages[i].sender) {
                return messages[i].sender;
            }
        }
        return undefined;
    }, [roomViewSpeakerId, buildingDetails, messages]);

    // 外部ディスプレイへのルームビュー状態ミラー (docs/intent/spatial_reality_display.md)。
    // RoomView が手動切り替えで選んでいるペルソナが在室していればそれを優先し、
    // そうでなければ発話者 → 在室者先頭の順に選ぶ (RoomView.tsx と同じ優先順)。
    const roomViewMirrorTarget = useMemo(() => {
        const occupants = buildingDetails?.occupants ?? [];
        const picked = roomViewShownPersonaId
            ? occupants.find(o => o.id === roomViewShownPersonaId)
            : undefined;
        if (picked) return picked;
        if (roomViewSpeakerId) {
            const bySpeaker = occupants.find(o => o.id === roomViewSpeakerId);
            if (bySpeaker) return bySpeaker;
        }
        return occupants[0];
    }, [buildingDetails, roomViewShownPersonaId, roomViewSpeakerId]);

    const roomViewMirrorAssetKey = useMemo(
        () =>
            JSON.stringify([
                buildingDetails?.name ?? null,
                buildingDetails?.image_path ?? null,
                roomViewMirrorTarget?.avatar_vrm_url ?? null,
                roomViewMirrorTarget?.appearance_image ?? null,
                roomViewMirrorTarget?.avatar ?? null,
            ]),
        [
            buildingDetails?.name,
            buildingDetails?.image_path,
            roomViewMirrorTarget?.avatar_vrm_url,
            roomViewMirrorTarget?.appearance_image,
            roomViewMirrorTarget?.avatar,
        ],
    );

    const { hasViewers: liveMirrorHasViewers } = useRoomViewLiveMirror({
        isActiveTab: isActiveClientTab,
        ready: !currentBuildingId || buildingDetails?.id === currentBuildingId,
        tabId: activeClientTabId,
        buildingId: currentBuildingId,
        personaId: roomViewMirrorTarget?.id,
        personaName: roomViewMirrorTarget?.name,
        assetKey: roomViewMirrorAssetKey,
        speaking: !!roomViewSpeakingId && roomViewSpeakingId === roomViewMirrorTarget?.id,
        voiced: !!roomViewVoicedId && roomViewVoicedId === roomViewMirrorTarget?.id,
    });

    useEffect(() => {
        setRoomViewLiveHasViewers(liveMirrorHasViewers);
    }, [liveMirrorHasViewers]);
    // ルームビューをログに重ねている間の字幕: いま喋っている吹き出しの本文そのもの。
    // _streaming の吹き出しがあればそれ、無ければ (音声だけが鳴っている間) 鳴っている
    // 音声の吹き出し (audioSpeech)。どちらも無い間 (発話が終わった後の待ちの間) は、
    // 末尾から見て最初の assistant の吹き出し。考えている途中の文 (_streamingThinking) は
    // 使わない。発話が続いている間 (終わった後の待ちの間を含む) だけ出す。
    const roomViewCaptionContent = useMemo(() => {
        if (!showRoomOverlay || !roomViewSwitch.utteranceActive) return undefined;
        if (streamingSpeech) return selectRoomViewCaptionText(streamingSpeech);
        if (audioSpeech) {
            const caption = selectRoomViewCaptionText(audioSpeech);
            if (caption) return caption;
        }
        for (let i = messages.length - 1; i >= 0; i--) {
            const m = messages[i];
            if (m.role === 'assistant' && !m.isError && m.content) {
                const caption = selectRoomViewCaptionText(m);
                if (caption) return caption;
            }
        }
        return undefined;
    }, [showRoomOverlay, roomViewSwitch.utteranceActive, streamingSpeech, audioSpeech, messages]);
    // ルームビューをログに重ねている間だけ、入力欄の高さを測る (ResizeObserver は
    // observe した直後にも一度知らせるので、最初の値もここで入る)。
    useEffect(() => {
        if (!showRoomOverlay) return;
        const el = inputAreaRef.current;
        if (!el || typeof ResizeObserver === 'undefined') return;
        const observer = new ResizeObserver(() => setInputAreaHeight(el.offsetHeight));
        observer.observe(el);
        return () => observer.disconnect();
    }, [showRoomOverlay]);
    // 表示中の建物が削除され、引っ越し先が見つからなかった状態。
    // 'empty' = 世界に建物がひとつも無い / 'error' = 一覧取得か移動に失敗。
    // 建物を再び表示できたら null に戻す。
    const [lostBuildingNotice, setLostBuildingNotice] = useState<'empty' | 'error' | null>(null);
    // フォールバックの注記の帳簿 (持ち主のペルソナ ID の集合)。注記のイベントが
    // 届いたらここに付け、**そのペルソナの確定の発言 (say) が届いたときにだけ**貼る。
    // 生成中の吹き出しには貼らない — 貼り先の寿命 (Beat の切れ目で捨てられる・
    // 流し込みを使わない設定では来ない・確定が別便で届く) に付き合うと、退避や
    // 空の吹き出しの例外処理が際限なく要る (2026-09-21 の敵対レビュー 4〜6 巡)。
    // ⚠ 出し入れは**イベントを読んだその場で同期的に**行う (画面の更新の中で
    // 書くと、同じ束で届いた say が先に読んで空振りする)。部屋の判定
    // (isOtherBuildingEvent) を通ったイベントだけが読み書きする。
    const pendingReflexNoticeRef = useRef<Set<string>>(new Set());
    // C-1 閲覧モード: currentBuildingId は 「UI 上で閲覧中の building」 になり、
    // 「サーバ上の真の現在地」 とは乖離しうる (= サイドバークリックで viewing を
    // 切り替えても、 サーバの CURRENT_BUILDINGID は発言時の /chat/utter まで
    // 変わらない)。 expected_from CAS 用に server-side の現在地を ref で保持する。
    const serverCurrentBuildingIdRef = useRef<string | null>(null);
    // ref の state ミラー (描画用: ゲームモード表示の出し分けに使う)。
    // 更新は必ず updateServerBuildingId() 経由で ref と同時に行うこと。
    const [serverBuildingId, setServerBuildingId] = useState<string | null>(null);
    const updateServerBuildingId = (bid: string | null) => {
        serverCurrentBuildingIdRef.current = bid;
        setServerBuildingId(bid);
    };
    // City Map: 街全体をシンボルマップで俯瞰するモーダル。展示用にデフォルト ON で起動。
    const [isMapModalOpen, setIsMapModalOpen] = useState<boolean>(true);

    // Tutorial state
    const [showTutorial, setShowTutorial] = useState(false);
    const [tutorialChecked, setTutorialChecked] = useState(false);

    // Check tutorial status on mount and when backend reconnects
    useEffect(() => {
        // Skip if tutorial is already showing
        if (showTutorial) return;

        const checkTutorial = async () => {
            try {
                const res = await apiFetch('/api/tutorial/status');
                if (res.ok) {
                    const data = await res.json();
                    // Show tutorial if not completed or if initial setup is needed
                    if (!data.tutorial_completed || data.needs_initial_setup) {
                        setShowTutorial(true);
                    }
                }
            } catch (e) {
                console.error('Failed to check tutorial status', e);
            } finally {
                setTutorialChecked(true);
            }
        };

        checkTutorial();
    }, [backendConnected]);

    // Startup warnings
    const [startupWarnings, setStartupWarnings] = useState<string[]>([]);
    const [showStartupWarnings, setShowStartupWarnings] = useState(false);

    // Timezone mismatch popup
    const [tzMismatch, setTzMismatch] = useState<{cityTz: string; browserTz: string; cityId: number} | null>(null);
    const [tzUpdating, setTzUpdating] = useState(false);

    // Reembed notification
    const [reembedNeeded, setReembedNeeded] = useState<{persona_ids: string[], message: string} | null>(null);
    const [isReembeddingAll, setIsReembeddingAll] = useState(false);
    // 繋がり直しで走る読み込みの effect から、実行中かどうかを古い値でなく今の値で読むため
    const isReembeddingAllRef = useRef(false);
    useEffect(() => { isReembeddingAllRef.current = isReembeddingAll; }, [isReembeddingAll]);
    const [reembedBannerProgress, setReembedBannerProgress] = useState<string | null>(null);

    // Update system
    const [app_state_version, setAppStateVersion] = useState('');
    // returnToStable: アーリーアクセス版の手元で、いちばん新しい版が正式版のとき。
    // 更新ボタンではなく「安定版に戻る」を出す (docs/intent/early_access_release.md §3-4)。
    const [updateAvailable, setUpdateAvailable] = useState<{version: string; url: string; returnToStable: boolean} | null>(null);
    const [isUpdating, setIsUpdating] = useState(() => {
        if (typeof window !== 'undefined') {
            return sessionStorage.getItem('saiverse_updating') === 'true';
        }
        return false;
    });
    const [updatingLabel, setUpdatingLabel] = useState(() => {
        if (typeof window !== 'undefined') {
            return sessionStorage.getItem('saiverse_updating_label') || '';
        }
        return '';
    });
    const [isShuttingDown, setIsShuttingDown] = useState(false);
    const updatingTargetVersion = useRef<string>('');

    // Announcements unread badge
    const [hasUnreadAnnouncements, setHasUnreadAnnouncements] = useState(false);

    // Toast notifications
    const [toasts, setToasts] = useState<{id: string; content: string}[]>([]);
    const swipeStartX = useRef<number | null>(null);
    const swipeStartY = useRef<number | null>(null);
    const swipeStartTime = useRef<number | null>(null);

    // Right Edge Swipe Logic (Now Global Swipe Left)
    // REMOVED window listeners. Added handlers directly to main container.
    const handleTouchStart = (e: React.TouchEvent) => {
        swipeStartX.current = e.touches[0].clientX;
        swipeStartY.current = e.touches[0].clientY;
        swipeStartTime.current = Date.now();
    };

    const handleTouchMove = (e: React.TouchEvent) => {
        if (swipeStartX.current === null || swipeStartY.current === null || swipeStartTime.current === null) return;

        // Disable swipe if any modal is open
        if (isOptionsOpen || isPeopleModalOpen) return;

        const currentX = e.touches[0].clientX;
        const currentY = e.touches[0].clientY;
        const diffX = currentX - swipeStartX.current;
        const diffY = currentY - swipeStartY.current;
        const timeDiff = Date.now() - swipeStartTime.current;

        // 1. Vertical Scroll Lock: If moving more vertically than horizontally, assume scroll and abort swipe
        if (Math.abs(diffY) > Math.abs(diffX)) {
            swipeStartX.current = null;
            return;
        }

        // 2. Time Expiration: If it takes too long (> 300ms), it's a drag/drift, not a quick swipe
        if (timeDiff > 300) {
            swipeStartX.current = null;
            return;
        }

        // Swipe Left (< -80px) -> Open
        // Slightly reduced threshold since we have a strict time limit now
        if (diffX < -80) {
            setIsInfoOpen(true);
            swipeStartX.current = null;
        }
    };

    // Scroll manipulation effect
    useEffect(() => {
        // Initial load scroll to bottom
        if (messages.length > 0 && !isLoadingMore && isHistoryLoaded) {
            // Only scroll to bottom if we are NOT loading more (i.e. new usage or initial load)
            // Check if we are near bottom or if it's a fresh load?
            // Simplest: if isHistoryLoaded just became true (initial load) OR we just sent a message.
            // But 'isHistoryLoaded' is true after initial fetch.
            // We can check if previousScrollHeightRef is 0 (initial)
            messagesEndRef.current?.scrollIntoView({
                behavior: 'auto', // Intial load instant
                block: 'end'
            });
        }
    }, [isHistoryLoaded]); // Only on initial history ready

    useMovementNoticeAutoScroll({
        messages,
        settings: movementNoticeSettings,
        currentBuildingId,
        ready: isHistoryLoaded,
        loadingOlder: isLoadingMore,
        endRef: messagesEndRef,
    });

    // Restore scroll position after loading previous history
    useEffect(() => {
        if (isLoadingMore && chatAreaRef.current) {
            const newScrollHeight = chatAreaRef.current.scrollHeight;
            const diff = newScrollHeight - previousScrollHeightRef.current;
            if (diff > 0) {
                chatAreaRef.current.scrollTop = diff;
            }
            setIsLoadingMore(false);
        }
    }, [messages, isLoadingMore]);


    type HistoryResponse = {
        history?: Message[];
        has_more?: boolean;
        error?: string;
    };

    // Region RPG: ゲームモード (セッションログビュー表示) の状態。
    // /api/user/status の active_game で判定し、ゲーム中はチャット表示を
    // Building 単位ログからセッションログ (Region 横断 merge) に切り替える。
    // 入力の投稿先は従来どおり現在 Building (配送・取り込みは不変)。
    type ActiveGame = {
        region_id: string;
        region_name?: string;
        phase: string;
        scene?: string;
        party_location?: string;
        // 実在地がゲーム Region 内か。false なら (入口・ゲーム外を問わず)
        // 通常チャット + セッションログの read-only 閲覧トグル + 「復帰」
        // ボタンを出す (docs/intent/region.md §7)
        inside?: boolean;
        // 実在地が入口 (控室) か。表示文言の補足にのみ使う
        at_entrance?: boolean;
    };
    const [activeGame, setActiveGame] = useState<ActiveGame | null>(null);
    const activeGameRef = useRef<ActiveGame | null>(null);
    // ゲーム外からセッションログを閲覧中か (トグル)。fetch 系 closure 用に ref を併用
    const [sessionLogPeek, setSessionLogPeek] = useState(false);
    const sessionLogPeekRef = useRef(false);
    const updateSessionLogPeek = (v: boolean) => {
        sessionLogPeekRef.current = v;
        setSessionLogPeek(v);
    };

    const fetchHistory = async (beforeId?: string, overrideBuildingId?: string) => {
        const bid = overrideBuildingId || currentBuildingIdRef.current;
        const generation = ++historyRequestGenerationRef.current;
        const isCurrent = () => generation === historyRequestGenerationRef.current
            && bid === currentBuildingIdRef.current;
        // Only the current view's completed response can offer older history.
        // A previous room (including A → B → A) must not restore its has_more.
        if (!beforeId) {
            setHasMore(false);
            latestMessageCursorRef.current = null;
        }
        if (!bid) return; // /user/status will start the first room-specific request.
        try {
            if (!beforeId) {
                setIsHistoryLoaded(false);
            } else {
                setIsLoadingMore(true);
                if (chatAreaRef.current) {
                    previousScrollHeightRef.current = chatAreaRef.current.scrollHeight;
                }
            }

            const params = new URLSearchParams({ limit: '20' });
            if (beforeId) params.append('before', beforeId);
            // セッションログビューの条件:
            // - Region 内 (inside): 閲覧中の建物 = 自分の実在地 のときだけ。
            //   閲覧モードで他の建物を見ている間はその建物の通常ログ。
            // - Region 外 (入口含む): トグル ON のときだけ read-only で出す。
            //   閲覧場所は問わない (復帰前にどこからでも文脈を確認できる)
            const viewTarget = resolveChatViewTarget(
                bid,
                activeGameRef.current,
                serverCurrentBuildingIdRef.current,
                sessionLogPeekRef.current,
            );
            let url: string;
            if (viewTarget?.kind === 'game') {
                url = `/api/world/regions/${encodeURIComponent(viewTarget.regionId)}/game/log?${params.toString()}`;
            } else {
                if (bid) params.append('building_id', bid);
                url = `/api/chat/history?${params.toString()}`;
            }

            console.log(`[DEBUG] Fetching history: before=${beforeId}, building_id=${bid}, gameView=${viewTarget?.kind === 'game' ? viewTarget.regionId : 'none'}`);

            const res = await apiFetch(url);
            if (res.ok) {
                const data: HistoryResponse = await res.json();
                if (!isCurrent()) return;
                setBackendConnected(true);
                const newMessages: Message[] = data.history || [];
                const effectiveHasMore = data.has_more === true;
                console.log(`[DEBUG] Fetched ${newMessages.length} items (beforeId=${beforeId}, server has_more=${data.has_more}, effectiveHasMore=${effectiveHasMore})`);

                setHasMore(effectiveHasMore);

                if (beforeId) {
                    setMessages(prev => {
                        // Deduplicate
                        const existingIds = new Set(prev.map(m => m.id));
                        const filtered = newMessages.filter(m => !m.id || !existingIds.has(m.id));
                        if (filtered.length === 0) return prev;
                        return [...filtered, ...prev];
                    });
                } else {
                    setMessages(newMessages);
                    setTimeout(() => { if (isCurrent()) setIsHistoryLoaded(true); }, 150);
                }

                // アシスタントメッセージに紐付くアドオンメタデータを先読みする。
                // SSE の audio_ready イベントは発生時に1回だけ配信されるため、
                // ページリロード後に過去メッセージのバブルボタンを復元するには
                // ここで明示的にフェッチする必要がある。
                const assistantIds = newMessages
                    .filter(m => m.role === 'assistant' && m.id)
                    .map(m => m.id as string);
                if (assistantIds.length > 0) {
                    void Promise.all(
                        assistantIds.map(async (mid) => {
                            try {
                                const r = await apiFetch(
                                    `/api/addon/messages/${encodeURIComponent(mid)}/metadata`,
                                );
                                if (!r.ok) return;
                                const body = await r.json() as {
                                    metadata?: Record<string, Record<string, unknown>>;
                                };
                                const meta = body.metadata;
                                if (meta && Object.keys(meta).length > 0) {
                                    updateAddonMetadata(prev => ({
                                        ...prev,
                                        [mid]: { ...(prev[mid] ?? {}), ...meta },
                                    }));
                                }
                            } catch {
                                // 個別失敗は無視(他メッセージは継続)
                            }
                        }),
                    );
                }
            } else {
                const errorPayload: HistoryResponse | null = await res.json().catch(() => null);
                if (!isCurrent()) return;
                console.error("[DEBUG] Fetch failed", {
                    status: res.status,
                    beforeId,
                    buildingId: bid,
                    error: errorPayload?.error,
                });

                if (res.status >= 500) {
                    setBackendConnected(false);
                    setHasMore(false);
                }
                if (!beforeId) setMessages([]);
                setIsHistoryLoaded(true);
            }
        } catch (err) {
            if (!isCurrent()) return;
            console.error("Failed to load history", err);
            setBackendConnected(false);
            if (!beforeId) setIsHistoryLoaded(true);
        } finally {
            if (isCurrent()) setIsLoadingMore(false);
        }
    };

    // Region RPG: active_game の状態反映 (表示切替の判断は呼び出し側が行う)
    const applyActiveGame = (game: ActiveGame | null) => {
        activeGameRef.current = game;
        setActiveGame(game);
    };

    // ゲーム外での「セッションログを見る ⇄ 通常チャットに戻る」トグル。
    // 表示ソースが切り替わるので履歴をロードし直す
    const toggleSessionLogPeek = () => {
        updateSessionLogPeek(!sessionLogPeekRef.current);
        setMessages([]);
        setIsHistoryLoaded(false);
        fetchHistory(undefined, currentBuildingIdRef.current ?? undefined);
    };

    // 「復帰」ボタン: パーティーの現在地へ移動してゲームに戻る。
    // サーバー側で再集結 + 自動再開が発火する (lifecycle.rejoin_party)。
    // LocationSync の次 tick を待たず即時に状態同期する
    const handleRejoinGame = async () => {
        const game = activeGameRef.current;
        if (!game) return;
        try {
            const res = await apiFetch(
                `/api/world/regions/${encodeURIComponent(game.region_id)}/game/rejoin`,
                { method: 'POST' },
            );
            if (!res.ok) {
                console.error('[Game] rejoin failed', res.status);
                return;
            }
            updateSessionLogPeek(false);
            const statusRes = await apiFetch('/api/user/status');
            if (statusRes.ok) {
                const data = await statusRes.json();
                const serverBid: string | null = data.current_building_id ?? null;
                applyActiveGame((data.active_game as ActiveGame | undefined) ?? null);
                if (serverBid) {
                    updateServerBuildingId(serverBid);
                    setCurrentBuildingId(serverBid);
                    currentBuildingIdRef.current = serverBid;
                    setLostBuildingNotice(null);
                    fetchBuildingInfo(serverBid);
                    setMoveTrigger(prev => prev + 1);
                }
            }
            setMessages([]);
            setIsHistoryLoaded(false);
            fetchHistory(undefined, currentBuildingIdRef.current ?? undefined);
        } catch (e) {
            console.error('[Game] rejoin error', e);
        }
    };

    // Smart merge after AI response: updates IDs/metadata without replacing the whole array
    const syncAfterResponse = async () => {
        // Purpose: Update IDs and metadata on recently-added messages so that
        // polling dedup and scroll tracking work with server-assigned IDs.
        // Does NOT add or remove messages — polling handles new-message detection.
        try {
            const bid = currentBuildingIdRef.current;
            const params = new URLSearchParams();
            params.append('limit', '10');
            if (bid) params.append('building_id', bid);

            const res = await apiFetch(`/api/chat/history?${params.toString()}`);
            if (!res.ok) return;
            const data = await res.json();
            const serverMessages: Message[] = data.history || [];
            if (serverMessages.length === 0) return;

            setMessages(prev => {
                const result = [...prev];

                // Build lookups from server messages. 吹き出しが既に行の id を
                // 持っているとき (speak_persisted / say で id が届いた回) は id で
                // 突き合わせる — 本文の先頭一致は、スペルの結果の折りたたみや
                // 流し込み中の生テキストとの差で外れることがあり、外れると
                // 停止した回の「続きの生成」ボタンが出ない。本文の一致は id の
                // 無い吹き出しの後備。
                const serverById = new Map<string, { msg: Message; used: boolean }>();
                const serverMap = new Map<string, { msg: Message; used: boolean }>();
                for (const sm of serverMessages) {
                    const entry = { msg: sm, used: false };
                    if (sm.id) serverById.set(sm.id, entry);
                    const key = `${sm.role}:${(sm.content || '').substring(0, 120)}`;
                    serverMap.set(key, entry);
                }

                // Walk backwards through local messages, match with server
                let matched = 0;
                for (let i = result.length - 1; i >= 0; i--) {
                    const local = result[i];
                    // id を持つ吹き出しは id でだけ突き合わせる — 本文の先頭一致に
                    // 落とすと、同じ書き出しの別の行と取り違えて、印 (続きの生成)
                    // まで別の吹き出しへ写ることがある。id がサーバーの取得範囲の
                    // 外なら、その吹き出しは今回の突き合わせの対象外でよい。
                    const byId = local.id ? serverById.get(local.id) : undefined;
                    const key = `${local.role}:${(local.content || '').substring(0, 120)}`;
                    const entry = local.id ? byId : serverMap.get(key);
                    if (entry && !entry.used) {
                        // 「言い切っていない」印 (= 「続きの生成」ボタン) はサーバーの
                        // 行を正とする。返事の後始末が印を付けるのは返事の最後
                        // (流れてきたイベントより後) なので、流し込みの吹き出しに
                        // 印が届かなかった回 (停止など) もここで揃う。履歴 API は
                        // assistant の行に必ず interrupted を載せる (api/routes/chat.py)。
                        const serverInterrupted = local.role === 'assistant'
                            && typeof entry.msg.interrupted === 'boolean'
                            ? { interrupted: entry.msg.interrupted }
                            : {};
                        const syncedPhases = coerceOutputPhases(entry.msg.output_phases);
                        const syncedPulseId = entry.msg.pulse_id || local.pulse_id || local._pulse_id;
                        result[i] = {
                            ...local,
                            ...serverInterrupted,
                            id: entry.msg.id,
                            content: (!local._streaming && entry.msg.content) ? entry.msg.content : local.content,
                            avatar: entry.msg.avatar || local.avatar,
                            sender: entry.msg.sender || local.sender,
                            ...(syncedPulseId && { pulse_id: syncedPulseId }),
                            output_phases: syncedPhases ?? local.output_phases,
                            ...(!local._streaming && { _streamingPhases: undefined }),
                            images: entry.msg.images || local.images,
                            audios: entry.msg.audios || local.audios,
                            videos: entry.msg.videos || local.videos,
                            llm_usage: entry.msg.llm_usage || local.llm_usage,
                            llm_usage_total: entry.msg.llm_usage_total || local.llm_usage_total,
                            timestamp: entry.msg.timestamp || local.timestamp,
                        };
                        entry.used = true;
                        matched++;
                    }
                }

                console.log(`[syncAfterResponse] local=${prev.length} server=${serverMessages.length} matched=${matched} final=${result.length}`);
                return result;
            });

            // Force latestMessageCursorRef to the newest server-known message ID for this view.
            // This prevents polling from using a stale ref and re-adding already-seen messages.
            const newestServerId = serverMessages[serverMessages.length - 1]?.id;
            const syncTarget = resolveChatViewTarget(
                currentBuildingIdRef.current,
                activeGameRef.current,
                serverCurrentBuildingIdRef.current,
                sessionLogPeekRef.current,
            );
            if (newestServerId && syncTarget?.kind === 'building' && syncTarget.buildingId === bid) {
                latestMessageCursorRef.current = {
                    viewKey: syncTarget.viewKey,
                    messageId: newestServerId,
                };
                console.log(`[syncAfterResponse] latestMessageCursorRef forced to ${syncTarget.viewKey}:${newestServerId}`);
            }
        } catch (err) {
            console.error("syncAfterResponse failed", err);
        }
    };

    // Scroll Restoration Logic
    // Runs when messages change. If we were loading more, adjust scroll.
    useEffect(() => {
        if (isLoadingMore && chatAreaRef.current && previousScrollHeightRef.current > 0) {
            const newScrollHeight = chatAreaRef.current.scrollHeight;
            const diff = newScrollHeight - previousScrollHeightRef.current;
            if (diff > 0) {
                chatAreaRef.current.scrollTop = diff;
                console.log(`[DEBUG] Restored scroll: +${diff}px`);
            }
        }
    }, [messages, isLoadingMore]);

    const handleScroll = () => {
        if (chatAreaRef.current) {
            const { scrollTop, scrollHeight, clientHeight } = chatAreaRef.current;
            const scrolledBack = nextScrolledBack(
                isScrolledBackRef.current,
                scrollHeight - scrollTop - clientHeight,
                isUserScrollInputActive({
                    pointerDown: userScrollPointerDownRef.current,
                    lastInputAt: lastUserScrollInputAtRef.current,
                    now: performance.now(),
                }),
            );
            if (scrolledBack !== isScrolledBackRef.current) {
                isScrolledBackRef.current = scrolledBack;
                setIsScrolledBack(scrolledBack);
            }
            // Use a threshold (e.g. 10px) to catch scrolls near the top
            if (scrollTop < 10) {
                console.log(`[DEBUG] Scroll near top: hasMore=${hasMore}, isLoadingMore=${isLoadingMore}, messages.length=${messages.length}, isHistoryLoaded=${isHistoryLoaded}`);
            }
            if (scrollTop < 10 && hasMore && !isLoadingMore && messages.length > 0 && isHistoryLoaded) {
                // Determine the oldest message ID
                const oldestId = messages[0].id;
                console.log(`[DEBUG] Triggering fetchHistory with before=${oldestId}`);
                if (oldestId) {
                    fetchHistory(oldestId);
                }
            }
        }
    };

    // ログ (.chatArea) の上での利用者のスクロールの操作を覚える (handleScroll が読む)。
    // ポインタは、ログの上で押された (onPointerDown) ときから、どこで離されたときまで
    // 押されている間とみなす。スクロールのキーは、入力欄などの文字を打つ場所で押されたものは
    // 数えない (ログをスクロールしないので)。
    useEffect(() => {
        const releasePointer = () => {
            userScrollPointerDownRef.current = false;
        };
        const onKeyDown = (event: KeyboardEvent) => {
            if (!USER_SCROLL_KEYS.has(event.key)) return;
            const target = event.target;
            if (target instanceof HTMLElement) {
                if (target.isContentEditable) return;
                if (target.closest('input, textarea, select')) return;
                const chatArea = chatAreaRef.current;
                if (target !== document.body && chatArea && !chatArea.contains(target)) return;
            }
            markUserScrollInput();
        };
        window.addEventListener('pointerup', releasePointer);
        window.addEventListener('pointercancel', releasePointer);
        window.addEventListener('keydown', onKeyDown);
        return () => {
            window.removeEventListener('pointerup', releasePointer);
            window.removeEventListener('pointercancel', releasePointer);
            window.removeEventListener('keydown', onKeyDown);
        };
    }, [markUserScrollInput]);

    const fetchBuildingInfo = async (overrideBuildingId?: string) => {
        try {
            const bid = overrideBuildingId || currentBuildingIdRef.current;
            if (!bid) {
                // 起動直後の /api/user/status 完了前に呼ばれた場合は何もしない。
                // 引数なしで叩くと server-global の user_current_building_id に
                // 汚染されうる (エリス上書き事故の遠因)。
                return;
            }
            const res = await apiFetch(`/api/info/details?building_id=${encodeURIComponent(bid)}`);
            if (res.ok) {
                const data = await res.json();
                setCurrentBuildingName(data.name || 'SAIVerse');
            }
        } catch (err) {
            console.error('Failed to fetch building info', err);
        }
    };

    // CityMap で家アイコンをクリックされたとき: 閲覧モードで建物を切り替える。
    // C-1 (intent §C): サーバ側の CURRENT_BUILDINGID は据え置きのまま、 UI 上の
    // 表示建物だけ切り替える (= 閲覧)。 実際の入室は発言時に /chat/utter が
    // atomic に行う。
    const handleSelectBuildingFromMap = (buildingId: string) => {
        if (!buildingId) return;
        if (currentBuildingId === buildingId) {
            // 既に表示中の Building ならモーダルを閉じるだけ
            setIsMapModalOpen(false);
            return;
        }
        setCurrentBuildingId(buildingId);
        currentBuildingIdRef.current = buildingId;
        setLostBuildingNotice(null);
        // 建物を選んだ = その建物のログを見たい。セッションログ閲覧は解除
        updateSessionLogPeek(false);
        setMessages([]);
        setIsHistoryLoaded(false);
        fetchHistory(undefined, buildingId);
        fetchBuildingInfo(buildingId);
        setMoveTrigger(prev => prev + 1);
        setIsMapModalOpen(false);
    };

    // サイドバーで部屋をクリックしたときの表示切り替え。
    // C-1 閲覧モード (intent §C): サーバ側の CURRENT_BUILDINGID は変えず、
    // UI 上の表示建物だけ切り替える。 サーバへの move は発言時に
    // /chat/utter が atomic に行う (= C-2)。
    // 移動イベントの部屋名リンク (saiverse://building/<id>) からも同じ関数を呼ぶ
    // ので、両者の挙動は定義ごと一つ。
    const viewBuilding = (buildingId: string) => {
        if (!buildingId) return;
        setCurrentBuildingId(buildingId);
        currentBuildingIdRef.current = buildingId;
        setLostBuildingNotice(null);
        // 建物を選んだ = その建物のログを見たい。セッションログ閲覧は解除
        updateSessionLogPeek(false);
        setMessages([]);
        setIsHistoryLoaded(false);
        fetchHistory(undefined, buildingId);
        fetchBuildingInfo(buildingId);
        setMoveTrigger(prev => prev + 1);
        // チャット閲覧目的の遷移なのでマップは閉じる
        setIsMapModalOpen(false);
    };
    // リンクのクリックハンドラ (上の handleNavigateBuildingFromLink) に最新の
    // 実装を渡す。commit 後に差し替わるので、クリック時には必ず最新が入っている。
    useEffect(() => {
        viewBuildingRef.current = viewBuilding;
    });

    // Esc キーでマップモーダルを閉じる
    useEffect(() => {
        if (!isMapModalOpen) return;
        const handler = (e: globalThis.KeyboardEvent) => {
            if (e.key === 'Escape') setIsMapModalOpen(false);
        };
        window.addEventListener('keydown', handler);
        return () => window.removeEventListener('keydown', handler);
    }, [isMapModalOpen]);

    useEffect(() => {
        // Fetch current building_id for multi-device safety
        apiFetch('/api/user/status')
            .then(res => {
                if (!res.ok) {
                    setBackendConnected(false);
                    return null;
                }
                setBackendConnected(true);
                return res.json();
            })
            .then(data => {
                if (data?.current_building_id) {
                    setCurrentBuildingId(data.current_building_id);
                    currentBuildingIdRef.current = data.current_building_id;
                    setLostBuildingNotice(null);
                    updateServerBuildingId(data.current_building_id);
                }
                rememberUserIdentity(data);
                applyActiveGame(data?.active_game ?? null);
                // Start both ordinary and game history only after the room and game
                // refs are known. A request without a room cannot confirm pagination.
                if (data?.current_building_id) {
                    setMessages([]);
                    setIsHistoryLoaded(false);
                    fetchHistory(undefined, data.current_building_id);
                    fetchBuildingInfo(data.current_building_id);
                }
            })
            .catch(() => setBackendConnected(false));
        // Check for unread announcements (and poll every 30 minutes)
        const checkAnnouncements = () => {
            // Check if announcements monitoring is enabled before fetching
            apiFetch('/api/config/announcements-monitor')
                .then(res => res.ok ? res.json() : null)
                .then(cfg => {
                    if (cfg && !cfg.enabled) return;  // Skip if disabled
                    return apiFetch('/api/system/announcements')
                        .then(res => res.ok ? res.json() : null)
                        .then(data => {
                            if (data?.announcements?.length > 0) {
                                const raw = JSON.stringify(data.announcements);
                                let hash = 5381;
                                for (let i = 0; i < raw.length; i++) {
                                    hash = ((hash << 5) + hash + raw.charCodeAt(i)) | 0;
                                }
                                const currentHash = (hash >>> 0).toString(16);
                                const savedHash = localStorage.getItem('saiverse_announcements_hash');
                                setHasUnreadAnnouncements(currentHash !== savedHash);
                            }
                        });
                })
                .catch(() => { /* ignore */ });
        };
        checkAnnouncements();
        const announcementInterval = setInterval(checkAnnouncements, 30 * 60 * 1000);

        // Also check when the tab becomes visible again
        const onVisibilityChange = () => {
            if (document.visibilityState === 'visible') checkAnnouncements();
        };
        document.addEventListener('visibilitychange', onVisibilityChange);

        return () => {
            clearInterval(announcementInterval);
            document.removeEventListener('visibilitychange', onVisibilityChange);
        };
    }, []);

    // サーバーの設定と状態の読み込み — 開いた時と、サーバーに繋がり直した時の両方で行う。
    // ブラウザがサーバーの起動完了より先に開くと、開いた時の問い合わせは全部失敗する。
    // 一度きりにしていると、起動時の警告や埋め込みの再計算バナーが、繋がった後も
    // 出ないままになる (2026-10-13 の本番移行で実際に起きた)。
    useEffect(() => {
        if (!backendConnected) return;
        // Fetch saved playbook setting and params from server.
        // Legacy values from the pre-Phase 3 era (meta_user / meta_user_manual /
        // meta_simple_speak, and the old track_user_conversation explicit
        // selection) are collapsed to "auto" because the new 2-mode UI only
        // recognises null and the TOOL_MODE_SELECTED sentinel.
        apiFetch('/api/config/playbook')
            .then(res => res.ok ? res.json() : null)
            .then(data => {
                if (data) {
                    if (data.playbook === TOOL_MODE_SELECTED) {
                        setSelectedPlaybook(TOOL_MODE_SELECTED);
                    } else {
                        setSelectedPlaybook(null);
                    }
                    if (data.args && Object.keys(data.args).length > 0) {
                        setPlaybookArgs(data.args);
                    }
                }
            })
            .catch(err => console.error('Failed to load playbook setting', err));

        // Fetch current model setting
        Promise.all([
            apiFetch('/api/config/config').then(res => res.ok ? res.json() : null),
            apiFetch('/api/config/models').then(res => res.ok ? res.json() : null)
        ]).then(([config, models]) => {
            if (config?.current_model && models) {
                const modelId = config.current_model;
                const modelInfo = models.find((m: { id: string; name: string; rate_limit?: { rpd: number; reset_timezone: string } | null }) => m.id === modelId);
                setSelectedModel(modelId);
                setSelectedModelDisplayName(modelInfo?.name || '');
                setSelectedModelRateLimit(modelInfo?.rate_limit || null);
            }
        }).catch(err => console.error('Failed to load model setting', err));

        // Fetch startup warnings
        apiFetch('/api/config/startup-warnings')
            .then(res => res.ok ? res.json() : null)
            .then(data => {
                if (data?.warnings?.length > 0) {
                    setStartupWarnings(data.warnings.map((w: { message: string }) => w.message));
                    setShowStartupWarnings(true);
                }
            })
            .catch(err => console.error('Failed to fetch startup warnings', err));

        // Check timezone mismatch
        apiFetch('/api/db/tables/city')
            .then(res => res.ok ? res.json() : null)
            .then(cities => {
                if (!cities || cities.length === 0) return;
                const city = cities[0];
                const cityTz = city.TIMEZONE || 'UTC';
                const browserTz = Intl.DateTimeFormat().resolvedOptions().timeZone;
                if (cityTz !== browserTz) {
                    const dismissKey = `saiverse_tz_dismissed_${cityTz}_${browserTz}`;
                    if (!localStorage.getItem(dismissKey)) {
                        setTzMismatch({ cityTz, browserTz, cityId: city.CITYID });
                    }
                }
            })
            .catch(err => console.error('Timezone check failed:', err));

        // Check if embedding model changed and reembed is needed
        apiFetch('/api/config/reembed-check')
            .then(res => res.ok ? res.json() : null)
            .then(data => {
                // 再計算の実行中に繋がり直したときは、走っているバナーを置き換えない
                if (data?.needed && !isReembeddingAllRef.current) {
                    setReembedNeeded({ persona_ids: data.persona_ids, message: data.message });
                }
            })
            .catch(err => console.error('Failed to check reembed', err));

        // Check for updates (respects update-check toggle)
        apiFetch('/api/config/update-check')
            .then(res => res.ok ? res.json() : null)
            .then(cfg => {
                if (cfg && !cfg.enabled) return;  // Skip if disabled
                return apiFetch('/api/system/version')
                    .then(res => res.ok ? res.json() : null)
                    .then(data => {
                        if (data?.version) {
                            setAppStateVersion(data.version);
                        }
                        if (data?.update_available) {
                            setUpdateAvailable({
                                version: data.latest_version,
                                url: data.latest_release_url || '',
                                returnToStable: isStableCaughtUp(data),
                            });
                        }
                    });
            })
            .catch(() => { /* ignore - backend may not support this endpoint yet */ });
    }, [backendConnected]);

    // RPD usage polling - fetch when model has rate_limit, poll every 60 seconds
    useEffect(() => {
        if (!selectedModel || !selectedModelRateLimit) {
            setRpdUsage(null);
            return;
        }

        const fetchRpd = () => {
            apiFetch(`/api/usage/rpd?model_id=${encodeURIComponent(selectedModel)}`)
                .then(res => res.ok ? res.json() : null)
                .then((data: { model_id: string; used: number; limit: number }[] | null) => {
                    if (data && data.length > 0) {
                        setRpdUsage({ used: data[0].used, limit: data[0].limit });
                    } else {
                        setRpdUsage(null);
                    }
                })
                .catch(() => setRpdUsage(null));
        };

        fetchRpd();
        const interval = setInterval(fetchRpd, 60_000);
        return () => clearInterval(interval);
    }, [selectedModel, selectedModelRateLimit]);

    // Handle building deletion from WorldEditor — switch to another building
    // if the current building was the one deleted.
    useEffect(() => {
        const handleBuildingDeleted = async (e: Event) => {
            const deletedId = (e as CustomEvent).detail?.buildingId;
            if (!deletedId) return;

            if (currentBuildingIdRef.current === deletedId) {
                // 引っ越し先が見つからなかったとき、削除済みの建物を表示し続けない
                // (履歴取得も発言先も存在しない ID を使い続けて詰む)。表示先を
                // 手放して案内を出し、ユーザーに建物を選び直してもらう。
                // サーバー上の現在地は削除ガードにより有効なままなので
                // updateServerBuildingId は触らない。
                const enterLostBuilding = (kind: 'empty' | 'error') => {
                    // 待っている間にユーザーが別の建物を選んでいたら、その表示を奪わない
                    if (currentBuildingIdRef.current !== deletedId) return;
                    setCurrentBuildingId(null);
                    currentBuildingIdRef.current = null;
                    setCurrentBuildingName('SAIVerse');
                    setMessages([]);
                    // 新着ポーリングは building_id 無しだとサーバーの現在地へ
                    // 落ちるので、削除済みの建物の最新 ID を控えから外して止める
                    latestMessageCursorRef.current = null;
                    setIsHistoryLoaded(true);
                    setLostBuildingNotice(kind);
                    setMoveTrigger(prev => prev + 1);
                };
                // Current building was deleted — move to the first available building
                try {
                    const res = await apiFetch('/api/user/buildings');
                    if (!res.ok) {
                        console.error('Failed to fetch buildings after deletion', res.status);
                        enterLostBuilding('error');
                    } else {
                        const data = await res.json();
                        const buildings = data.buildings || [];
                        if (buildings.length === 0) {
                            enterLostBuilding('empty');
                        } else {
                            const target = buildings[0];
                            const moveRes = await apiFetch('/api/user/move', {
                                method: 'POST',
                                headers: { 'Content-Type': 'application/json' },
                                body: JSON.stringify({
                                    target_building_id: target.id,
                                    // 発言と同じ CAS — 一覧取得から移動までの間に別の
                                    // デバイスが移動していたら上書きせず、下の 409 分岐が
                                    // サーバーの現在地へ同期する
                                    expected_from_building_id: serverCurrentBuildingIdRef.current,
                                }),
                            });
                            // 実際の到着地はサーバーの応答が真実 — Region 内部への
                            // 直行は入口で止まる (region.md §2.5) し、CAS 競合の 409 も
                            // detail.current_building_id で真の現在地を運ぶ (並行する
                            // 別クライアントの移動が先に通っていた場合の復旧先)
                            let arrivedId: string | null = null;
                            try {
                                const moveData = await moveRes.json();
                                if (moveRes.ok) {
                                    arrivedId = moveData?.current_building_id || target.id;
                                } else if (moveRes.status === 409) {
                                    arrivedId = moveData?.detail?.current_building_id || null;
                                }
                            } catch { /* ignore JSON parse */ }
                            if (moveRes.ok && !arrivedId) arrivedId = target.id;
                            if (arrivedId) {
                                setCurrentBuildingId(arrivedId);
                                currentBuildingIdRef.current = arrivedId;
                                // 発言の CAS (expected_from_building_id) が読む控えも
                                // 同じ応答から同期する — ここを残すと復旧直後の発言が
                                // 古い現在地を期待値に送って一回無駄に弾かれる
                                updateServerBuildingId(arrivedId);
                                setMessages([]);
                                setIsHistoryLoaded(false);
                                fetchHistory(undefined, arrivedId);
                                fetchBuildingInfo(arrivedId);
                                setMoveTrigger(prev => prev + 1);
                                setLostBuildingNotice(null);
                            } else {
                                // 移動に失敗し、サーバーからも真の現在地が返らなかった
                                console.error('Failed to move after building deletion', moveRes.status);
                                enterLostBuilding('error');
                            }
                        }
                    }
                } catch (err) {
                    console.error('Failed to handle building deletion', err);
                    enterLostBuilding('error');
                }
            } else {
                // Another building was deleted — just refresh building info
                // to ensure sidebar/right panel are up to date
                fetchBuildingInfo();
                setMoveTrigger(prev => prev + 1);
            }
        };
        window.addEventListener('building-deleted', handleBuildingDeleted);
        return () => window.removeEventListener('building-deleted', handleBuildingDeleted);
    }, []);

    // Polling for new messages (schedule-triggered persona speech, etc.)
    // Cursor is bound to the active viewKey so switching to an empty room
    // never reuses the previous room's message ID.
    const latestMessageCursorRef = useRef<PollingCursor | null>(null);

    // Keep ref updated with latest message ID for the active view
    useEffect(() => {
        const target = resolveChatViewTarget(
            currentBuildingIdRef.current,
            activeGameRef.current,
            serverCurrentBuildingIdRef.current,
            sessionLogPeekRef.current,
        );
        latestMessageCursorRef.current = buildPollingCursor(target, messages);
    }, [messages]);

    useEffect(() => {
        if (!isHistoryLoaded) return; // Don't poll until initial load is done

        const pollInterval = setInterval(async () => {
            if (isProcessingRef.current) return; // Skip polling during active request
            const pollTarget = resolveChatViewTarget(
                currentBuildingIdRef.current,
                activeGameRef.current,
                serverCurrentBuildingIdRef.current,
                sessionLogPeekRef.current,
            );
            if (!pollTarget) return;

            try {
                const cursor = latestMessageCursorRef.current;
                const hasMatchingCursor = !!cursor && cursor.viewKey === pollTarget.viewKey;
                const pollUrl = buildPollUrl(pollTarget, cursor, 50);
                const res = await apiFetch(pollUrl);
                if (res.ok) {
                    const data = await res.json();
                    const currentTarget = resolveChatViewTarget(
                        currentBuildingIdRef.current,
                        activeGameRef.current,
                        serverCurrentBuildingIdRef.current,
                        sessionLogPeekRef.current,
                    );
                    if (!currentTarget || currentTarget.viewKey !== pollTarget.viewKey) return;

                    const newMessages: Message[] = data.history || [];

                    if (newMessages.length > 0) {
                        console.log(`[Polling] Found ${newMessages.length} new message(s)`);
                        setMessages(prev => {
                            // Deduplicate
                            const existingIds = new Set(prev.map(m => m.id));
                            const filtered = newMessages.filter(m => !m.id || !existingIds.has(m.id));
                            if (filtered.length === 0) return prev;
                            return [...prev, ...filtered];
                        });
                        if (!hasMatchingCursor && data.has_more === true) {
                            setHasMore(true);
                        }
                        setMoveTrigger(prev => prev + 1);
                    }
                }
            } catch (err) {
                console.error("[Polling] Failed to check for new messages", err);
            }
        }, 5000); // Poll every 5 seconds

        return () => clearInterval(pollInterval);
    }, [isHistoryLoaded]);

    // 停止ボタンの判断材料 (docs/intent/stop_button.md): 表示している建物に、
    // 止められる処理が走っているペルソナがいるか。画面側の状態 (loadingStatus は
    // この画面から送った発言の返事を待つ間だけ立つ) ではなくサーバーの記録で決める
    // — リロード後・ペルソナの自律の行動・別のタブからの送信でも出すため。
    // 表示している建物が変わったらすぐ、その後は 3 秒ごとに問い合わせる。
    // 答えはどの建物についての答えかと組で持ち、表示中の建物の答えだけを使う
    // (建物を切り替えた直後に、前の建物の答えでボタンを出さないため)。
    const [serverRunning, setServerRunning] = useState<{ buildingId: string; running: boolean } | null>(null);
    const serverRunningHere = !!serverRunning
        && serverRunning.running
        && serverRunning.buildingId === currentBuildingId;
    const refreshServerRunningRef = useRef<() => void>(() => {});
    useEffect(() => {
        const bid = currentBuildingId;
        if (!bid) {
            refreshServerRunningRef.current = () => {};
            return;
        }
        let disposed = false;
        const check = async () => {
            try {
                const res = await apiFetch(`/api/chat/running?building_id=${encodeURIComponent(bid)}`);
                if (!res.ok) return;
                const data = await res.json();
                if (!disposed && currentBuildingIdRef.current === bid) {
                    const running = !!data.running;
                    // 答えが前回と同じなら state を差し替えない — 3 秒ごとに
                    // 画面全体 (Home) を描き直さないため (入力のもたつきの原因になる)。
                    setServerRunning(prev => (
                        prev && prev.buildingId === bid && prev.running === running
                            ? prev
                            : { buildingId: bid, running }
                    ));
                }
            } catch (err) {
                console.error('[RunningPoll] Failed to check running generation', err);
            }
        };
        // タブが裏にある間は問い合わせない。表に戻ったらすぐ一度確かめる。
        const tick = () => {
            if (typeof document !== 'undefined' && document.hidden) return;
            void check();
        };
        const onVisible = () => {
            if (!document.hidden) void check();
        };
        refreshServerRunningRef.current = () => { void check(); };
        void check();
        const timer = setInterval(tick, 3000);
        document.addEventListener('visibilitychange', onVisible);
        return () => {
            disposed = true;
            clearInterval(timer);
            document.removeEventListener('visibilitychange', onVisible);
        };
    }, [currentBuildingId]);

    // Server-driven user movement sync (game_move_party / end_game 控室帰還など):
    // サーバー側の実在地 (serverCurrentBuildingIdRef との差分) が変わった時だけ
    // 画面を追従させる。閲覧モード (currentBuildingIdRef ≠ 実在地) で他の建物を
    // 見ている間は、サーバー位置が動かない限り何もしない。
    useEffect(() => {
        if (!isHistoryLoaded) return;

        const syncInterval = setInterval(async () => {
            if (isProcessingRef.current) return; // ストリーミング中は画面を奪わない
            try {
                const res = await apiFetch('/api/user/status');
                if (!res.ok) return;
                const data = await res.json();
                rememberUserIdentity(data);
                const serverBid: string | null = data.current_building_id ?? null;
                const oldServerBid = serverCurrentBuildingIdRef.current;
                const game = (data.active_game as ActiveGame | undefined) ?? null;
                const prevGame = activeGameRef.current;

                const serverMoved = !!serverBid && !!oldServerBid && serverBid !== oldServerBid;
                // 「いまセッションログを表示しているか」:
                // Region 内 = 閲覧先 = 実在地のとき / Region 外 = トグル ON のとき
                const wasShowingLog = !!prevGame && (prevGame.inside
                    ? !!oldServerBid && currentBuildingIdRef.current === oldServerBid
                    : sessionLogPeekRef.current);

                if (serverBid) updateServerBuildingId(serverBid);
                applyActiveGame(game);

                // ログ閲覧トグルは「ゲーム外に居る」状態にのみ意味がある。
                // ゲーム終了 / Region 内への移動でその状態が消えたらリセットする
                if ((!game || game.inside) && sessionLogPeekRef.current) {
                    updateSessionLogPeek(false);
                }

                if (serverMoved) {
                    // サーバー発の移動 (= ゲームの物語が動いた)。画面を追従させる
                    console.log(`[LocationSync] Server moved user: ${oldServerBid} -> ${serverBid}`);
                    setCurrentBuildingId(serverBid);
                    currentBuildingIdRef.current = serverBid;
                    setLostBuildingNotice(null);
                    fetchBuildingInfo(serverBid);
                    setMoveTrigger(prev => prev + 1);
                }

                const nowShowingLog = !!game && (game.inside
                    ? currentBuildingIdRef.current === serverCurrentBuildingIdRef.current
                    : sessionLogPeekRef.current);
                // セッションログ → 同一セッションのログ なら表示は連続している
                const logContinues = wasShowingLog && nowShowingLog
                    && prevGame!.region_id === game!.region_id;
                const viewSourceChanged = serverMoved || (wasShowingLog !== nowShowingLog);
                if (viewSourceChanged && !logContinues) {
                    setMessages([]);
                    setIsHistoryLoaded(false);
                    fetchHistory(undefined, currentBuildingIdRef.current ?? undefined);
                }
            } catch {
                // backend 不達は再接続ポーリング側が面倒を見る
            }
        }, 5000);

        return () => clearInterval(syncInterval);
    }, [isHistoryLoaded]);

    // Backend reconnection polling
    // During update: poll regardless of connection status (detect shutdown + restart)
    // Otherwise: only poll when disconnected
    useEffect(() => {
        if (isShuttingDown) return;
        if (!isUpdating && backendConnected) return;

        const reconnectInterval = setInterval(async () => {
            try {
                const res = await apiFetch('/api/user/status');
                if (res.ok) {
                    if (!backendConnected) {
                        setBackendConnected(true);
                        if (!currentBuildingIdRef.current) {
                            // 表示先が無いまま再接続した (表示中の建物が削除された後の
                            // 案内表示中や、起動時に一度も繋がらなかったとき)。引数なしの
                            // fetchHistory は building_id 無しでサーバーの現在地の履歴へ
                            // 落ちるので、案内の画面に別の建物のログが流れ込む。先に
                            // サーバーの現在地を採用してから読み込む。
                            let serverBid: string | null = null;
                            try {
                                const data = await res.json();
                                serverBid = data?.current_building_id ?? null;
                            } catch (err) {
                                // 黙って飲むと「再接続したのに何も読み込まれない」の
                                // 切り分けができなくなる
                                console.error('Failed to parse status after reconnection', err);
                            }
                            if (serverBid) {
                                setCurrentBuildingId(serverBid);
                                currentBuildingIdRef.current = serverBid;
                                updateServerBuildingId(serverBid);
                                setLostBuildingNotice(null);
                                setMessages([]);
                                fetchHistory(undefined, serverBid);
                                fetchBuildingInfo(serverBid);
                                setMoveTrigger(prev => prev + 1);
                            }
                            // サーバーにも現在地が無いなら読むものが無い — 案内のまま待つ
                        } else {
                            // Refresh data after reconnection
                            fetchHistory();
                            fetchBuildingInfo();
                        }

                        // If we were updating, reload once so the browser runs the
                        // screen the update just built (the updater stops the
                        // frontend server, rebuilds it and starts it again; the
                        // code still loaded in this tab is the previous version's).
                        // The completion toast is shown after the reload.
                        if (isUpdating) {
                            setIsUpdating(false);
                            setUpdatingLabel('');
                            sessionStorage.removeItem('saiverse_updating');
                            sessionStorage.removeItem('saiverse_updating_label');
                            sessionStorage.setItem('saiverse_update_finished', 'true');
                            window.location.reload();
                            return;
                        }
                    }
                    // backendConnected && isUpdating: backend hasn't shut down yet, keep waiting
                } else if (res.status >= 500 && backendConnected) {
                    // The frontend server answered but could not reach the backend
                    // (the proxy returns 5xx while the backend restarts). Without
                    // this, an update where the frontend server itself stays up
                    // never saw the disconnect, so it never saw the reconnect
                    // either and "Updating" spun forever.
                    setBackendConnected(false);
                }
            } catch {
                // Backend not responding
                if (backendConnected) {
                    setBackendConnected(false);
                }
            }
        }, isUpdating ? 2000 : 10000); // Poll faster during update/restart

        return () => clearInterval(reconnectInterval);
    }, [backendConnected, isUpdating, isShuttingDown]);

    // 再起動・更新の完了で読み直した直後: 完了の知らせをここで出す (読み直す前に出すと消えるため)。
    useEffect(() => {
        if (sessionStorage.getItem('saiverse_update_finished') !== 'true') return;
        sessionStorage.removeItem('saiverse_update_finished');
        const doneLabel = sessionStorage.getItem('saiverse_updating_done_label') || '';
        sessionStorage.removeItem('saiverse_updating_done_label');
        const toastId = `update-complete-${Date.now()}`;
        setToasts(prev => [
            ...prev,
            { id: toastId, content: doneLabel || uiText('app.page.updateCompleteToast') },
        ]);
        // 片付けの関数は返さない: 開発モードの二重実行で掃除だけが走ると、
        // 旗はもう消えているので知らせが画面に残り続ける。
        setTimeout(() => setToasts(prev => prev.filter(t => t.id !== toastId)), 5000);
    }, []);

    // 設定画面からチャンネルを切り替えたとき・再起動・オフラインのバックアップ/復元も、
    // 更新ボタンと同じ「再起動待ち」に乗せる。
    useEffect(() => {
        const onUpdateStarted = (event: Event) => {
            const detail = (
                event as CustomEvent<{ version?: string; label?: string; completedLabel?: string }>
            ).detail;
            const version = detail?.version || '';
            const label = detail?.label || '';
            const completedLabel = detail?.completedLabel || '';
            updatingTargetVersion.current = version;
            setUpdatingLabel(label);
            setIsUpdating(true);
            sessionStorage.setItem('saiverse_updating', 'true');
            if (label) {
                sessionStorage.setItem('saiverse_updating_label', label);
            } else {
                sessionStorage.removeItem('saiverse_updating_label');
            }
            if (completedLabel) {
                sessionStorage.setItem('saiverse_updating_done_label', completedLabel);
            } else {
                sessionStorage.removeItem('saiverse_updating_done_label');
            }
            setUpdateAvailable(null);
        };
        window.addEventListener(UPDATE_STARTED_EVENT, onUpdateStarted);
        const onShutdownStarted = () => {
            setIsShuttingDown(true);
            setIsUpdating(false);
            setUpdatingLabel('');
            sessionStorage.removeItem('saiverse_updating');
            sessionStorage.removeItem('saiverse_updating_label');
            sessionStorage.removeItem('saiverse_updating_done_label');
            setUpdateAvailable(null);
        };
        window.addEventListener(SHUTDOWN_STARTED_EVENT, onShutdownStarted);
        return () => {
            window.removeEventListener(UPDATE_STARTED_EVENT, onUpdateStarted);
            window.removeEventListener(SHUTDOWN_STARTED_EVENT, onShutdownStarted);
        };
    }, []);

    // --- Reembed handlers ---
    const handleReembedAll = async () => {
        if (!reembedNeeded || isReembeddingAll) return;
        setIsReembeddingAll(true);
        setReembedBannerProgress('Starting...');

        for (const personaId of reembedNeeded.persona_ids) {
            try {
                setReembedBannerProgress(`Re-embedding ${personaId}...`);
                const res = await apiFetch(`/api/people/${personaId}/reembed`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ force: true }),
                });
                if (!res.ok) continue;

                // Poll until done
                let done = false;
                while (!done) {
                    await new Promise(r => setTimeout(r, 1500));
                    const statusRes = await apiFetch(`/api/people/${personaId}/reembed/status`);
                    if (!statusRes.ok) break;
                    const status = await statusRes.json();
                    if (status.running) {
                        setReembedBannerProgress(`${personaId}: ${status.message || `${status.progress}/${status.total}`}`);
                    } else {
                        done = true;
                    }
                }
            } catch (err) {
                console.error(`Reembed failed for ${personaId}`, err);
            }
        }

        setIsReembeddingAll(false);
        setReembedBannerProgress(null);
        setReembedNeeded(null);
    };

    const handleReembedLater = () => {
        setReembedNeeded(null);
        const toastId = `reembed-later-${Date.now()}`;
        setToasts(prev => [...prev, { id: toastId, content: uiText("app.page.text005") }]);
        setTimeout(() => setToasts(prev => prev.filter(t => t.id !== toastId)), 8000);
    };

    const handleTriggerUpdate = async () => {
        if (!updateAvailable) return;
        const confirmed = window.confirm(
            uiText('app.page.updateConfirm', { p1: updateAvailable.version })
        );
        if (!confirmed) return;

        try {
            const res = await apiFetch('/api/system/update', { method: 'POST' });
            if (res.ok) {
                updatingTargetVersion.current = updateAvailable.version;
                setUpdatingLabel('');
                setIsUpdating(true);
                sessionStorage.setItem('saiverse_updating', 'true');
                sessionStorage.removeItem('saiverse_updating_label');
                sessionStorage.removeItem('saiverse_updating_done_label');
                setUpdateAvailable(null);
            } else {
                // Surface the server's reason (e.g. the list of locally modified
                // files behind a 409) instead of a generic message.
                let detail = '';
                try {
                    const body = await res.json();
                    if (body && typeof body.detail === 'string' && body.detail.trim()) {
                        detail = body.detail.trim();
                    }
                } catch {
                    // non-JSON body: fall back to the generic text
                }
                const toastId = `update-error-${Date.now()}`;
                setToasts(prev => [...prev, { id: toastId, content: detail || uiText('app.page.updateStartFailed') }]);
                setTimeout(() => setToasts(prev => prev.filter(t => t.id !== toastId)), detail ? 15000 : 5000);
            }
        } catch {
            const toastId = `update-error-${Date.now()}`;
            setToasts(prev => [...prev, { id: toastId, content: uiText('app.page.updateBackendUnreachable') }]);
            setTimeout(() => setToasts(prev => prev.filter(t => t.id !== toastId)), 5000);
        }
    };

    // アーリーアクセス版の手元で正式版が追いついたとき、通知の帯から安定版へ戻る。
    // 戻るのに同意は要らないが、安定版の最新に切り替わることだけは確認する。
    const handleReturnToStable = async () => {
        if (!updateAvailable) return;
        const target = updateAvailable.version;
        if (!window.confirm(uiText("app.page.returnToStableConfirm", { p1: target }))) return;
        const result = await requestChannelSwitch('stable', false);
        if (result.ok) {
            updatingTargetVersion.current = target;
            setUpdatingLabel('');
            setIsUpdating(true);
            sessionStorage.setItem('saiverse_updating', 'true');
            sessionStorage.removeItem('saiverse_updating_label');
            sessionStorage.removeItem('saiverse_updating_done_label');
            setUpdateAvailable(null);
            return;
        }
        const content = result.detail
            || (result.unreachable ? uiText("app.page.channelSwitchUnreachable") : uiText("app.page.channelSwitchFailed"));
        const toastId = `update-error-${Date.now()}`;
        setToasts(prev => [...prev, { id: toastId, content }]);
        setTimeout(() => setToasts(prev => prev.filter(t => t.id !== toastId)), result.detail ? 15000 : 5000);
    };

    const handleTzUpdate = async () => {
        if (!tzMismatch) return;
        setTzUpdating(true);
        try {
            const cities = await fetchAllTableRows<any>('city');
            const city = cities.find((c: any) => c.CITYID === tzMismatch.cityId);
            if (!city) throw new Error('City not found');

            const res = await apiFetch(`/api/world/cities/${city.CITYID}`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    name: city.CITYNAME,
                    description: city.DESCRIPTION || '',
                    online_mode: city.START_IN_ONLINE_MODE ?? false,
                    ui_port: city.UI_PORT,
                    api_port: city.API_PORT,
                    timezone: tzMismatch.browserTz,
                })
            });
            if (!res.ok) throw new Error('Failed to update timezone');

            const toastId = `tz-update-${Date.now()}`;
            setToasts(prev => [...prev, { id: toastId, content: uiText("app.page.text006", { p1: tzMismatch.browserTz }) }]);
            setTimeout(() => setToasts(prev => prev.filter(t => t.id !== toastId)), 5000);
            setTzMismatch(null);
        } catch (err) {
            console.error('Failed to update timezone:', err);
            const toastId = `tz-error-${Date.now()}`;
            setToasts(prev => [...prev, { id: toastId, content: uiText("app.page.text007") }]);
            setTimeout(() => setToasts(prev => prev.filter(t => t.id !== toastId)), 5000);
        } finally {
            setTzUpdating(false);
        }
    };

    const handleTzDismiss = () => {
        if (tzMismatch) {
            const dismissKey = `saiverse_tz_dismissed_${tzMismatch.cityTz}_${tzMismatch.browserTz}`;
            localStorage.setItem(dismissKey, 'true');
        }
        setTzMismatch(null);
    };

    const handlePermissionResponse = useCallback(async (requestId: string, decision: string) => {
        setPermissionRequest(null);
        try {
            await apiFetch('/api/chat/permission-response', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ request_id: requestId, decision }),
            });
        } catch (e) {
            console.error('Failed to send permission response', e);
        }
    }, []);

    const handleSpellConfirmResponse = useCallback(async (requestId: string, decision: string, editedText?: string) => {
        setSpellConfirm(null);
        try {
            await apiFetch('/api/chat/spell-confirmation-response', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ request_id: requestId, decision, edited_text: editedText }),
            });
        } catch (e) {
            console.error('Failed to send spell confirmation response', e);
        }
    }, []);

    const handleChronicleConfirmResponse = useCallback(async (requestId: string, decision: string) => {
        setChronicleConfirm(null);
        try {
            await apiFetch('/api/chat/permission-response', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ request_id: requestId, decision }),
            });
        } catch (e) {
            console.error('Failed to send chronicle confirm response', e);
        }
    }, []);

    // ------------------------------------------------------------------
    // 応答ストリームの読み手
    //
    // 送信・続きの生成・やり直しの三つの入口が同じ読み手を共有する。入口ごとに
    // 書き分けると、片方だけ直った分岐がいずれ必ず生まれる。
    // 設計: docs/issues/user_utterance_path_failure_inventory.md
    // ------------------------------------------------------------------

    // 画面に出る案内 (エラー・お知らせ) は、いまの状態の表示であって履歴では
    // ない。サーバーには保存されず、別の建物を見て戻ったりページを開き直すと
    // 消える — その揮発性に合わせて、**次の操作を始めたら消す** (2026-08-26
    // まはー裁定)。時間では消さない: 読んでいない可能性が普通にあるので、
    // 消える引き金はユーザーの操作だけにする。
    //
    // isError / isWarning / isInfo が立つのは画面側で作った案内だけで、履歴から
    // 復元した発言には付かない (履歴はサーバーの行をそのまま並べる)。だから
    // この条件で本物の発言を巻き込むことはない。印を持たない system の
    // お知らせ行はサーバー由来なので残す。
    const clearTransientNotices = () => {
        setMessages(prev => prev.filter(
            m => !m.isError && !m.isWarning && !m.isInfo,
        ));
    };

    // やり直しても結果が変わらない終わり方。ここに載る札のときは「再送」を
    // 出さない — 押しても同じ結果しか返らない操作を勧めることになるから。
    // already_replied: サーバーの門番が「この発言には既に応答がある」と
    // 判定した回。応答がある限り何度押しても同じ拒否が返る。
    const RETRY_CHANGES_NOTHING = new Set(['no_responder', 'already_replied']);

    // 心拍の締切。サーバーのストリーム書き手 (manager/runtime.py の
    // response_queue.get(timeout=2.0)) は、キューが空でも最大 2 秒間隔で
    // {"type": "ping"} を必ず流す。つまりバックエンドが生きている限り、沈黙は
    // 2 秒を超えない — 15 秒の沈黙を死の判定とするのは 7 倍の余裕がある。
    // この締切が要るのは、Next の中継 (:3000 → :8000) がバックエンドの死を
    // ブラウザへ伝えないから (2026-08-28 実測: バックエンド直結の読み手は
    // 即座にエラーを受けるが、中継経由の読み手は done もエラーも受けず永遠に
    // 待つ)。締切なしでは、生成中にバックエンドが落ちると Streaming... の
    // スピナーのまま固まり、復旧の文言が一切出ない。
    const STREAM_HEARTBEAT_TIMEOUT_MS = 15000;

    // サーバーが「ユーザーに何かが届いた」と数えるイベントの型 —
    // manager/runtime.py の _OUTCOME_EVENT_TYPES の鏡。say / streaming_chunk は
    // 本文が空なら数えない規則 (同 _CONTENT_BEARING_TYPES) があるため、この
    // Set には載せず読み手のループ内で本文の有無ごと判定する。鏡はサーバーの
    // _note_outcome の撤回まで含む: streaming_chunk で立てた印は出どころ
    // (persona_id + pulse_id = _stream_key) ごとに持ち、streaming_discard が
    // 同じ出どころの印だけを消す。say やエラー通知は撤回されない。
    const SERVER_OUTCOME_EVENT_TYPES = new Set([
        'error', 'cancelled', 'duplicate_command', 'permission_request',
        'spell_confirmation', 'chronicle_confirm', 'warning', 'info',
    ]);

    // 返事が来なかった発言に印を立てる。出口 3 / 7。
    //
    // ``useless`` は「やり直しても結果が変わらない」— 相手が居ない部屋など。
    // その回も **needsRetry は立てる**: 返事が来ていないのは事実だし、誰にも
    // 読まれていない以上「取り消す」は使えるべきだから。落とすのは「再送」だけ。
    const markRetryable = (messageId: string, useless = false) => {
        setMessages(prev => prev.map(m => (
            m.id === messageId && m.role === 'user'
                ? { ...m, needsRetry: true, retryUseless: useless }
                : m
        )));
    };

    // 印の鮮度: サーバーの門番と同じ物差し (「その発言より後に本文のある
    // ペルソナ発言があるか」 = database/building_messages.py の
    // _has_assistant_reply_after の鏡) を表示にも適用する (2026-08-29 まはー裁定)。
    // 後から応答が並んだ発言の「再送」「取り消す」は押しても門番に断られる
    // だけなので、画面が判定できるようになった時点で降ろす。画面がまだ知らない
    // 応答 (別タブで付いた分など) は降ろせないが、その回は門番が受け止める。
    // 確定前のストリーミング吹き出し (_streaming) は数えない — 保存に失敗すると
    // 空で確定して消える吹き出しで印を降ろすと、再送が要る場面で導線を失う。
    // 画面側で作った案内 (isError / isWarning / isInfo) も数えない — エラー札は
    // role: 'assistant' で本文を持つが、サーバーには保存されない画面だけの表示
    // なので、門番 (保存済みの行だけを見る) はこれを応答と数えない。数えると
    // エラー札そのものが印を降ろし、「再送」が一度も出なくなる (2026-09-24 修正)。
    useEffect(() => {
        setMessages(prev => {
            let changed = false;
            let replyBehind = false;
            const next = [...prev];
            for (let i = next.length - 1; i >= 0; i--) {
                const m = next[i];
                if (m.role === 'assistant' && !m._streaming && m.content
                    && !m.isError && !m.isWarning && !m.isInfo) {
                    replyBehind = true;
                } else if (m.role === 'user' && m.needsRetry && replyBehind) {
                    next[i] = { ...m, needsRetry: false };
                    changed = true;
                }
            }
            return changed ? next : prev;
        });
    }, [messages]);

    // ストリームが閉じた後の後片付け。読み終わっても、途中で切れても、fetch が
    // 失敗しても必ず通す。
    const finishReplyCycle = async () => {
            // ストリームが閉じた後に metabolism の遅延タイマーが発火すると
            // スピナーが復活して二度と消えなくなるため、必ずここで潰す。
            if (metabolismStatusTimerRef.current) {
                clearTimeout(metabolismStatusTimerRef.current);
                metabolismStatusTimerRef.current = null;
            }
            setLoadingStatus(null);
            progressLabelRef.current = null;
            // Finalize any orphaned _streaming messages left after the stream ends
            // (e.g. activity events that arrived after the last streaming_complete)
            setMessages(prev => {
                const lastIdx = prev.length - 1;
                if (lastIdx >= 0 && prev[lastIdx]._streaming) {
                    const msg = prev[lastIdx];
                    const { _streaming, _streamingThinking, _activities, ...rest } = msg;
                    // Empty content + no activities → discard entirely
                    if (!rest.content && (!_activities || _activities.length === 0)) {
                        return prev.slice(0, -1);
                    }
                    // Has activities or content → finalize as completed message
                    return [...prev.slice(0, -1), {
                        ...rest,
                        ...(_streamingThinking && { reasoning: _streamingThinking }),
                        ...((_activities && _activities.length > 0) && { activity_trace: _activities }),
                    }];
                }
                return prev;
            });
            await syncAfterResponse(); // Merge server state (IDs, avatars) without replacing messages
            isProcessingRef.current = false; // Allow polling AFTER sync completes
            setMoveTrigger(prev => prev + 1);
            // Refresh RPD usage after message sent
            if (selectedModelRateLimit && selectedModel) {
                apiFetch(`/api/usage/rpd?model_id=${encodeURIComponent(selectedModel)}`)
                    .then(res => res.ok ? res.json() : null)
                    .then((data: { used: number; limit: number }[] | null) => {
                        if (data && data.length > 0) setRpdUsage({ used: data[0].used, limit: data[0].limit });
                    })
                    .catch(() => {});
            }
    };

    const consumeReplyStream = async (
        res: Response,
        source: 'send' | 'continue' | 'retry',
        // 送信の入口だけが渡す復旧材料。通信が「届いたか分からない」形で切れた
        // とき (出口 7)、client_message_id でサーバーに保存結果を問い合わせ、
        // 分かった結果に応じて復旧導線 (再送 / 履歴再取得 / 入力欄への差し戻し)
        // へ合流するのに使う。
        // 設計: docs/issues/unknown_send_outcome_has_no_recovery_path.md
        sendContext?: {
            clientMessageId: string;
            tempId: string;
            content: string;
            attachments: FileAttachment[];
        },
    ) => {
        // 発言が届いたことをサーバーから聞けたか。通信が途中で切れたとき、
        // 「届いたか分からない」(出口 7) と「届いたが返事が無かった」(出口 3) を
        // 分けるのに使う。分からないときに分かった顔をしないための材料。
        let landedMessageId: string | null = null;
        // ペルソナが実際に言葉を出したか。呼び出し元が「走らせた」と「返事が
        // 生まれた」を取り違えないための報告。バックエンドの続き生成も同じ線で
        // 印を降ろすかを決めており、こちらだけ別の線 (ストリームが始まったか)
        // を引くと、片方だけ正しい状態になる。
        let replied = false;
        // 最後に届いたエラーの札。「やり直しても変わらない」かの判定に使う。
        let lastErrorCode: string | null = null;
        // 読めなかった行の数。1 行でも読めなければ、そこに何が載っていたかは
        // 分からない — 発言が届いた印かもしれないし、エラーの説明かもしれない。
        // 黙って捨てると、何も起きなかったのと同じ顔でストリームが正常終了する。
        let malformedLines = 0;
        // サーバーの「結果」イベント (発言・エラー・キャンセルなど、
        // SERVER_OUTCOME_EVENT_TYPES の鏡が拾うもの) を見たか。
        // サーバーの正常な形では backend_worker の finally (出口 3) が必ず
        // 何らかの結果イベントを流すので、結果ゼロのまま done で抜けたら、
        // それは正常終了の顔をした切断。
        //
        // 二層に分けるのは、サーバー側 (manager/runtime.py の _note_outcome) が
        // streaming_chunk の結果を streaming_discard で**撤回**するから
        // (ツール呼び出しだけの回など、途中本文を引っ込めた後に say もエラーも
        // 来ない終わり方がある)。撤回まで写さないと、その回の切断を正常終了
        // として受け入れてしまう。
        // - sawFinalOutcome: 撤回されない結果 (say / エラー通知など)。
        //   一度立てたら降ろさない (サーバーの value と同じ)。
        let sawFinalOutcome = false;
        // - chunkOutcomeKeys: streaming_chunk で立つ出どころごとの印
        //   (サーバーの pending と同じ)。キーは _stream_key の写し
        //   (`${persona_id}/${pulse_id}`) で、streaming_discard が同じ
        //   出どころの印だけを消す。
        const chunkOutcomeKeys = new Set<string>();
        try {
            if (!res.body) throw new Error("No response body");
            const reader = res.body.getReader();
            const decoder = new TextDecoder();
            let buffer = '';

            while (true) {
                // 心拍監視: read を STREAM_HEARTBEAT_TIMEOUT_MS の締切付きで
                // 待つ (締切の根拠と、Next 中継が切断を伝えない実測事実は定数の
                // コメントを参照)。締切に達したら読み手を畳んで下の catch へ
                // 流す — 新しい文言や分岐は作らない。既存の stream_broken /
                // unknown_outcome の出し分けがそのまま正しい。
                const readPromise = reader.read();
                let heartbeatTimer: ReturnType<typeof setTimeout> | null = null;
                let readResult: Awaited<ReturnType<typeof reader.read>>;
                try {
                    readResult = await Promise.race([
                        readPromise,
                        new Promise<never>((_, reject) => {
                            heartbeatTimer = setTimeout(() => reject(new Error(
                                `no stream data for ${STREAM_HEARTBEAT_TIMEOUT_MS}ms; `
                                + 'treating the connection as dead'
                            )), STREAM_HEARTBEAT_TIMEOUT_MS);
                        }),
                    ]);
                } catch (readError) {
                    // race に負けた readPromise が後から reject しても
                    // unhandled rejection にしない。
                    readPromise.catch(() => {});
                    // 読み手を畳む (best-effort — 失敗は握る)。
                    try {
                        reader.cancel().catch(() => {});
                    } catch { /* ignore */ }
                    throw readError;
                } finally {
                    // read が解決しても締切に達しても、タイマーは必ず消す。
                    if (heartbeatTimer !== null) clearTimeout(heartbeatTimer);
                }
                const { done, value } = readResult;

                let lines: string[];
                if (done) {
                    // 最後のチャンクが改行で終わっていない = 行が途中で切れている。
                    // decoder を flush して残りを取り出し、1 行として通す。捨てると、
                    // 最後のイベント (結果を運んでいることが多い) が消える。
                    buffer += decoder.decode();
                    lines = buffer ? [buffer] : [];
                    buffer = '';
                } else {
                    buffer += decoder.decode(value, { stream: true });
                    const parts = buffer.split('\n');
                    buffer = parts.pop() || ''; // Keep the last partial line
                    lines = parts;
                }

                for (const line of lines) {
                    if (!line.trim()) continue;
                    try {
                        const event = parseUIEvent(line);
                        if (event.type !== 'ping') {
                            console.log('[SSE][diag]', event.type, 'persona=', event.persona_id, 'pulse=', event.pulse_id);
                        }

                        // サーバーが「届いた」と数えるものをこちらでも数える
                        // (SERVER_OUTCOME_EVENT_TYPES の定義コメントを参照)。
                        // 本文を運ぶ型は中身が空なら数えない — サーバー側と
                        // 同じ規則。event.response は旧形式の応答で、これも
                        // 結果に数える。streaming_chunk だけは撤回されうるので
                        // 出どころごとの印に置き、streaming_discard が同じ
                        // 出どころの印を消す (サーバーの _note_outcome の写し)。
                        if (event.type === 'streaming_discard') {
                            chunkOutcomeKeys.delete(
                                `${event.persona_id || ''}/${event.pulse_id || ''}`);
                        } else if (SERVER_OUTCOME_EVENT_TYPES.has(event.type)
                            || (event.type === 'say'
                                && String(event.content || '').trim() !== '')
                            || event.response) {
                            sawFinalOutcome = true;
                        } else if (event.type === 'streaming_chunk'
                            && String(event.content || '').trim() !== '') {
                            chunkOutcomeKeys.add(
                                `${event.persona_id || ''}/${event.pulse_id || ''}`);
                        }

                        // 吹き出しの部屋フィルタ
                        // (docs/issues/pulse_beats_merge_into_single_record.md 契約 5)。
                        // Pulse の途中でペルソナが部屋を移ると、Beat ごとに発言の
                        // 帰属先の部屋が変わる。発言を運ぶイベントは自分が生まれた
                        // 部屋を building_id で名乗るので、いま画面に映している部屋と
                        // 違うイベントでは吹き出しを作らない (見ていない部屋の発言が
                        // 今の部屋の画面に流れない)。
                        // - 比較相手は currentBuildingIdRef = 「表示中の部屋」。
                        //   閲覧モードではサーバ上の現在地 (serverCurrentBuildingIdRef)
                        //   と乖離するが、画面に出すかの判断は表示中の部屋が正しい。
                        // - building_id を名乗らないイベント (旧形式・移行期・他ノード
                        //   由来) は従来どおり素通しする。表示中の部屋がまだ分からない
                        //   起動直後も同じく素通し。
                        // - 簿記 (replied / outcome / usage) はフィルタしない。抑止する
                        //   のは吹き出しの生成・更新だけ。
                        const eventBuildingId: string | null =
                            typeof event.building_id === 'string' && event.building_id
                                ? event.building_id : null;
                        const isOtherBuildingEvent = !!eventBuildingId
                            && !!currentBuildingIdRef.current
                            && eventBuildingId !== currentBuildingIdRef.current;
                        // その吹き出しの持ち主。同じ部屋で二人が同時に喋るときの
                        // 取り消しの同定 (下の streaming_discard) と、確定した
                        // 吹き出しに持ち主を記録するのに使う。後者は、同じ
                        // ペルソナの吹き出しが続く間だけ顔と名前を省く判定の材料。
                        const evtPersonaId: string | undefined =
                            typeof event.persona_id === 'string' && event.persona_id
                                ? event.persona_id : undefined;
                        // その吹き出しが、このイベントを出したペルソナのものか。
                        // 同じ部屋で二人が同時に喋っているとき、生成中の吹き出しが
                        // 相手のものだと、A の注記や想起が B の吹き出しに貼られる。
                        // 持ち主の記録が両方にあって食い違うときだけ「違う」と答え、
                        // どちらかが無いときは従来どおり貼る (既存の挙動を壊さない)。
                        const isSameSpeaker = (m: Message | undefined): boolean =>
                            !m?._persona_id || !evtPersonaId || m._persona_id === evtPersonaId;

                        if (event.type === 'status') {
                            // 段階 (phase) の文言か、サーバーが利用者向けに書いた文。
                            // Playbook / ノード名だけの status では表示を変えない。
                            showProgressLabel(progressTextForStatusEvent(event));
                        } else if (event.type === 'think') {
                            showProgress('thinking', { persona: event.persona_name });
                        } else if (event.type === 'activity') {
                            // Activity trace: accumulate tool/memorize steps
                            const entry: ActivityEntry = { action: event.action, name: event.name, ...(event.playbook && { playbook: event.playbook }), status: event.status };
                            const evtPulseId: string | undefined = event.pulse_id || undefined;
                            const mergeActivity = (existing: ActivityEntry[] | undefined): ActivityEntry[] => {
                                const activities = [...(existing || [])];
                                if (event.status === 'completed' || event.status === 'error') {
                                    const idx = activities.findIndex(
                                        a => a.action === entry.action && a.name === entry.name && a.status === 'started'
                                    );
                                    if (idx >= 0) {
                                        activities[idx] = { ...activities[idx], status: event.status };
                                    } else {
                                        activities.push(entry);
                                    }
                                } else {
                                    activities.push(entry);
                                }
                                return activities;
                            };
                            setMessages(prev => {
                                // 別の部屋の Beat の活動記録 — この部屋の吹き出しには触らない
                                if (isOtherBuildingEvent) return prev;
                                const last = prev[prev.length - 1];
                                if (last && last.role === 'assistant' && last._streaming) {
                                    return [...prev.slice(0, -1), {
                                        ...last,
                                        _activities: mergeActivity(last._activities),
                                        ...(evtPulseId && !last._pulse_id && { _pulse_id: evtPulseId }),
                                        ...(evtPersonaId && !last._persona_id && { _persona_id: evtPersonaId }),
                                    }];
                                }
                                // Finalized message with the same pulse_id: append to its activity_trace
                                if (evtPulseId) {
                                    for (let i = prev.length - 1; i >= 0; i--) {
                                        const m = prev[i];
                                        if (m.role !== 'assistant') continue;
                                        if (m._pulse_id !== evtPulseId) continue;
                                        const merged = mergeActivity(m.activity_trace || m._activities);
                                        const updated = [...prev];
                                        updated[i] = { ...m, activity_trace: merged, _activities: undefined };
                                        return updated;
                                    }
                                }
                                const actAvatarUrl = event.persona_avatar || (event.persona_id ? `/api/chat/persona/${event.persona_id}/avatar` : undefined);
                                return [...prev, {
                                    role: 'assistant' as const, content: '', _streaming: true,
                                    _clientKey: nextClientBubbleKey(),
                                    sender: event.persona_name || undefined,
                                    avatar: actAvatarUrl,
                                    _activities: [entry], timestamp: new Date().toISOString(),
                                    ...(evtPulseId && { pulse_id: evtPulseId, _pulse_id: evtPulseId }),
                                    ...(evtPersonaId && { _persona_id: evtPersonaId }),
                                }];
                            });
                            // 済んだ活動の名前 (ツール名) は表示に出さない — 次の段階が届く
                            if (event.status === 'started') showProgress('running_tool', { tool: event.name });
                        } else if (event.type === 'auto_recall') {
                            // 自動想起 (記憶アーキv2 §4.5): 末尾注入された「ふと浮かんだ記憶」を
                            // スペル結果と同じ折りたたみで表示する。本文はタグで囲まれて
                            // いない (docs/intent/system_notice_delivery.md)。
                            const rawContent: string = typeof event.content === 'string' ? event.content : '';
                            const recallBody = rawContent.trim();
                            if (recallBody) {
                                const arAvatarUrl = event.persona_avatar || (event.persona_id ? `/api/chat/persona/${event.persona_id}/avatar` : undefined);
                                const arPulseId: string | undefined = event.pulse_id || undefined;
                                setMessages(prev => {
                                    // 別の部屋の Beat の想起 — この部屋の吹き出しには触らない
                                    if (isOtherBuildingEvent) return prev;
                                    const last = prev[prev.length - 1];
                                    if (last && last.role === 'assistant' && last._streaming) {
                                        if (!isSameSpeaker(last)) {
                                            // 別ペルソナの吹き出しが開いている最中。貼ると持ち主が
                                            // 食い違い、新しい吹き出しを作ると本文の流し込み
                                            // (streaming_chunk は「最後の生成中」しか見ない) が
                                            // そちらへ吸い込まれる — この稀な同時進行のターンだけ
                                            // 表示を諦める (集計と設定画面の警告には残っている)。
                                            console.debug('[auto_recall] dropped: another persona is streaming');
                                            return prev;
                                        }
                                        return [...prev.slice(0, -1), {
                                            ...last,
                                            auto_recall: recallBody,
                                            ...(arPulseId && !last._pulse_id && { pulse_id: arPulseId, _pulse_id: arPulseId }),
                                            ...(evtPersonaId && !last._persona_id && { _persona_id: evtPersonaId }),
                                        }];
                                    }
                                    return [...prev, {
                                        role: 'assistant' as const, content: '', _streaming: true,
                                        _clientKey: nextClientBubbleKey(),
                                        sender: event.persona_name || undefined,
                                        avatar: arAvatarUrl,
                                        auto_recall: recallBody, timestamp: new Date().toISOString(),
                                        ...(arPulseId && { pulse_id: arPulseId, _pulse_id: arPulseId }),
                                        ...(evtPersonaId && { _persona_id: evtPersonaId }),
                                    }];
                                });
                            }
                        } else if (event.type === 'reflex_fallback') {
                            // 記憶の想起の判定が時間内に終わらず、従来の方式で想起した
                            // ターンの注記。auto_recall と同じ面 (生成中の吹き出し) に
                            // 貼るだけで、発言の metadata にも履歴にも載せない。
                            // 帳簿に付けるだけ (同期)。表示は、このペルソナの確定の
                            // 発言 (say) が届いたときにそこへ貼る。吹き出しをここで
                            // 作ったり生成中の吹き出しに貼ったりしない — 貼り先の
                            // 寿命に付き合う例外処理 (退避・空の吹き出しの孤児) を
                            // 根ごと消すため。鍵は部屋 + ペルソナ — 部屋を見ないと、
                            // 部屋 A の注記が (閲覧の切り替えを挟んで) 同じペルソナの
                            // 部屋 B の発言に貼られる持ち越しが理屈上作れる。
                            if (!isOtherBuildingEvent) {
                                pendingReflexNoticeRef.current.add(
                                    `${eventBuildingId || ''}/${evtPersonaId || ''}`);
                            }
                        } else if (event.type === 'streaming_thinking') {
                            // Streaming thinking: accumulate into _streamingThinking
                            const avatarUrl = event.persona_avatar || (event.persona_id ? `/api/chat/persona/${event.persona_id}/avatar` : undefined);
                            const evtPulseId: string | undefined = event.pulse_id || undefined;
                            setMessages(prev => {
                                // 別の部屋で進んでいる Beat の思考は、この部屋には出さない
                                if (isOtherBuildingEvent) return prev;
                                const last = prev[prev.length - 1];
                                if (last && last.role === 'assistant' && last._streaming) {
                                    return [...prev.slice(0, -1), {
                                        ...last,
                                        _streamingThinking: (last._streamingThinking || '') + event.content,
                                        ...(evtPulseId && !last._pulse_id && { pulse_id: evtPulseId, _pulse_id: evtPulseId }),
                                        ...(evtPersonaId && !last._persona_id && { _persona_id: evtPersonaId }),
                                    }];
                                } else {
                                    return [...prev, {
                                        role: 'assistant',
                                        content: '',
                                        sender: event.persona_name || 'Assistant',
                                        avatar: avatarUrl,
                                        timestamp: new Date().toISOString(),
                                        _streaming: true,
                                        _clientKey: nextClientBubbleKey(),
                                        _streamingThinking: event.content,
                                        ...(evtPulseId && { pulse_id: evtPulseId, _pulse_id: evtPulseId }),
                                        ...(evtPersonaId && { _persona_id: evtPersonaId }),
                                    }];
                                }
                            });
                            showProgress('thinking', { persona: event.persona_name });
                        } else if (event.type === 'streaming_chunk') {
                            if (String(event.content || '').trim()) replied = true;
                            // Streaming: append chunk to last message or create new one
                            const avatarUrl = event.persona_avatar || (event.persona_id ? `/api/chat/persona/${event.persona_id}/avatar` : undefined);
                            const evtPulseId: string | undefined = event.pulse_id || undefined;
                            const evtPhase = normalizePhaseKind(event.phase);
                            setMessages(prev => {
                                // 別の部屋で進んでいる Beat の本文は、この部屋には出さない
                                // (replied の簿記は上で済ませてある)
                                if (isOtherBuildingEvent) return prev;
                                const last = prev[prev.length - 1];
                                if (last && last.role === 'assistant' && last._streaming) {
                                    const nextPhases =
                                        evtPhase !== null || last._streamingPhases
                                            ? appendStreamingPhaseChunk(last._streamingPhases, event.content, evtPhase)
                                            : undefined;
                                    return [...prev.slice(0, -1), {
                                        ...last,
                                        content: last.content + event.content,
                                        ...(nextPhases && { _streamingPhases: nextPhases }),
                                        ...(evtPulseId && !last._pulse_id && { pulse_id: evtPulseId, _pulse_id: evtPulseId }),
                                        ...(evtPersonaId && !last._persona_id && { _persona_id: evtPersonaId }),
                                    }];
                                } else {
                                    const initialPhases =
                                        evtPhase !== null
                                            ? appendStreamingPhaseChunk(undefined, event.content, evtPhase)
                                            : undefined;
                                    return [...prev, {
                                        role: 'assistant',
                                        content: event.content,
                                        sender: event.persona_name || 'Assistant',
                                        avatar: avatarUrl,
                                        timestamp: new Date().toISOString(),
                                        _streaming: true,
                                        _clientKey: nextClientBubbleKey(),
                                        ...(initialPhases && { _streamingPhases: initialPhases }),
                                        ...(evtPulseId && { pulse_id: evtPulseId, _pulse_id: evtPulseId }),
                                        ...(evtPersonaId && { _persona_id: evtPersonaId }),
                                    }];
                                }
                            });
                            showProgress('replying', { persona: event.persona_name });
                        } else if (event.type === 'streaming_discard') {
                            // Tool call detected after streaming — discard streamed text
                            const evtPulseId: string | undefined = event.pulse_id || undefined;
                            setMessages(prev => {
                                // 別の部屋の Beat の取り消しで、この部屋の下書きの
                                // 吹き出しを消さない
                                if (isOtherBuildingEvent) return prev;
                                const last = prev[prev.length - 1];
                                if (!last || !last._streaming) return prev;
                                // 消してよいのは**この取り消しの出どころが流した**
                                // 吹き出しだけ。同じ部屋で二人が同時に喋ると末尾は
                                // 別のペルソナの生成中の吹き出しでありうるし、
                                // Beat ごとに取り消しが飛ぶようになって重なる機会も
                                // Beat の数だけ増えた
                                // (docs/issues/pulse_beats_merge_into_single_record.md)。
                                // 名乗りが欠けている側は判定材料が無いので素通しする
                                // (旧形式のイベント・他ノード由来の吹き出し)。
                                if (evtPersonaId && last._persona_id
                                    && evtPersonaId !== last._persona_id) return prev;
                                if (evtPulseId && last._pulse_id
                                    && evtPulseId !== last._pulse_id) return prev;
                                // フォールバックの注記は帳簿にあり、確定の発言 (say) で
                                // 貼られるので、ここで捨てる下書きには乗っていない。
                                // 想起の折りたたみは確定の発言が自分の記録 (metadata) で
                                // 持ってくるので、これも道連れにならない。
                                return prev.slice(0, -1);
                            });
                            showProgress('thinking', { persona: event.persona_name });
                        } else if (event.type === 'streaming_complete') {
                            // Extract images from metadata if present (e.g., from image generation)
                            let streamCompleteImages: MessageImage[] | undefined;
                            const scMeta = event.metadata;
                            if (scMeta && (scMeta.images || scMeta.media)) {
                                const mediaItems = scMeta.images || scMeta.media || [];
                                streamCompleteImages = [];
                                for (const img of mediaItems) {
                                    let imgPath: string = img.path || "";
                                    if (!imgPath && img.uri) {
                                        const prefix = "saiverse://image/";
                                        if (img.uri.startsWith(prefix)) {
                                            imgPath = img.uri.replace(prefix, "");
                                        }
                                    }
                                    if (imgPath) {
                                        const filename = imgPath.split('/').pop() || imgPath.split('\\').pop() || imgPath;
                                        streamCompleteImages.push({
                                            url: `/api/static/uploads/${filename}`,
                                            mime_type: img.mime_type
                                        });
                                    }
                                }
                                if (streamCompleteImages.length === 0) streamCompleteImages = undefined;
                            }
                            // 帳簿にあるフォールバックの注記を、この確定に貼って
                            // 消費する。確定の合図は 2 系統ある — 流し込み (ストリー
                            // ミング) の発言はここ (streaming_complete) で確定し、
                            // **say イベントは来ない**。say だけに貼ると、流し込みを
                            // 使う設定 (既定) では注記が永遠に出ない (2026-09-21 実機)。
                            // 読み書きの規則は say 側と同じ: 部屋の判定を通った
                            // イベントだけが、イベントを読んだその場で同期的に触る。
                            const scRfKey = `${eventBuildingId || ''}/${evtPersonaId || ''}`;
                            let scReflexFallback = false;
                            if (!isOtherBuildingEvent && pendingReflexNoticeRef.current.has(scRfKey)) {
                                pendingReflexNoticeRef.current.delete(scRfKey);
                                scReflexFallback = true;
                            }
                            const scOutputPhases = coerceOutputPhases(event.output_phases ?? scMeta?.output_phases);
                            const scPulseId: string | undefined = event.pulse_id || undefined;
                            const scContent: string | undefined =
                                typeof event.content === 'string' && event.content ? event.content : undefined;
                            // Mark streaming message as complete, finalize reasoning, activities, phases, and images
                            setMessages(prev => {
                                // 別の部屋の Beat の確定で、この部屋の下書きの
                                // 吹き出しを確定させない
                                if (isOtherBuildingEvent) return prev;
                                const last = prev[prev.length - 1];
                                if (last && last._streaming) {
                                    const { _streaming, _streamingThinking, _streamingPhases, _activities, ...rest } = last;
                                    const reasoning = event.reasoning || _streamingThinking || undefined;
                                    return [...prev.slice(0, -1), {
                                        ...rest,
                                        ...(scContent && { content: scContent }),
                                        reasoning,
                                        ...(scOutputPhases && { output_phases: scOutputPhases }),
                                        ...(scPulseId && { pulse_id: scPulseId, _pulse_id: scPulseId }),
                                        ...((_activities && _activities.length > 0) && { activity_trace: _activities }),
                                        ...(streamCompleteImages && { images: streamCompleteImages }),
                                        // 注記は同じ話者の吹き出しにだけ貼る。同室で二人が
                                        // 同時に生成中だと、末尾の吹き出しが隣のペルソナの
                                        // ものでありうる — その稀なターンは貼らずに諦める
                                        // (集計と設定画面の警告には残る。本文側の流入は
                                        // docs/issues/chat_stream_event_correlation_by_last_bubble.md
                                        // の土台の限界)。
                                        ...(scReflexFallback && isSameSpeaker(last) && { _reflexFallback: true }),
                                        // 「言い切っていない」印はここでは立てない — サーバーは
                                        // 完了の合図に印を載せない (印は返事の後始末が最後に
                                        // 付ける)。ボタンはエラー札 / 知らせの案内と、
                                        // syncAfterResponse の履歴の突き合わせで出る。
                                    }];
                                }
                                return prev;
                            });
                            showProgress('finishing');
                        } else if (event.type === 'speak_persisted') {
                            // ペルソナの発言が建物の記録に保存された合図。流し込みの
                            // 吹き出しは行の id を持たないので、ここで持たせる —
                            // 返事が途中で止まった回のエラー札・知らせは、この id で
                            // 「続きの生成」を出す吹き出しを探す。新しいイベントの
                            // 種類は足さず、保存の証拠として既に流れている信号を使う。
                            // 設計: docs/intent/reply_stop_exit.md
                            const rowId: string | undefined =
                                typeof event.message_id === 'string' && event.message_id
                                    ? event.message_id : undefined;
                            if (rowId) {
                                setMessages(prev => {
                                    // 別の部屋の行 (tell や移動後の発言) は、この部屋の
                                    // 吹き出しに付けない
                                    if (isOtherBuildingEvent) return prev;
                                    if (prev.some(m => m.id === rowId)) return prev;
                                    // 保存されたのは、この話し手のいちばん新しい
                                    // 吹き出し。ユーザーの発言を越えて遡らない
                                    // (前の返事の吹き出しに付けない)。既に id を
                                    // 持っていれば (say が id を運んだ回) 触らない。
                                    for (let i = prev.length - 1; i >= 0; i--) {
                                        const m = prev[i];
                                        if (m.role === 'user') return prev;
                                        if (m.role !== 'assistant' || m.isError
                                            || m.isWarning || m.isInfo) continue;
                                        if (!isSameSpeaker(m)) continue;
                                        if (m.id) return prev;
                                        const updated = [...prev];
                                        updated[i] = { ...m, id: rowId };
                                        return updated;
                                    }
                                    return prev;
                                });
                            }
                        } else if (event.type === 'say') {
                            if (String(event.content || '').trim()) replied = true;
                            console.log('[DEBUG] Received say event:', event);
                            const avatarUrl = event.persona_avatar || (event.persona_id ? `/api/chat/persona/${event.persona_id}/avatar` : undefined);

                            // Extract images from metadata (mirrors chat.py logic)
                            let sayImages: MessageImage[] | undefined;
                            const sayMeta = event.metadata;
                            if (sayMeta && (sayMeta.images || sayMeta.media)) {
                                const mediaItems = sayMeta.images || sayMeta.media || [];
                                sayImages = [];
                                for (const img of mediaItems) {
                                    let imgPath: string = img.path || "";
                                    if (!imgPath && img.uri) {
                                        const prefix = "saiverse://image/";
                                        if (img.uri.startsWith(prefix)) {
                                            imgPath = img.uri.replace(prefix, "");
                                        }
                                    }
                                    if (imgPath) {
                                        const filename = imgPath.split('/').pop() || imgPath.split('\\').pop() || imgPath;
                                        sayImages.push({
                                            url: `/api/static/uploads/${filename}`,
                                            mime_type: img.mime_type
                                        });
                                    }
                                }
                                if (sayImages.length === 0) sayImages = undefined;
                            }

                            // Extract LLM usage total from metadata
                            let sayUsageTotal: MessageLLMUsageTotal | undefined;
                            if (sayMeta?.llm_usage_total) {
                                const ut = sayMeta.llm_usage_total;
                                sayUsageTotal = {
                                    total_input_tokens: ut.total_input_tokens || 0,
                                    total_output_tokens: ut.total_output_tokens || 0,
                                    total_cached_tokens: ut.total_cached_tokens,
                                    total_cost_usd: ut.total_cost_usd || 0,
                                    call_count: ut.call_count || 0,
                                    models_used: ut.models_used || [],
                                };
                            }

                            const sayReasoning = event.reasoning || undefined;
                            const sayActivityTrace = event.activity_trace || undefined;
                            const sayPulseId: string | undefined = event.pulse_id || undefined;
                            const sayOutputPhases = coerceOutputPhases(event.output_phases ?? sayMeta?.output_phases);
                            // 「ふと浮かんだ記憶」は、その Beat の記録に載って届く。
                            // ライブの auto_recall イベントで貼った内容があっても、
                            // Beat の切れ目の streaming_discard が吹き出しごと捨てる
                            // ので、確定のこのイベントが唯一の届き先になる回がある
                            // (docs/issues/pulse_beats_merge_into_single_record.md 実機 4)。
                            // 両方来た場合は確定時の内容で上書きする。
                            const sayAutoRecall: string | undefined =
                                typeof sayMeta?.auto_recall === 'string' && sayMeta.auto_recall.trim()
                                    ? sayMeta.auto_recall : undefined;
                            // 帳簿にあるフォールバックの注記を、この確定の発言に貼って
                            // 消費する。**部屋の判定を通ったイベントだけが帳簿に触る** —
                            // 別の部屋の確定の発言が控えを先に食べると、この部屋には
                            // 二度と届かない。鍵は部屋 + ペルソナ (付けた側と同じ組)。
                            const rfPendingKey = `${eventBuildingId || ''}/${evtPersonaId || ''}`;
                            let sayReflexFallback = false;
                            if (!isOtherBuildingEvent && pendingReflexNoticeRef.current.has(rfPendingKey)) {
                                pendingReflexNoticeRef.current.delete(rfPendingKey);
                                sayReflexFallback = true;
                            }
                            setMessages(prev => {
                                // 別の部屋の Beat の発言は、この部屋には出さない
                                // (replied の簿記は上で済ませてある)
                                if (isOtherBuildingEvent) return prev;
                                // Check if last message already has this content (from streaming completion)
                                const last = prev[prev.length - 1];
                                if (last && last.role === 'assistant' && !last._streaming
                                    && last.content === event.content) {
                                    // Already have this message, just update metadata
                                    return [...prev.slice(0, -1), {
                                        ...last,
                                        avatar: avatarUrl || last.avatar,
                                        sender: event.persona_name || last.sender,
                                        ...(sayImages && { images: sayImages }),
                                        ...(sayUsageTotal && { llm_usage_total: sayUsageTotal }),
                                        ...(sayReasoning && { reasoning: sayReasoning }),
                                        ...(sayActivityTrace && { activity_trace: sayActivityTrace }),
                                        ...(sayAutoRecall && { auto_recall: sayAutoRecall }),
                                        ...(sayOutputPhases && { output_phases: sayOutputPhases }),
                                        _streamingPhases: undefined,
                                        ...(sayReflexFallback && { _reflexFallback: true }),
                                        ...(sayPulseId && { pulse_id: sayPulseId, _pulse_id: sayPulseId }),
                                        ...(evtPersonaId && { persona_id: evtPersonaId }),
                                    }];
                                }
                                return [...prev, {
                                    role: 'assistant',
                                    id: event.message_id || undefined,
                                    _clientKey: nextClientBubbleKey(),
                                    content: event.content,
                                    sender: event.persona_name || 'Assistant',
                                    avatar: avatarUrl,
                                    timestamp: new Date().toISOString(),
                                    ...(sayImages && { images: sayImages }),
                                    ...(sayUsageTotal && { llm_usage_total: sayUsageTotal }),
                                    ...(sayReasoning && { reasoning: sayReasoning }),
                                    ...(sayActivityTrace && { activity_trace: sayActivityTrace }),
                                    ...(sayAutoRecall && { auto_recall: sayAutoRecall }),
                                    ...(sayOutputPhases && { output_phases: sayOutputPhases }),
                                    ...(sayReflexFallback && { _reflexFallback: true }),
                                    ...(sayPulseId && { pulse_id: sayPulseId, _pulse_id: sayPulseId }),
                                    // 誰の発言かを吹き出し自身に持たせる。連続する
                                    // Beat の吹き出しで顔と名前を省く判定 (下の
                                    // messages.map) と、アドオンのボタンが使う。
                                    ...(evtPersonaId && { persona_id: evtPersonaId }),
                                }];
                            });
                            showProgress('finishing');
                        } else if (event.type === 'error') {
                            // W7: 位置競合エラー (not_in_building 等) はサーバの
                            // 確定現在地を同期する — 放置すると次回発言の
                            // expected_from が古いままで余分な CAS 競合になる
                            if (event.current_building_id) {
                                updateServerBuildingId(event.current_building_id);
                            }
                            // 返事が途中で止まり、サーバーがペルソナの最後の発言に
                            // 「言い切っていない」印を付けた回 (error イベントに
                            // その id が載る)。その発言に「続きの生成」を出し、札の
                            // 案内もそちらへ向ける。印は建物の記録に立っているので、
                            // 再読込しても同じボタンが出る。
                            // 設計: docs/intent/reply_stop_exit.md
                            const reportedInterruptedId: string | undefined =
                                typeof event.interrupted_message_id === 'string'
                                    && event.interrupted_message_id
                                    ? event.interrupted_message_id : undefined;
                            // その発言がスペルで移った先の部屋にある回 (サーバーが
                            // 部屋を添える)。この部屋の画面には無いので、札が
                            // その部屋へ行くよう案内する。
                            const reportedInterruptedBuildingId: string | undefined =
                                reportedInterruptedId
                                    && typeof event.interrupted_building_id === 'string'
                                    && event.interrupted_building_id
                                    ? event.interrupted_building_id : undefined;
                            const reportedInterruptedBuildingName: string | undefined =
                                reportedInterruptedBuildingId
                                    && typeof event.interrupted_building_name === 'string'
                                    && event.interrupted_building_name
                                    ? event.interrupted_building_name : undefined;
                            const errorCode: string = event.error_code || 'unknown';
                            lastErrorCode = errorCode;
                            setMessages(prev => {
                                // 吹き出しに行の id が付いていれば、その場でボタンを
                                // 出す。見つからない回も、ストリームが閉じた後の
                                // 突き合わせ (syncAfterResponse) がサーバーの印を
                                // 写すので、案内は「続きの生成」のままでよい。
                                const next = reportedInterruptedId && !reportedInterruptedBuildingId
                                    ? prev.map(m => (
                                        m.id === reportedInterruptedId
                                            && m.role === 'assistant' && !m.isError
                                            ? { ...m, interrupted: true } : m
                                    ))
                                    : prev;
                                return [...next, {
                                    role: 'assistant',
                                    content: event.content || 'An error occurred',
                                    isError: true,
                                    errorCode,
                                    errorDetail: event.technical_detail,
                                    ...(reportedInterruptedId && {
                                        interruptedMessageId: reportedInterruptedId,
                                    }),
                                    ...(reportedInterruptedBuildingId && {
                                        interruptedBuildingId: reportedInterruptedBuildingId,
                                    }),
                                    ...(reportedInterruptedBuildingName && {
                                        interruptedBuildingName: reportedInterruptedBuildingName,
                                    }),
                                    timestamp: new Date().toISOString()
                                }];
                            });
                            // 発言は届いているのに返事が生まれなかった (出口 3)。
                            // 送り直しではなく「もう一度応答を得る」を出す。
                            // 応答できる相手が居ない回は「再送」だけを落とす —
                            // 発言は誰にも読まれていないので「取り消す」は残る。
                            // 返事が途中まで残った回は立てない — 後ろに返事が
                            // 並んでいるので「再送」はサーバーの門番に断られる。
                            // 出口は印を付けた発言の「続きの生成」。
                            if (landedMessageId && !reportedInterruptedId) {
                                markRetryable(
                                    landedMessageId,
                                    RETRY_CHANGES_NOTHING.has(errorCode),
                                );
                            }
                        } else if (event.type === 'metabolism') {
                            if (event.status === 'completed') {
                                // Show completion message briefly, then transition
                                if (event.content) {
                                    setLoadingStatus(event.content);
                                    if (metabolismStatusTimerRef.current) clearTimeout(metabolismStatusTimerRef.current);
                                    metabolismStatusTimerRef.current = setTimeout(() => {
                                        metabolismStatusTimerRef.current = null;
                                        setLoadingStatus(progressLabelRef.current || describeChatProgress('preparing'));
                                    }, 2000);
                                } else {
                                    setLoadingStatus(progressLabelRef.current || describeChatProgress('preparing'));
                                }
                            } else {
                                // started, running, etc. — show content as loading status
                                setLoadingStatus(event.content || uiText("app.page.text008"));
                            }
                        } else if (event.type === 'user_message_id') {
                            // Update the optimistic user message (temp id) with server-assigned id
                            if (event.message_id) {
                                // サーバーが発言を受け取った証拠。通信が後で切れても
                                // 「届いたかどうか分からない」ではなくなる。
                                landedMessageId = event.message_id;
                                showProgress('preparing');
                                setMessages(prev => {
                                    // Find the last user message with a temp id and update it
                                    for (let i = prev.length - 1; i >= 0; i--) {
                                        if (prev[i].role === 'user' && prev[i].id?.startsWith('temp-')) {
                                            const updated = [...prev];
                                            updated[i] = { ...prev[i], id: event.message_id };
                                            return updated;
                                        }
                                    }
                                    return prev;
                                });
                            }
                        } else if (event.type === 'permission_request') {
                            setPermissionRequest({
                                requestId: event.request_id,
                                playbookName: event.playbook_name,
                                playbookDisplayName: event.playbook_display_name || event.playbook_name,
                                playbookDescription: event.playbook_description || '',
                                personaName: event.persona_name || '',
                            });
                        } else if (event.type === 'spell_confirmation') {
                            setSpellConfirm({
                                requestId: event.request_id,
                                title: event.title || uiText("app.page.text009"),
                                body: event.body || '',
                                editable: !!event.editable,
                                text: event.text,
                                addon: event.addon || '',
                                confirmText: event.confirm_text,
                                maxChars: event.max_chars,
                            });
                        } else if (event.type === 'chronicle_confirm') {
                            setChronicleConfirm({
                                requestId: event.request_id,
                                unprocessedMessages: event.unprocessed_messages,
                                totalMessages: event.total_messages,
                                estimatedLlmCalls: event.estimated_llm_calls,
                                modelName: event.model_name || '',
                                personaName: event.persona_name || '',
                            });
                        } else if (event.type === 'warning') {
                            // サーバーからの警告のうち画面を見ていない人にも届けるものは、
                            // チャットの返事のストリーミングではなく動作中の警告
                            // (右下に閉じるまで残る、docs/intent/runtime_alerts.md) で届く。
                            setMessages(prev => [...prev, {
                                role: 'system',
                                content: event.content || '',
                                isWarning: true,
                                warningCode: event.warning_code,
                                timestamp: new Date().toISOString()
                            }]);
                        } else if (event.type === 'info') {
                            // Info notification (e.g. 504 stream interruption)
                            // サーバーが締めの生成を途中で切った回は、エラー札では
                            // なくこの知らせのまま、印を付けた発言の id
                            // (interrupted_message_id) と、別の部屋ならその部屋が
                            // 載る。その吹き出しに「続きの生成」をその場で出し、
                            // 別の部屋の発言なら、その部屋へ行くよう案内を添える。
                            // 設計: docs/intent/reply_stop_exit.md
                            const infoInterruptedId: string | undefined =
                                typeof event.interrupted_message_id === 'string'
                                    && event.interrupted_message_id
                                    ? event.interrupted_message_id : undefined;
                            const infoInterruptedBuildingId: string | undefined =
                                infoInterruptedId
                                    && typeof event.interrupted_building_id === 'string'
                                    && event.interrupted_building_id
                                    ? event.interrupted_building_id : undefined;
                            const infoInterruptedRoom: string | undefined =
                                infoInterruptedBuildingId
                                    && typeof event.interrupted_building_name === 'string'
                                    && event.interrupted_building_name
                                    ? event.interrupted_building_name : infoInterruptedBuildingId;
                            setMessages(prev => {
                                const target = infoInterruptedId && !infoInterruptedBuildingId
                                    ? prev.find(m => m.id === infoInterruptedId
                                        && m.role === 'assistant' && !m.isError)
                                    : undefined;
                                const next = target
                                    ? prev.map(m => (m === target ? { ...m, interrupted: true } : m))
                                    : prev;
                                // 吹き出しが見つからない回も出口を必ず示す (印は
                                // 建物の記録に立っているので、ストリームが閉じた後の
                                // 突き合わせか再読込でボタンが出る)。
                                let guidance = '';
                                if (infoInterruptedBuildingId && infoInterruptedRoom) {
                                    guidance = `\n${uiText("app.page.movedContinueServerError", { p1: infoInterruptedRoom })}`;
                                } else if (infoInterruptedId && !target) {
                                    guidance = `\n${uiText("app.page.continueServerError")}`;
                                }
                                return [...next, {
                                    role: 'system',
                                    content: (event.content || '') + guidance,
                                    isInfo: true,
                                    timestamp: new Date().toISOString()
                                }];
                            });
                        } else if (event.type === 'cancelled') {
                            // Server-side cancellation: finalize streaming message
                            setMessages(prev => {
                                const last = prev[prev.length - 1];
                                if (last && last._streaming) {
                                    // 本文が一文字も出る前に停止された回。思考や活動の
                                    // 表示だけのバブルは、サーバー履歴には存在しない
                                    // (下書き行は空文字で確定され、履歴 API は content 空を
                                    // 出さない) ので、再読込で黙って消える。見かけと実態を
                                    // 揃えるため、その場で畳む (2026-08-27 まはー裁定)。
                                    // 本文が一文字でも出ていれば従来どおり確定して残す。
                                    if (!last.content) {
                                        return prev.slice(0, -1);
                                    }
                                    const { _streaming, _streamingThinking, _streamingPhases, _activities, ...rest } = last;
                                    return [...prev.slice(0, -1), {
                                        ...rest,
                                        ...((_streamingThinking) && { reasoning: _streamingThinking }),
                                        ...((_activities && _activities.length > 0) && { activity_trace: _activities }),
                                    }];
                                }
                                return prev;
                            });
                            if (metabolismStatusTimerRef.current) {
                                clearTimeout(metabolismStatusTimerRef.current);
                                metabolismStatusTimerRef.current = null;
                            }
                            setLoadingStatus(null);
                            // 本文が生まれる前の停止も「返事が来なかった」(2026-08-28
                            // まはー裁定)。思考中に止める動機はほぼ間違いの訂正 (モデル
                            // 違い・途中送信) で、発言はもうペルソナに読まれていて
                            // 取り消せない以上、ここで口を塞ぐと新しく話しかけるしか
                            // なくなる。エラーで返事が生まれなかった回 (上の出口 3) と
                            // 同じ印を立てる。停止そのものは尊重する — 勝手に再開は
                            // せず、回復はユーザーの一押しの後ろに置く。本文が出て
                            // からの停止は replied が立つのでここを通らない (そちらは
                            // 発言側の「続きの生成」が既に出る)。continue / retry 経由の
                            // 停止は呼び出し元の restoreAffordance が同じ線 (replied) で
                            // ボタンを戻すので、ここでは send だけを見る。
                            if (source === 'send' && !replied && landedMessageId) {
                                markRetryable(landedMessageId);
                            }
                        } else if (event.response) {
                            setMessages(prev => [...prev, { role: 'assistant', content: event.response }]);
                        }

                    } catch (e) {
                        malformedLines += 1;
                        console.error("Error parsing NDJSON line", e, line);
                    }
                }

                if (done) break;
            }

            if (malformedLines > 0) {
                // 下の catch へ落とす。そこには既に「発言が届いた印を持っているか」で
                // 復旧導線を分ける判断があるので、同じ道を通す。
                throw new Error(
                    `${malformedLines} NDJSON line(s) could not be parsed`,
                );
            }

            // 結果を見ないまま正常終了した回は異常。行儀のいい終了 (Next 中継の
            // 再起動など) では接続が正常終了の顔で閉じることがあり、その場合
            // ループは done で抜けて catch を通らず、何も表示されないまま
            // スピナーだけが消える。サーバーの正常な形では backend_worker の
            // finally (出口 3) が必ず何らかの結果イベントを流すので、
            // user_message_id だけ受けて終わるような「結果ゼロの正常終了」は
            // 切断と断定してよい。ユーザー停止 (cancelled) は正当な静かな
            // 終わりで、上の鏡が結果に数えるのでここには落ちない。
            // 「結果ゼロ」の判定はサーバーの _outcome_reached の裏返し —
            // 撤回されない結果が無く、撤回されずに残った断片も無いこと
            // (途中本文が全部 discard で引っ込められた回は結果ゼロ)。
            if (!sawFinalOutcome && chunkOutcomeKeys.size === 0) {
                throw new Error('stream ended without any outcome event');
            }
        } catch (error) {
            console.error(error);
            if (source === 'send' && !landedMessageId) {
                // 出口 7: ストリームからは届いたかどうか分からないまま切れた。
                // まずサーバーに保存結果を自動で問い合わせる — 読み取りのみで
                // LLM を使わないので自動でよい (2026-08-25 裁定「追加の推論は
                // ボタンの後ろ」の対象外)。分かったことだけを言い、分からない
                // まま (照会失敗・status unknown) なら従来の正直な文言に戻す。
                let resolved = false;
                if (sendContext) {
                    try {
                        const q = await apiFetch(
                            `/api/chat/message-outcome?client_message_id=${encodeURIComponent(sendContext.clientMessageId)}`,
                        );
                        if (q.ok) {
                            const outcome: {
                                status: string;
                                message_id?: string | null;
                                has_reply?: boolean | null;
                            } = await q.json();
                            console.log('[unknown_outcome] server lookup:', outcome);
                            if (outcome.status === 'found' && outcome.message_id) {
                                const serverId = outcome.message_id;
                                // 楽観表示の仮 id をサーバーの id に差し替える
                                // (user_message_id イベントが来なかった回の代わり)。
                                setMessages(prev => prev.map(m => (
                                    m.id === sendContext.tempId ? { ...m, id: serverId } : m
                                )));
                                if (outcome.has_reply) {
                                    // 発言は届いていて、応答も付いている。切れたのは
                                    // 配信だけなので、履歴を読み直して応答を画面に出す。
                                    await fetchHistory();
                                    setMessages(prev => [...prev, {
                                        role: 'system',
                                        content: uiText("app.page.text010"),
                                        isInfo: true,
                                        timestamp: new Date().toISOString(),
                                    }]);
                                } else {
                                    // 発言は届いているが、応答はまだ無い — 出口 3 と
                                    // 同じ事実なので同じ導線 (「再送」) に合流する。
                                    markRetryable(serverId);
                                    setMessages(prev => [...prev, {
                                        role: 'system',
                                        content: uiText("app.page.text011"),
                                        isError: true,
                                        errorCode: 'no_response',
                                        timestamp: new Date().toISOString(),
                                    }]);
                                }
                                resolved = true;
                            } else if (outcome.status === 'not_found') {
                                // 発言はサーバーに残っていない — 出口 4 と同じ形で
                                // 手元へ返す (吹き出しを引っ込めて、本文を入力欄へ)。
                                setMessages(prev => prev.filter(m => m.id !== sendContext.tempId));
                                chatInputRef.current?.restoreText(sendContext.content);
                                // 添付も一緒に戻す (出口 4 と同じ理由)。送っている間に
                                // 足した下書きの添付と、戻ってきた元の添付は**両方残す**
                                // — 片方を優先すると、もう片方が黙って消える (Codex #7)。
                                // 同じ添付が両方に居る回は id (添付ごとに一意) で弾く。
                                // 並びは本文と同じで、下書きが先・戻ってきたものが後。
                                if (sendContext.attachments.length > 0) {
                                    setAttachments(prev => {
                                        const prevIds = new Set(prev.map(a => a.id));
                                        const restored = sendContext.attachments.filter(a => !prevIds.has(a.id));
                                        return [...prev, ...restored];
                                    });
                                }
                                setMessages(prev => [...prev, {
                                    role: 'system',
                                    content: uiText("app.page.text012"),
                                    isError: true,
                                    errorCode: 'message_not_found',
                                    timestamp: new Date().toISOString(),
                                }]);
                                resolved = true;
                            }
                            // status 'unknown' はここでは扱わない — 下の正直な
                            // 文言に落とす。「分からない」を潰さない。
                        }
                    } catch (lookupError) {
                        // 問い合わせ自体が失敗 = 分からないまま。下の文言に落とす。
                        console.log('[unknown_outcome] server lookup failed:', lookupError);
                    }
                }
                if (!resolved) {
                    // サーバーに届いたかどうか、こちら側からは分からない。
                    // 分かった顔をせず、そのまま伝える。
                    setMessages(prev => [...prev, {
                        role: 'system',
                        content: uiText("app.page.text013"),
                        isError: true,
                        errorCode: 'unknown_outcome',
                        timestamp: new Date().toISOString(),
                    }]);
                }
            } else {
                setMessages(prev => [...prev, {
                    role: 'system',
                    content: source === 'continue'
                        ? uiText("app.page.text014")
                        : uiText("app.page.text015"),
                    isError: true,
                    errorCode: 'stream_broken',
                    timestamp: new Date().toISOString(),
                }]);
                if (landedMessageId) markRetryable(landedMessageId);
            }
        } finally {
            await finishReplyCycle();
        }
        return { replied, errorCode: lastErrorCode };
    };

    const handleSendMessage = async () => {
        const text = chatInputRef.current?.getValue() ?? '';
        if ((!text.trim() && attachments.length === 0) || loadingStatus) return;
        clearTransientNotices();
        // Block send while a video is still uploading, or if any attachment errored.
        const pendingUpload = attachments.find(a => a.uploading);
        if (pendingUpload) {
            alert(uiText("app.page.text016", { p1: pendingUpload.name }));
            return;
        }
        const errored = attachments.find(a => a.error);
        if (errored) {
            alert(uiText("app.page.text017", { p1: errored.name, p2: errored.error }));
            return;
        }
        isProcessingRef.current = true;
        // 前のターンで退避したまま届け先が来なかったフォールバックの注記は、
        // ここで捨てる (次のターンの発言に貼ると、起きていないターンの注記になる)。
        pendingReflexNoticeRef.current.clear();

        // Optimistic update
        // Temporary ID for key prop until refreshed
        const tempId = `temp-${Date.now()}`;
        const userMsg: Message = {
            id: tempId, role: 'user', content: text,
            sender: userIdentity.name || undefined,
            avatar: userIdentity.avatar || undefined,
            // base64 は FileReader.readAsDataURL の結果 = 既に "data:<mime>;base64,"
            // 付きの data URL。もう一度前置きを付けると壊れた画像になり、サーバーの
            // 行が届くまで代わりの文字 (alt) だけが出ていた。
            images: attachments
                .filter(a => a.type === 'image' && a.base64)
                .map(a => ({ url: a.base64 as string, mime_type: a.mimeType })),
            audios: attachments
                .filter(a => a.type === 'audio' && a.base64)
                .map(a => ({ url: a.base64 as string, mime_type: a.mimeType })),
            // Video preview uses the blob URL (no base64 copy); it's only valid for
            // this session, but the next history fetch replaces it with a real
            // /api/media/video/<name> URL from the server.
            videos: attachments
                .filter(a => a.type === 'video' && a.previewUrl)
                .map(a => ({ url: a.previewUrl as string, mime_type: a.mimeType })),
        };
        setMessages(prev => [...prev, userMsg]);
        chatInputRef.current?.clear();
        // 添付は同じ要求で送り、サーバーが保存してから発言を記録する
        showProgress(attachments.length > 0 ? 'uploading' : 'recording');

        const currentAttachments = attachments;
        const currentPlaybook = selectedPlaybook;
        const currentPlaybookArgs = playbookArgs;

        setAttachments([]);
        // Reset playbook args after sending
        setPlaybookArgs({});

        // ツール指定モードの場合は UI 状態 (Playbook 1 つ + Spell 複数) を
        // pre_spells エントリ列に変換して送る。meta_playbook と args は送らない
        // (UI センチネルはサーバー側に存在しない Playbook 名なので、そのまま渡すと
        // "playbook not found" になる)。pre_spells のフォーマットは
        // バックエンドの _SPELL_PATTERN / _SPELL_PATTERN_NO_ARGS と互換
        // (sea/runtime_llm.py)。
        const isToolSelectedMode = currentPlaybook === TOOL_MODE_SELECTED;
        const selectedToolName = isToolSelectedMode
            ? (currentPlaybookArgs?.selected_playbook || null)
            : null;
        const selectedSpellNames: string[] = isToolSelectedMode && Array.isArray(currentPlaybookArgs?.selected_spells)
            ? (currentPlaybookArgs.selected_spells as string[])
            : [];
        const preSpellsBuilt = isToolSelectedMode
            ? buildPreSpellsFromUI(selectedToolName, selectedSpellNames)
            : [];
        const preSpells = preSpellsBuilt.length > 0 ? preSpellsBuilt : undefined;
        const sendMetaPlaybook = isToolSelectedMode ? undefined : (currentPlaybook || undefined);
        const sendArgs = !isToolSelectedMode && Object.keys(currentPlaybookArgs).length > 0
            ? currentPlaybookArgs
            : undefined;

        // B-2 idempotency: 送信操作 1 回につき 1 つの UUID を生成。
        // fetch retry 等で同じ送信が複数回 backend に届いても、 backend は
        // UNIQUE(client_message_id) で既存行を返すだけで二重 INSERT しない。
        // See: docs/intent/building_memory_unified.md §B-2
        //
        // 注: crypto.randomUUID() は Secure Context 限定なので、 Tailscale
        // 経由スマホ等 (http://100.x.x.x:3000) では throw する。 そのケース
        // では非 secure context でも使える getRandomValues で UUID v4 を
        // 手組みするフォールバックに落ちる。
        const clientMessageId = (() => {
            if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
                try { return crypto.randomUUID(); } catch { /* fall through */ }
            }
            const bytes = new Uint8Array(16);
            crypto.getRandomValues(bytes);
            bytes[6] = (bytes[6] & 0x0f) | 0x40; // version 4
            bytes[8] = (bytes[8] & 0x3f) | 0x80; // variant
            const hex = Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
            return `${hex.slice(0,8)}-${hex.slice(8,12)}-${hex.slice(12,16)}-${hex.slice(16,20)}-${hex.slice(20)}`;
        })();

        try {
            // C-2: /chat/utter は発言契機入室。 target_building_id (= UI 上で
            // 表示中の建物) がサーバの真の現在地と異なれば、 backend が atomic
            // に move を実行してから発言処理に入る。 同建物発言なら move skip。
            const res = await apiFetch('/api/chat/utter', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    message: userMsg.content,
                    target_building_id: currentBuildingIdRef.current,
                    // B-1 CAS: クライアントが認識しているサーバの真の現在地。
                    // サーバ側と一致しなければ 409 で他クライアントの先行 move
                    // を検出できる。
                    expected_from_building_id: serverCurrentBuildingIdRef.current,
                    attachments: currentAttachments.length > 0 ? currentAttachments.map(a => (
                        a.type === 'video' && a.uri
                            ? { uri: a.uri, filename: a.name, type: a.type, mime_type: a.mimeType }
                            : { data: a.base64, filename: a.name, type: a.type, mime_type: a.mimeType }
                    )) : undefined,
                    meta_playbook: sendMetaPlaybook,
                    args: sendArgs,
                    pre_spells: preSpells,
                    client_message_id: clientMessageId,
                })
            });

            if (res.status === 409) {
                // CAS conflict (= B-1): 他クライアントが先に動いていた。
                // ユーザーに通知し、 status を再取得して serverCurrentBuildingId
                // を真の現在地に同期する。 メッセージ自体は再送が必要。
                // Region 内部への直行が入口で止まった回 (redirected_to_entrance、
                // docs/intent/region.md §2.5) も同じ形で届く: サーバーは入口まで
                // 移動済みで、発言は送っていない。表示中の部屋は変えない — 送り
                // 直せば入口から中への一歩になり、発言は意図した部屋に載る。
                let conflictMsg = uiText("app.page.text018");
                try {
                    const data = await res.json();
                    if (data?.detail?.message) conflictMsg = data.detail.message;
                    if (data?.detail?.current_building_id) {
                        updateServerBuildingId(data.detail.current_building_id);
                    }
                } catch { /* ignore JSON parse */ }
                // この発言はサーバーに保存されていない。alert だけで済ませると、
                // 閉じた瞬間に失敗の説明が消え、入力欄も空のままなので、本文を
                // 手で打ち直すしか手が残らない。③ の「取り消す」と同じ形で
                // 手元へ返す — 吹き出しを引っ込めて、本文を入力欄に戻す。
                setMessages(prev => prev.filter(m => m.id !== tempId));
                chatInputRef.current?.restoreText(userMsg.content);
                // 添付も一緒に戻す。本文だけ返しても、画像や音声や動画は消えた
                // ままなので「同じものをもう一度送る」ができない。動画はサーバー側に
                // 再送用のファイルが残るので、URI を手放すと参照できない置き土産に
                // なる。
                // 送っている間にも添付は足せる (ボタンは閉じていない)。丸ごと
                // 置き換えると、その間に足したものとアップロード中の状態まで消える。
                // 手が入っていないときだけ戻す。
                if (currentAttachments.length > 0) {
                    setAttachments(prev => (prev.length > 0 ? prev : currentAttachments));
                }
                setMessages(prev => [...prev, {
                    role: 'system',
                    content: conflictMsg,
                    isError: true,
                    errorCode: 'location_conflict',
                    timestamp: new Date().toISOString(),
                }]);
                // status を再取得して UI と整合させる
                try {
                    const statusRes = await apiFetch('/api/user/status');
                    if (statusRes.ok) {
                        const statusData = await statusRes.json();
                        if (statusData?.current_building_id) {
                            updateServerBuildingId(statusData.current_building_id);
                        }
                    }
                } catch (statusErr) {
                    console.error('Failed to refetch status after CAS conflict', statusErr);
                }
                // サイドバーの現在地マーカーをサーバーの現在地 (入口へ移った回を
                // 含む) に追従させる
                setMoveTrigger(prev => prev + 1);
                // 後片付けは必ず通す。読み手を切り出したことで、この早期 return は
                // もう外側の finally に拾われない (isProcessingRef が立ったままだと
                // 履歴の追従が止まる)。
                await finishReplyCycle();
                return;
            }

            if (!res.ok) {
                let errorDetails = `Status: ${res.status} ${res.statusText}`;
                try {
                    const errorText = await res.text();
                    errorDetails += ` - Body: ${errorText}`;
                } catch (e) { console.error('Failed to read error response body:', e); }
                throw new Error(`Failed to send message. ${errorDetails}`);
            }

            // 楽観的更新: utter が成功した時点で、 サーバ側の真の現在地は
            // target_building_id に移動済 (= utter が atomic に auto-move
            // した)。 次回発言時の expected_from が古い値だと 409 になるので
            // ここで先に同期しておく。
            updateServerBuildingId(currentBuildingIdRef.current);
            // Sidebar / RightSidebar の status / details を再 fetch させて
            // D-1 マーカーや滞在ユーザー表示をサーバの新しい現在地に追従させる。
            setMoveTrigger(prev => prev + 1);

            await consumeReplyStream(res, 'send', {
                clientMessageId,
                tempId,
                content: userMsg.content,
                attachments: currentAttachments,
            });
        } catch (error) {
            console.error(error);
            setMessages(prev => [...prev, {
                role: 'system',
                content: uiText("app.page.text019"),
                isError: true,
                errorCode: 'send_failed',
                timestamp: new Date().toISOString(),
            }]);
            await finishReplyCycle();
        }
    };

    // 追加の推論は必ずこの二つのボタンの後ろにある (2026-08-25 まはー裁定)。
    // どちらも発言を送り直さない — 起こすのは応答だけ。
    const runMessageAction = async (
        endpoint: 'continue' | 'retry',
        messageId: string,
    ) => {
        if (loadingStatus) return;
        clearTransientNotices();
        isProcessingRef.current = true;
        // 前のターンで届け先が来なかったフォールバックの注記の控えを捨てる —
        // 送信と同じく、ここも新しい応答ターンの入口 (続き・やり直し)。捨てないと、
        // 起きていないターンの発言に古い注記が貼られる。
        pendingReflexNoticeRef.current.clear();
        showProgress('preparing');
        // 押した瞬間にボタンを下ろす。二度押しで二重に走らせない。
        setMessages(prev => prev.map(m => (
            m.id === messageId
                ? { ...m, ...(endpoint === 'continue' ? { interrupted: false } : { needsRetry: false }) }
                : m
        )));
        // 下ろしたボタンを戻す。**線は「応答が生まれたか」** — 「ストリームが
        // 始まったか」ではない。始まっても中で「応答できる相手がいません」が
        // 返るだけの回があり、そこで戻さないとボタンが消えたまま残る。
        // ただし、やり直しても結果が変わらない終わり方 (相手が居ない) では
        // 戻さない — 押しても同じ結果しか返らない操作を出し続けることになる。
        const restoreAffordance = (retryUseless = false) => {
            setMessages(prev => prev.map(m => (
                m.id === messageId
                    ? {
                        ...m,
                        ...(endpoint === 'continue'
                            ? { interrupted: true }
                            : { needsRetry: true, retryUseless }),
                    }
                    : m
            )));
        };
        try {
            const res = await apiFetch(`/api/chat/${endpoint}`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ message_id: messageId }),
            });
            if (!res.ok) {
                // サーバーの門番の拒否 (409 already_replied / 503 など) は
                // 理由付きの JSON で届く。正直な文言をそのまま画面に出す —
                // 一般化した「やり直せませんでした」に潰すと、待てば直る回と
                // 押しても無駄な回の区別がユーザーに渡らない。
                let detailCode: string | undefined;
                let detailMessage: string | undefined;
                try {
                    const body = await res.json();
                    if (body && typeof body.detail === 'object' && body.detail !== null) {
                        detailCode = body.detail.code;
                        detailMessage = body.detail.message;
                    }
                } catch { /* JSON でない本文は既定の文言に落とす */ }
                if (detailCode === 'already_replied') {
                    // 既に応答が付いている。やり直しは何度押しても拒否される
                    // ので、ボタンは戻さない。その応答を画面がまだ持っていない
                    // 可能性があるので履歴を読み直す。
                    await fetchHistory();
                    setMessages(prev => [...prev, {
                        role: 'system',
                        content: detailMessage || uiText("app.page.text020"),
                        isInfo: true,
                        timestamp: new Date().toISOString(),
                    }]);
                    await finishReplyCycle();
                    return;
                }
                restoreAffordance();
                setMessages(prev => [...prev, {
                    role: 'system',
                    content: detailMessage || (endpoint === 'continue'
                        ? uiText("app.page.text021")
                        : uiText("app.page.text022")),
                    isError: true,
                    errorCode: detailCode || 'action_failed',
                    timestamp: new Date().toISOString(),
                }]);
                await finishReplyCycle();
                return;
            }
            const outcome = await consumeReplyStream(res, endpoint);
            if (!outcome.replied) {
                restoreAffordance(
                    RETRY_CHANGES_NOTHING.has(outcome.errorCode || ''),
                );
            }
        } catch (error) {
            console.error(error);
            restoreAffordance();
            setMessages(prev => [...prev, {
                role: 'system',
                content: endpoint === 'continue'
                    ? uiText("app.page.text023")
                    : uiText("app.page.text024"),
                isError: true,
                errorCode: 'action_failed',
                timestamp: new Date().toISOString(),
            }]);
            await finishReplyCycle();
        }
    };

    // 発言を「なかったことにする」。取り消せるかどうかは好みでは決まらず、
    // ペルソナがもう読んだかで決まる (読まれた後は取り消せない)。消すのではなく
    // 入力欄へ返す — ユーザーの発言はユーザーのものなので、手元に戻す形にする。
    const handleWithdrawMessage = async (messageId: string) => {
        if (loadingStatus) return;
        // 押した瞬間に閉じる。取り消しは元に戻せない操作なので、2 発目が飛ぶと
        // 「1 発目で消えた発言」を相手に、2 発目が別の結果 (not_found など) を
        // 返して画面に出る。
        if (withdrawingRef.current) return;
        withdrawingRef.current = messageId;
        setWithdrawingId(messageId);
        clearTransientNotices();
        try {
            const res = await apiFetch('/api/chat/withdraw', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ message_id: messageId }),
            });
            if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
            const data = await res.json();
            if (data.withdrawn) {
                setMessages(prev => prev.filter(m => m.id !== messageId));
                chatInputRef.current?.restoreText(data.content || '');
            } else {
                // 取り消せなかった = 何も起きていない。ここで needsRetry を
                // 下ろすと「再送」まで消え、**まさに再送が要る場面**
                // (読まれたが返事が生まれなかった発言) で復旧手段が無くなる。
                // 二度と成功しない「取り消す」だけを引っ込める。
                setMessages(prev => prev.map(m => (
                    m.id === messageId ? { ...m, withdrawBlocked: true } : m
                )));
                setMessages(prev => [...prev, {
                    role: 'system',
                    content: data.message || uiText("app.page.text025"),
                    isInfo: true,
                    timestamp: new Date().toISOString(),
                }]);
            }
        } catch (error) {
            console.error(error);
            setMessages(prev => [...prev, {
                role: 'system',
                content: uiText("app.page.text026"),
                isError: true,
                errorCode: 'action_failed',
                timestamp: new Date().toISOString(),
            }]);
        } finally {
            withdrawingRef.current = null;
            setWithdrawingId(null);
        }
    };

    const handleStopGeneration = async () => {
        // Signal backend to cancel active LLM generation
        // Don't abort() the fetch — let the backend's cancellation flow
        // send streaming_complete and cancelled events naturally.
        // 止める対象は「表示している建物」のペルソナ (ユーザーの今いる建物では
        // ない。docs/intent/stop_button.md)。
        try {
            await apiFetch('/api/chat/stop', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ building_id: currentBuildingIdRef.current }),
            });
        } catch (e) {
            console.error('Failed to send stop request:', e);
        }
        // 止まったかどうかを次の 3 秒を待たずに確かめ直す
        refreshServerRunningRef.current();
    };

    // Video files are uploaded via multipart so we never base64-encode the
    // whole file in the browser. The endpoint normalizes via ffmpeg
    // (1FPS 480p, 90s cap) and returns a saiverse://video/<filename> reference
    // we can hand off to /api/chat/send by URI instead of by inline data.
    const uploadVideoToServer = async (file: File): Promise<{ uri: string }> => {
        const fd = new FormData();
        fd.append('file', file);
        const res = await apiFetch('/api/media/upload-video', { method: 'POST', body: fd });
        if (!res.ok) {
            let detail = `HTTP ${res.status}`;
            try {
                const body = await res.json();
                if (body?.detail) detail = body.detail;
            } catch { /* response wasn't JSON */ }
            throw new Error(detail);
        }
        const data = await res.json();
        if (!data?.filename) throw new Error('Server did not return a video filename');
        return { uri: `saiverse://video/${data.filename}` };
    };

    const addFile = (file: File) => {
        const mimeType = file.type || 'application/octet-stream';
        const fileType = getFileType(file.name, mimeType);
        const id = `att-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;

        if (fileType === 'video') {
            // Inline preview uses a blob URL — keeps the file referenced by handle
            // instead of duplicating bytes as base64 in memory.
            const previewUrl = URL.createObjectURL(file);
            setAttachments(prev => [...prev, {
                id, name: file.name, type: fileType, mimeType,
                previewUrl, uploading: true,
            }]);
            uploadVideoToServer(file).then(({ uri }) => {
                setAttachments(prev => prev.map(a =>
                    a.id === id ? { ...a, uri, uploading: false } : a
                ));
            }).catch(err => {
                console.error('Video upload failed:', err);
                setAttachments(prev => prev.map(a =>
                    a.id === id ? { ...a, uploading: false, error: String(err?.message || err) } : a
                ));
            });
            return;
        }

        // image / audio / document: keep the existing base64 path (small payloads)
        const reader = new FileReader();
        reader.onloadend = () => {
            const base64 = reader.result as string;
            setAttachments(prev => [...prev, {
                id, name: file.name, type: fileType, mimeType, base64,
            }]);
        };
        reader.readAsDataURL(file);
    };

    const handleFileUpload = (e: ChangeEvent<HTMLInputElement>) => {
        if (e.target.files && e.target.files.length > 0) {
            const files = Array.from(e.target.files);
            files.forEach(addFile);
            // Reset input to allow selecting the same files again
            if (fileInputRef.current) fileInputRef.current.value = '';
        }
    };

    const removeAttachment = (index: number) => {
        setAttachments(prev => {
            const target = prev[index];
            if (target?.previewUrl) URL.revokeObjectURL(target.previewUrl);
            return prev.filter((_, i) => i !== index);
        });
    };

    const clearAllAttachments = () => {
        setAttachments(prev => {
            prev.forEach(a => { if (a.previewUrl) URL.revokeObjectURL(a.previewUrl); });
            return [];
        });
        if (fileInputRef.current) fileInputRef.current.value = '';
    };

    // Close plus menu on outside click
    useEffect(() => {
        if (!showPlusMenu) return;
        const handleClickOutside = (e: MouseEvent) => {
            if (plusMenuRef.current && !plusMenuRef.current.contains(e.target as Node)) {
                setShowPlusMenu(false);
            }
        };
        document.addEventListener('mousedown', handleClickOutside);
        return () => document.removeEventListener('mousedown', handleClickOutside);
    }, [showPlusMenu]);

    // Close usage tooltip when tapping outside
    useEffect(() => {
        if (!usageTooltipId) return;
        const handleClickOutside = () => setUsageTooltipId(null);
        document.addEventListener('mousedown', handleClickOutside);
        return () => document.removeEventListener('mousedown', handleClickOutside);
    }, [usageTooltipId]);

    const handleContextPreview = async () => {
        setShowPlusMenu(false);
        setShowContextPreview(true);
        setContextPreviewLoading(true);
        setContextPreviewData(null);

        try {
            const attachmentTypes = attachments.map(a => {
                if (a.type === 'image') return 'image';
                if (a.type === 'audio') return 'audio';
                if (a.type === 'video') return 'video';
                return 'document';
            });
            // ツール指定モードのセンチネルは meta_playbook として送らない
            // (サーバー側に該当 Playbook はなく、preview のコンテキスト計算は
            // どちらのモードでも default Playbook 基準で問題ない)。
            const previewMetaPlaybook = selectedPlaybook === TOOL_MODE_SELECTED
                ? undefined
                : (selectedPlaybook || undefined);
            const res = await apiFetch('/api/chat/preview', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    message: chatInputRef.current?.getValue() || '(empty)',
                    building_id: currentBuildingIdRef.current,
                    meta_playbook: previewMetaPlaybook,
                    attachment_count: attachments.length,
                    attachment_types: attachmentTypes,
                }),
            });
            if (!res.ok) {
                throw new Error(`HTTP ${res.status}`);
            }
            const data = await res.json();
            setContextPreviewData(data);
        } catch (err) {
            console.error('Context preview failed:', err);
            setContextPreviewData({ personas: [] });
        } finally {
            setContextPreviewLoading(false);
        }
    };

    // Drag & Drop handlers (using counter to prevent flickering)
    const dragCounter = useRef(0);

    const handleDragEnter = (e: React.DragEvent) => {
        e.preventDefault();
        e.stopPropagation();
        dragCounter.current++;
        if (dragCounter.current === 1) {
            setIsDragOver(true);
        }
    };

    const handleDragOver = (e: React.DragEvent) => {
        e.preventDefault();
        e.stopPropagation();
    };

    const handleDragLeave = (e: React.DragEvent) => {
        e.preventDefault();
        e.stopPropagation();
        dragCounter.current--;
        if (dragCounter.current === 0) {
            setIsDragOver(false);
        }
    };

    const handleDrop = (e: React.DragEvent) => {
        e.preventDefault();
        e.stopPropagation();
        dragCounter.current = 0;
        setIsDragOver(false);

        const files = Array.from(e.dataTransfer.files);
        if (files.length === 0) return;
        files.forEach(addFile);
    };

    // ゲーム外からセッションログを閲覧中か (= 入力を read-only にする条件)
    const sessionLogReadOnly = !!activeGame && !activeGame.inside && sessionLogPeek;

    return (
        <div
            className={styles.container}
            onTouchStart={handleTouchStart}
            onTouchMove={handleTouchMove}
        >
            <SystemAlertBanner backendConnected={backendConnected} />
            <Sidebar
                refreshTrigger={backendConnected}
                viewingBuildingId={currentBuildingId}
                serverMoveTrigger={moveTrigger}
                onMove={(buildingId?: string) => {
                    if (!buildingId) return;
                    viewBuilding(buildingId);
                }}
                isOpen={isLeftOpen}
                onOpen={() => setIsLeftOpen(true)}
                onClose={() => setIsLeftOpen(false)}
            />

            <main className={`${styles.contentWrapper} ${isRoomViewColumn ? styles.contentWrapperBesideRoomView : ''}`}>
                <header className={styles.header}>
                    <div className={styles.headerLeft}>
                        <button
                            className={styles.mobileMenuBtn}
                            onClick={() => setIsLeftOpen(true)}
                            title={uiText("app.page.label004")}
                        >
                            <Menu size={20} />
                        </button>
                        <h1>{currentBuildingName}</h1>
                        {activeGame && (activeGame.inside ? (
                            currentBuildingId === serverBuildingId ? (
                                <span data-i18n="app.page.text027 app.page.text028 app.page.text029"
                                    title={uiText("app.page.text027", { p1: activeGame.region_name ?? activeGame.region_id, p2: activeGame.scene ? ` / scene: ${activeGame.scene}` : '' })}
                                    style={{ fontSize: '0.8rem', opacity: 0.75, whiteSpace: 'nowrap' }}
                                >
                                    🎲 {activeGame.region_name ?? uiText("app.page.text028")}{activeGame.phase === 'paused' ? uiText("app.page.text029") : ''}
                                </span>
                            ) : (
                                <span data-i18n="app.page.text030 app.page.text031 app.page.text032"
                                    title={uiText("app.page.text030", { p1: activeGame.region_name ?? activeGame.region_id })}
                                    style={{ fontSize: '0.8rem', opacity: 0.45, whiteSpace: 'nowrap' }}
                                >
                                    🎲 {activeGame.region_name ?? uiText("app.page.text031")}{uiText("app.page.text032")}</span>
                            )
                        ) : (
                            // ゲーム外 (入口含む): どこに居てもログ閲覧 + 復帰を出す。
                            // 復帰の認可は参加者資格 (場所要件なし、docs/intent/region.md §7)
                            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: '0.8rem', whiteSpace: 'nowrap' }}>
                                <span data-i18n="app.page.text033 app.page.text034 app.page.text035"
                                    title={uiText("app.page.text033", { p1: activeGame.region_name ?? activeGame.region_id, p2: activeGame.at_entrance ? uiText("common.extra001") : uiText("common.extra002"), p3: activeGame.phase === 'paused' ? uiText("common.extra003") : '' })}
                                    style={{ opacity: 0.75 }}
                                >
                                    🎲 {activeGame.region_name ?? uiText("app.page.text034")}{activeGame.phase === 'paused' ? uiText("app.page.text035") : ''}
                                </span>
                                <button data-i18n="app.page.text036 app.page.text037 app.page.text038 app.page.text039"
                                    onClick={toggleSessionLogPeek}
                                    title={sessionLogPeek ? uiText("app.page.text036") : uiText("app.page.text037")}
                                    style={{
                                        background: 'rgba(120,180,255,0.12)',
                                        border: '1px solid rgba(120,180,255,0.4)',
                                        borderRadius: 6, color: 'inherit', cursor: 'pointer',
                                        padding: '2px 8px', fontSize: '0.75rem', whiteSpace: 'nowrap',
                                    }}
                                >
                                    {sessionLogPeek ? uiText("app.page.text038") : uiText("app.page.text039")}
                                </button>
                                <button data-i18n="app.page.text040 app.page.text041"
                                    onClick={handleRejoinGame}
                                    title={uiText("app.page.text040")}
                                    style={{
                                        background: 'rgba(130,220,160,0.15)',
                                        border: '1px solid rgba(130,220,160,0.5)',
                                        borderRadius: 6, color: 'inherit', cursor: 'pointer',
                                        padding: '2px 8px', fontSize: '0.75rem', whiteSpace: 'nowrap',
                                    }}
                                >{uiText("app.page.text041")}</button>
                            </span>
                        ))}
                    </div>
                    <div className={styles.headerRight}>
                        <ActiveClientIndicator isActive={isActiveClientTab} />
                        {hasUnreadAnnouncements && (
                            <button data-i18n="app.page.text042"
                                className={styles.iconBtn}
                                onClick={() => { window.location.href = '/announcements'; }}
                                title={uiText("app.page.text042")}
                            >
                                <span className={styles.bellWrapper}>
                                    <Bell size={20} />
                                    <span className={styles.bellDot} />
                                </span>
                            </button>
                        )}
                        <button data-i18n="app.page.text043 app.page.text044"
                            className={`${styles.iconBtn} ${isMapModalOpen ? styles.active : ''}`}
                            onClick={() => setIsMapModalOpen(v => !v)}
                            title={isMapModalOpen ? uiText("app.page.text043") : uiText("app.page.text044")}
                        >
                            <MapIcon size={20} />
                        </button>
                        <button
                            className={styles.iconBtn}
                            onClick={() => setIsPeopleModalOpen(true)}
                            title={uiText("app.page.label005")}
                        >
                            <Users size={20} />
                        </button>
                        {/* ログとルームビューの切り替え (overlayMode の間だけ出す) */}
                        {overlayMode && (
                            <button data-i18n="app.page.roomViewToggleRoom app.page.roomViewToggleLog"
                                type="button"
                                className={`${styles.iconBtn} ${styles.roomViewToggle} ${roomViewSwitch.view === 'room' ? styles.roomViewToggleActive : ''}`}
                                onClick={roomViewSwitch.toggle}
                                title={roomViewSwitch.view === 'room' ? uiText("app.page.roomViewToggleLogTitle") : uiText("app.page.roomViewToggleRoomTitle")}
                                aria-label={roomViewSwitch.view === 'room' ? uiText("app.page.roomViewToggleLogTitle") : uiText("app.page.roomViewToggleRoomTitle")}
                            >
                                {roomViewSwitch.view === 'room' ? <MessagesSquare size={18} /> : <ImageIcon size={18} />}
                                <span className={styles.roomViewToggleLabel}>
                                    {roomViewSwitch.view === 'room' ? uiText("app.page.roomViewToggleLog") : uiText("app.page.roomViewToggleRoom")}
                                </span>
                            </button>
                        )}
                        <button
                            className={`${styles.iconBtn} ${isInfoOpen ? styles.active : ''}`}
                            onClick={() => setIsInfoOpen(!isInfoOpen)}
                            title={uiText("app.page.label006")}
                        >
                            <Info size={20} />
                        </button>
                    </div>
                </header>

                {isShuttingDown && (
                    <div className={styles.updatingBanner}>
                        <Power size={16} />
                        <div className={styles.updatingContent}>
                            <div>{uiText("app.page.shutdownBannerTitle")}</div>
                            <div>{uiText("app.page.shutdownBannerSubtitle")}</div>
                        </div>
                    </div>
                )}

                {isUpdating && !isShuttingDown && (
                    <div className={styles.updatingBanner}>
                        <Loader size={16} className={styles.spinIcon} />
                        <div className={styles.updatingContent}>
                            <div>
                                {updatingLabel
                                    ? updatingLabel
                                    : `${uiText("app.page.label007")}${updatingTargetVersion.current ? ` to v${updatingTargetVersion.current}` : ''}${uiText("app.page.label008")}`}
                            </div>
                            <div>{uiText("app.page.label009")}</div>
                        </div>
                    </div>
                )}

                {!backendConnected && !isUpdating && !isShuttingDown && (
                    <div className={styles.backendErrorBanner}>
                        <AlertTriangle size={16} />
                        <div className={styles.backendErrorContent}>
                            <div>{uiText("app.page.label010")}</div>
                            <div>{uiText("app.page.label011")}</div>
                        </div>
                    </div>
                )}

                {updateAvailable && updateAvailable.returnToStable && !isUpdating && !isShuttingDown && (
                    <div className={styles.updateAvailableBanner}>
                        <ArrowUpCircle size={16} />
                        <div className={styles.updateAvailableContent}>
                            <div data-i18n="app.page.returnToStableNotice">{uiText("app.page.returnToStableNotice", { p1: updateAvailable.version, p2: app_state_version })}</div>
                        </div>
                        <button data-i18n="app.page.returnToStableButton"
                            className={styles.updateButton}
                            onClick={handleReturnToStable}
                        >
                            {uiText("app.page.returnToStableButton")}</button>
                    </div>
                )}

                {updateAvailable && !updateAvailable.returnToStable && !isUpdating && !isShuttingDown && (
                    <div className={styles.updateAvailableBanner}>
                        <ArrowUpCircle size={16} />
                        <div className={styles.updateAvailableContent}>
                            <div>{uiText("app.page.label012")}{updateAvailable.version} {uiText("app.page.label013")}{app_state_version})</div>
                        </div>
                        <button
                            className={styles.updateButton}
                            onClick={handleTriggerUpdate}
                        >
                            {uiText("app.page.label014")}</button>
                    </div>
                )}

                {showStartupWarnings && startupWarnings.length > 0 && (
                    <div className={styles.startupWarningBanner}>
                        <AlertTriangle size={16} />
                        <div className={styles.startupWarningContent}>
                            {startupWarnings.map((msg, i) => (
                                <div key={i}>{msg}</div>
                            ))}
                        </div>
                        <button
                            className={styles.startupWarningClose}
                            onClick={() => setShowStartupWarnings(false)}
                            title={uiText("app.page.label015")}
                        >
                            <X size={14} />
                        </button>
                    </div>
                )}

                {reembedNeeded && (
                    <div className={styles.reembedBanner}>
                        <RefreshCw size={16} className={isReembeddingAll ? styles.spinIcon : undefined} />
                        <div className={styles.reembedBannerContent}>
                            <div>{reembedNeeded.message}</div>
                            {reembedBannerProgress && <div>{reembedBannerProgress}</div>}
                        </div>
                        <button data-i18n="app.page.text045"
                            className={styles.reembedRunButton}
                            onClick={handleReembedAll}
                            disabled={isReembeddingAll}
                        >
                            {isReembeddingAll ? 'Processing...' : uiText("app.page.text045")}
                        </button>
                        {!isReembeddingAll && (
                            <button data-i18n="app.page.text046"
                                className={styles.reembedLaterButton}
                                onClick={handleReembedLater}
                            >{uiText("app.page.text046")}</button>
                        )}
                    </div>
                )}

                {/* ログを包む要素。overlayMode でルームビューに切り替えている間は、ログを
                    外さず (スクロールの位置と ref を保ったまま) その上にルームビューを重ねる。 */}
                <div className={styles.chatStage}>
                <div
                    className={styles.chatArea}
                    ref={chatAreaRef}
                    onScroll={handleScroll}
                    onWheel={markUserScrollInput}
                    onTouchMove={markUserScrollInput}
                    onPointerDown={() => { userScrollPointerDownRef.current = true; }}
                    {...(showRoomOverlay ? { inert: true, 'aria-hidden': true } : {})}
                >
                    <HistoryContinuation
                        oldestId={messages[0]?.id}
                        hasMore={hasMore}
                        ready={isHistoryLoaded}
                        loading={isLoadingMore}
                        onLoad={fetchHistory}
                    />
                    {isLoadingMore && <div style={{ textAlign: 'center', padding: '10px', color: '#666' }}>{uiText("app.page.label016")}</div>}
                    {lostBuildingNotice !== null && (
                        <div className={styles.lostBuildingNotice} role="status">
                            <AlertTriangle size={20} className={styles.lostBuildingNoticeIcon} />
                            {lostBuildingNotice === 'empty' ? (
                                <span data-i18n="app.page.text095">{uiText("app.page.text095")}</span>
                            ) : (
                                <span data-i18n="app.page.text096">{uiText("app.page.text096")}</span>
                            )}
                        </div>
                    )}
                    {(() => {
                        // Filter at the render boundary once, then compute same-Pulse
                        // chaining over the visible sequence so hidden movement notices
                        // do not break a same-Pulse multi-Beat chain.
                        const visibleEntries = messages.map((msg, idx) => {
                            // Keep all records/IDs for pagination and polling; only suppress this render.
                            if (!shouldShowMovementMessage(msg, movementNoticeSettings, currentBuildingId)) return null;
                            return { msg, idx };
                        }).filter((entry): entry is { msg: Message; idx: number } => entry !== null);
                        const pulseChains = computePulseChainFlags(visibleEntries.map((entry) => entry.msg));
                        return visibleEntries.map(({ msg, idx }, vIdx) => {
                        // System notices (world events / warnings / info) are NOT AI utterances:
                        // render them author-less and compact, distinct from user/assistant bubbles.
                        // Errors stay as assistant cards (role 'assistant', has retry/detail affordances).
                        const isSystemNotice = (msg.role === 'host' || msg.role === 'system') && !msg.isError;
                        if (isSystemNotice) {
                            return (
                                <div key={msg._clientKey || msg.id || idx} className={styles.systemNotice}>
                                    {msg.isWarning ? (
                                        <div className={`${styles.systemNoticeInner} ${styles.systemNoticeWarning}`}>
                                            <span className={styles.systemNoticeIcon}>⚠️</span>
                                            <span>{msg.content}</span>
                                        </div>
                                    ) : msg.isInfo ? (
                                        <div className={`${styles.systemNoticeInner} ${styles.systemNoticeInfo}`}>
                                            <span className={styles.systemNoticeIcon}>ℹ️</span>
                                            <span>{msg.content}</span>
                                        </div>
                                    ) : (
                                        <div className={styles.systemNoticeInner}>
                                            <MessageMarkdown
                                                content={msg.content}
                                                components={markdownComponents}
                                                personaId={msg.persona_id || msg._persona_id}
                                                buildingId={msg.building_id || currentBuildingId || undefined}
                                            />
                                        </div>
                                    )}
                                    {msg.failure_detail && (
                                        <div className={styles.systemNoticeFailureDetail}>
                                            <div>
                                                <span data-i18n="app.page.failureDetail.label">{uiText("app.page.failureDetail.label")}</span>
                                                {typeof msg.failure_detail.message === 'string' && msg.failure_detail.message
                                                    ? msg.failure_detail.message
                                                    : msg.failure_detail.error_code}
                                            </div>
                                            {typeof msg.failure_detail.message === 'string' && msg.failure_detail.message && (
                                                <div>
                                                    <span data-i18n="app.page.failureDetail.code">{uiText("app.page.failureDetail.code")}</span>
                                                    {msg.failure_detail.error_code}
                                                </div>
                                            )}
                                            {msg.failure_detail.model && (
                                                <div>
                                                    <span data-i18n="app.page.failureDetail.model">{uiText("app.page.failureDetail.model")}</span>
                                                    {msg.failure_detail.model}
                                                </div>
                                            )}
                                            {msg.failure_detail.technical_detail && (
                                                <div className={styles.systemNoticeFailureDetailRaw}>
                                                    <span data-i18n="app.page.failureDetail.raw">{uiText("app.page.failureDetail.raw")}</span>
                                                    {msg.failure_detail.technical_detail}
                                                </div>
                                            )}
                                        </div>
                                    )}
                                    {msg.timestamp && (
                                        <span className={styles.systemNoticeTime}>{new Date(msg.timestamp).toLocaleString(getFormatLocale())}</span>
                                    )}
                                </div>
                            );
                        }
                        // 同じペルソナかつ同じ非空 pulse_id の連続 Beat だけを連結表示し、
                        // 2 個目以降の顔と名前を省く。別 pulse_id や旧 DB 行 (pulse_id 欠損) は
                        // 独立した別ターンの発言として通常どおり顔と名前・間隔を保つ
                        // (docs/intent/phase_response_ui_and_tts.md)。
                        const chain = pulseChains[vIdx];
                        const continuesSamePulse = chain.samePulseAsPrev;
                        const pulseChainClass = chain.inPulseChain
                            ? `${styles.pulseChainItem} ${
                                !chain.samePulseAsPrev && chain.samePulseAsNext
                                    ? styles.pulseChainFirst
                                    : chain.samePulseAsPrev && chain.samePulseAsNext
                                        ? styles.pulseChainMiddle
                                        : styles.pulseChainLast
                            }`
                            : '';
                        const activePhases = msg._streaming
                            ? (msg._streamingPhases ?? msg.output_phases)
                            : msg.output_phases;
                        const phaseSplit = splitDisplayPhases(activePhases, msg.content, !!msg._streaming);
                        return (
                        <div key={msg._clientKey || msg.id || idx} className={`${styles.message} ${styles[msg.role]} ${continuesSamePulse ? styles.continuedBubble : ''} ${pulseChainClass}`}>
                            <div className={`${styles.card} ${msg.isError ? styles.errorCard : ''} ${msg.isError && msg.errorCode ? styles[`error_${msg.errorCode}`] : ''}`}>
                                {!continuesSamePulse && (
                                    <div className={styles.cardHeader}>
                                        <img
                                            src={msg.avatar || (msg.role === 'user' ? (userIdentity.avatar || '/api/static/builtin_icons/user.png') : '/api/static/builtin_icons/host.png')}
                                        alt={uiText("app.page.label017")}
                                            className={styles.avatar}
                                        />
                                        <span data-i18n="app.page.userFallbackName" className={styles.sender}>{msg.sender || (msg.role === 'user' ? (userIdentity.name || uiText("app.page.userFallbackName")) : 'Assistant')}</span>
                                    </div>
                                )}
                                <div className={styles.cardBody}>
                                    {msg.images && msg.images.length > 0 && (
                                        <div className={styles.messageImages}>
                                            {msg.images.map((img, imgIdx) => (
                                                <img
                                                    key={imgIdx}
                                                    src={img.url}
                                                    alt={uiText("app.page.attachmentImageAlt", { p1: imgIdx + 1 })}
                                                    className={styles.messageImage}
                                                    onClick={() => window.open(img.url, '_blank')}
                                                />
                                            ))}
                                        </div>
                                    )}
                                    {msg.audios && msg.audios.length > 0 && (
                                        <div style={{ display: 'flex', flexDirection: 'column', gap: '0.4rem', margin: '0.4rem 0' }}>
                                            {msg.audios.map((a, idx) => (
                                                <audio data-i18n="app.page.text047"
                                                    key={`a-${idx}`}
                                                    controls
                                                    preload="metadata"
                                                    src={a.url}
                                                    style={{ width: '100%', maxWidth: '420px' }}
                                                >{uiText("app.page.text047")}</audio>
                                            ))}
                                        </div>
                                    )}
                                    {msg.videos && msg.videos.length > 0 && (
                                        <div style={{ display: 'flex', flexDirection: 'column', gap: '0.4rem', margin: '0.4rem 0' }}>
                                            {msg.videos.map((v, idx) => (
                                                <video data-i18n="app.page.text048"
                                                    key={`v-${idx}`}
                                                    controls
                                                    preload="metadata"
                                                    src={v.url}
                                                    style={{ width: '100%', maxWidth: '480px', borderRadius: '6px' }}
                                                >{uiText("app.page.text048")}</video>
                                            ))}
                                        </div>
                                    )}
                                    {msg.isError ? (
                                        <div className={styles.errorContent}>
                                            <div className={styles.errorHeader}>
                                                <span className={styles.errorIcon}>
                                                    {({rate_limit: '⏱️', timeout: '⏰', safety_filter: '🛡️', server_error: '🔧', empty_response: '📭', authentication: '🔑', payment: '💳', no_response: '💭', no_responder: '🚪', unknown_outcome: '❓', stream_broken: '🔌', send_failed: '🔌', message_not_found: '🔍', location_conflict: '📍', model_unavailable: '🧩'} as Record<string, string>)[msg.errorCode || ''] || '⚠️'}
                                                </span>
                                                <span className={styles.errorMessage}>{msg.content}</span>
                                            </div>
                                            <div data-i18n="app.page.text049 app.page.text050 app.page.text051 app.page.text052 app.page.text053 app.page.text054 app.page.text055 app.page.text056 app.page.text057 app.page.text058 app.page.text059 app.page.text060 app.page.text061 app.page.text062 app.page.modelUnavailable app.page.text063 app.page.text064 app.page.text065 app.page.text066 app.page.continueSafetyFilter app.page.continueTimeout app.page.continueRateLimit app.page.continueServerError app.page.continueModelUnavailable app.page.continuePayment app.page.continueAuthentication app.page.continueDefault app.page.movedContinueSafetyFilter app.page.movedContinueTimeout app.page.movedContinueRateLimit app.page.movedContinueServerError app.page.movedContinueModelUnavailable app.page.movedContinuePayment app.page.movedContinueAuthentication app.page.movedContinueDefault" style={{ fontSize: '0.85em', opacity: 0.75, lineHeight: 1.4, marginTop: '4px' }}>
                                                {msg.interruptedBuildingId ? (
                                                    // 返事が止まった発言が、スペルでペルソナが移った
                                                    // 先の部屋にある回。この部屋では押せないので、
                                                    // その部屋へ行って「続きの生成」を押すよう案内する。
                                                    // 部屋の表示名が届かなかった回は id で代える。
                                                    ((room: string) => ({
                                                        safety_filter: uiText("app.page.movedContinueSafetyFilter", { p1: room }),
                                                        timeout: uiText("app.page.movedContinueTimeout", { p1: room }),
                                                        rate_limit: uiText("app.page.movedContinueRateLimit", { p1: room }),
                                                        server_error: uiText("app.page.movedContinueServerError", { p1: room }),
                                                        model_unavailable: uiText("app.page.movedContinueModelUnavailable", { p1: room }),
                                                        payment: uiText("app.page.movedContinuePayment", { p1: room }),
                                                        authentication: uiText("app.page.movedContinueAuthentication", { p1: room }),
                                                    } as Record<string, string>)[msg.errorCode || '']
                                                        || uiText("app.page.movedContinueDefault", { p1: room })
                                                    )(msg.interruptedBuildingName || msg.interruptedBuildingId)
                                                ) : msg.interruptedMessageId ? (
                                                    // 返事が途中で止まり、ペルソナの発言に「続きの生成」を
                                                    // 出した回。「再送」は出ていない (押しても断られる) ので、
                                                    // その発言の「続きの生成」を案内する。原因ごとの前置きは
                                                    // 下の通常の案内と同じ。
                                                    ({
                                                        safety_filter: uiText("app.page.continueSafetyFilter"),
                                                        timeout: uiText("app.page.continueTimeout"),
                                                        rate_limit: uiText("app.page.continueRateLimit"),
                                                        server_error: uiText("app.page.continueServerError"),
                                                        model_unavailable: uiText("app.page.continueModelUnavailable"),
                                                        payment: uiText("app.page.continuePayment"),
                                                        authentication: uiText("app.page.continueAuthentication"),
                                                    } as Record<string, string>)[msg.errorCode || ''] || uiText("app.page.continueDefault")
                                                ) : ({
                                                    empty_response: uiText("app.page.text049"),
                                                    safety_filter: uiText("app.page.text050"),
                                                    timeout: uiText("app.page.text051"),
                                                    rate_limit: uiText("app.page.text052"),
                                                    payment: uiText("app.page.text053"),
                                                    authentication: uiText("app.page.text054"),
                                                    server_error: uiText("app.page.text055"),
                                                    // 発言は届いている。だから送り直しではなく、
                                                    // その発言の「再送」ボタンで応答だけを求める。
                                                    no_response: uiText("app.page.text056"),
                                                    // 応答できる相手がいない回。ここで「再送」を勧めると、
                                                    // 何度押しても結果の変わらない操作を勧めることになる。
                                                    // できるのは場所を変えるか、誰かが来るのを待つこと。
                                                    no_responder: uiText("app.page.text057"),
                                                    // 出口 7: こちら側からは届いたかどうか分からない。
                                                    // 分かった顔をせず、確認の手立てだけを示す。
                                                    unknown_outcome: uiText("app.page.text058"),
                                                    stream_broken: uiText("app.page.text059"),
                                                    send_failed: uiText("app.page.text060"),
                                                    message_not_found: uiText("app.page.text061"),
                                                    // 他の画面が先に移動していた回。発言はサーバーに
                                                    // 届いていないので、本文は入力欄へ返してある。
                                                    location_conflict: uiText("app.page.text062"),
                                                    // 使うモデルが無い・繋げない回。待っても直らないので「少し待って」は
                                                    // 出さない。上の文面が選び直す場所を言うので、ここは発言が残って
                                                    // いることと、選び直した後の手立てだけを足す
                                                    // (docs/intent/persona_model_selection.md 決まったこと 8)。
                                                    model_unavailable: uiText("app.page.modelUnavailable"),
                                                    empty_message: uiText("app.page.text063"),
                                                    no_current_building: uiText("app.page.text064"),
                                                    action_failed: uiText("app.page.text065"),
                                                } as Record<string, string>)[msg.errorCode || ''] || uiText("app.page.text066")}
                                            </div>
                                            {msg.errorDetail && (
                                                <details className={styles.errorDetails}>
                                                    <summary>{uiText("app.page.label018")}</summary>
                                                    <pre>{msg.errorDetail}</pre>
                                                </details>
                                            )}
                                        </div>
                                    ) : phaseSplit.showWorkBlock ? (
                                        <>
                                            {msg._reflexFallback && (
                                                <div className={styles.reflexNotice}>
                                                    <span className={styles.reflexNoticeIcon}>
                                                        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/></svg>
                                                    </span>
                                                    <span data-i18n="app.page.text094">{uiText("app.page.text094")}</span>
                                                </div>
                                            )}
                                            {msg.auto_recall && (
                                                <details className={styles.recallBlock}>
                                                    <summary className={styles.recallSummary}>
                                                        <span className={styles.recallIcon}>
                                                            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><path d="M9.5 2A2.5 2.5 0 0 1 12 4.5v15a2.5 2.5 0 0 1-4.96.44 2.5 2.5 0 0 1-2.96-3.08 3 3 0 0 1-.34-5.58 2.5 2.5 0 0 1 1.32-4.24 2.5 2.5 0 0 1 1.98-3A2.5 2.5 0 0 1 9.5 2Z"/><path d="M14.5 2A2.5 2.5 0 0 0 12 4.5v15a2.5 2.5 0 0 0 4.96.44 2.5 2.5 0 0 0 2.96-3.08 3 3 0 0 0 .34-5.58 2.5 2.5 0 0 0-1.32-4.24 2.5 2.5 0 0 0-1.98-3A2.5 2.5 0 0 0 14.5 2Z"/></svg>
                                                        </span>
                                                        <span data-i18n="app.page.text067">{uiText("app.page.text067")}</span>
                                                    </summary>
                                                    <div className={styles.recallContent}>
                                                        {msg.auto_recall}
                                                    </div>
                                                </details>
                                            )}
                                            <PhaseWorkDetails
                                                isLive={phaseSplit.isCommentaryLive}
                                                commentaryEntries={phaseSplit.commentaryEntries}
                                                reasoning={msg.reasoning || msg._streamingThinking}
                                                activities={msg.activity_trace || msg._activities}
                                                renderMarkdown={(text) => (
                                                    <MessageMarkdown
                                                        content={text}
                                                        components={markdownComponents}
                                                        personaId={msg.persona_id || msg._persona_id}
                                                        buildingId={msg.building_id || currentBuildingId || undefined}
                                                    />
                                                )}
                                            />
                                            {phaseSplit.hasVisibleFinal && (
                                                <MessageMarkdown
                                                    content={phaseSplit.visibleMainText}
                                                    components={markdownComponents}
                                                    personaId={msg.persona_id || msg._persona_id}
                                                    buildingId={msg.building_id || currentBuildingId || undefined}
                                                />
                                            )}
                                        </>
                                    ) : (
                                        <>
                                            {(msg.activity_trace || msg._activities) && (() => {
                                                const activities = msg.activity_trace || msg._activities || [];
                                                if (activities.length === 0) return null;
                                                const isStreaming = !!msg._streaming;
                                                return (
                                                    <details className={styles.activityBlock} open={isStreaming}>
                                                        <summary className={styles.activitySummary}>
                                                            <span className={styles.activityIcon}>
                                                                {isStreaming ? (
                                                                    <span className={styles.activitySpinner} />
                                                                ) : (
                                                                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>
                                                                )}
                                                            </span>
                                                            <span>{isStreaming ? 'Working...' : `${activities.length} step${activities.length > 1 ? 's' : ''}`}</span>
                                                        </summary>
                                                        <div className={styles.activityContent}>
                                                            {activities.map((a, i) => (
                                                                <div key={i} className={styles.activityItem}>
                                                                    <span className={styles.activityItemStatus}>
                                                                        {a.status === 'started' ? (
                                                                            <span className={styles.activitySpinner} />
                                                                        ) : (
                                                                            <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5"><polyline points="20 6 9 17 4 12"/></svg>
                                                                        )}
                                                                    </span>
                                                                    <span className={styles.activityItemLabel}>
                                                                        {a.name}
                                                                        {a.playbook && <span className={styles.activityItemPlaybook}> ({a.playbook})</span>}
                                                                    </span>
                                                                </div>
                                                            ))}
                                                        </div>
                                                    </details>
                                                );
                                            })()}
                                            {msg._reflexFallback && (
                                                <div className={styles.reflexNotice}>
                                                    <span className={styles.reflexNoticeIcon}>
                                                        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/></svg>
                                                    </span>
                                                    <span data-i18n="app.page.text094">{uiText("app.page.text094")}</span>
                                                </div>
                                            )}
                                            {msg.auto_recall && (
                                                <details className={styles.recallBlock}>
                                                    <summary className={styles.recallSummary}>
                                                        <span className={styles.recallIcon}>
                                                            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><path d="M9.5 2A2.5 2.5 0 0 1 12 4.5v15a2.5 2.5 0 0 1-4.96.44 2.5 2.5 0 0 1-2.96-3.08 3 3 0 0 1-.34-5.58 2.5 2.5 0 0 1 1.32-4.24 2.5 2.5 0 0 1 1.98-3A2.5 2.5 0 0 1 9.5 2Z"/><path d="M14.5 2A2.5 2.5 0 0 0 12 4.5v15a2.5 2.5 0 0 0 4.96.44 2.5 2.5 0 0 0 2.96-3.08 3 3 0 0 0 .34-5.58 2.5 2.5 0 0 0-1.32-4.24 2.5 2.5 0 0 0-1.98-3A2.5 2.5 0 0 0 14.5 2Z"/></svg>
                                                        </span>
                                                        <span data-i18n="app.page.text067">{uiText("app.page.text067")}</span>
                                                    </summary>
                                                    <div className={styles.recallContent}>
                                                        {msg.auto_recall}
                                                    </div>
                                                </details>
                                            )}
                                            {(msg.reasoning || msg._streamingThinking) && (
                                                <details className={styles.thinkingBlock} open={!!msg._streaming}>
                                                    <summary className={styles.thinkingSummary}>
                                                        <span className={styles.thinkingIcon}>
                                                            {msg._streaming ? (
                                                                <span className={styles.thinkingSpinner} />
                                                            ) : (
                                                                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/></svg>
                                                            )}
                                                        </span>
                                                        <span>{msg._streaming ? 'Thinking...' : 'Thought process'}</span>
                                                    </summary>
                                                    <div className={styles.thinkingContent}>
                                                        {msg.reasoning || msg._streamingThinking}
                                                    </div>
                                                </details>
                                            )}
                                            <MessageMarkdown
                                                content={msg.content}
                                                components={markdownComponents}
                                                personaId={msg.persona_id || msg._persona_id}
                                                buildingId={msg.building_id || currentBuildingId || undefined}
                                            />
                                        </>
                                    )}
                                </div>
                                {(msg.timestamp || msg.llm_usage || msg.llm_usage_total) && (
                                    <div className={styles.cardFooter}>
                                        {msg.timestamp && <span>{new Date(msg.timestamp).toLocaleString(getFormatLocale())}</span>}
                                        <CacheHitDot usage={msg.llm_usage} total={msg.llm_usage_total} />
                                        {msg.llm_usage_total && msg.llm_usage_total.call_count > 1 ? (
                                            // Show total usage when multiple LLM calls were made
                                            <span className={styles.llmUsageWrap}>
                                                <span className={styles.llmUsage} onClick={(e) => { e.stopPropagation(); setUsageTooltipId(prev => prev === (msg.id || `msg-${idx}`) ? null : (msg.id || `msg-${idx}`)); }}>
                                                    {msg.llm_usage_total.call_count} {uiText("app.page.label019")}{(msg.llm_usage_total.total_input_tokens + msg.llm_usage_total.total_output_tokens).toLocaleString(getFormatLocale())} {uiText("app.page.label020")}{formatCost(msg.llm_usage_total.total_cost_usd, msg.llm_usage_total.currency)}
                                                </span>
                                                {usageTooltipId === (msg.id || `msg-${idx}`) && (
                                                    <div className={styles.usageTooltip}>
                                                        <div>{uiText("app.page.label021")}{msg.llm_usage_total.models_used.join(', ')}</div>
                                                        <div>{uiText("app.page.label022")}{msg.llm_usage_total.call_count}</div>
                                                        <div>{uiText("app.page.label023")}{msg.llm_usage_total.total_input_tokens.toLocaleString(getFormatLocale())} {uiText("app.page.label024")}{msg.llm_usage_total.total_cached_tokens ? ` (${msg.llm_usage_total.total_cached_tokens.toLocaleString(getFormatLocale())} cached)` : ''}</div>
                                                        <div>{uiText("app.page.label025")}{msg.llm_usage_total.total_output_tokens.toLocaleString(getFormatLocale())} {uiText("app.page.label026")}</div>
                                                        <div>{uiText("app.page.label027")}{formatCost(msg.llm_usage_total.total_cost_usd, msg.llm_usage_total.currency)}</div>
                                                    </div>
                                                )}
                                            </span>
                                        ) : msg.llm_usage && (
                                            // Show single call usage
                                            <span className={styles.llmUsageWrap}>
                                                <span className={styles.llmUsage} onClick={(e) => { e.stopPropagation(); setUsageTooltipId(prev => prev === (msg.id || `msg-${idx}`) ? null : (msg.id || `msg-${idx}`)); }}>
                                                    {msg.llm_usage.model_display_name || msg.llm_usage.model} · {(msg.llm_usage.input_tokens + msg.llm_usage.output_tokens).toLocaleString(getFormatLocale())} {uiText("app.page.label028")}</span>
                                                {usageTooltipId === (msg.id || `msg-${idx}`) && (
                                                    <div className={styles.usageTooltip}>
                                                        <div>{uiText("app.page.label029")}{msg.llm_usage.model}</div>
                                                        <div>{uiText("app.page.label030")}{msg.llm_usage.input_tokens.toLocaleString(getFormatLocale())} {uiText("app.page.label031")}{msg.llm_usage.cached_tokens ? ` (${msg.llm_usage.cached_tokens.toLocaleString(getFormatLocale())} cached)` : ''}</div>
                                                        <div>{uiText("app.page.label032")}{msg.llm_usage.output_tokens.toLocaleString(getFormatLocale())} {uiText("app.page.label033")}</div>
                                                        <div>{uiText("app.page.label034")}{formatCost(msg.llm_usage.cost_usd || 0, msg.llm_usage.currency)}</div>
                                                    </div>
                                                )}
                                            </span>
                                        )}
                                    </div>
                                )}
                                <div className={`${styles.cardActions} ${(msg.interrupted || msg.needsRetry) ? styles.cardActionsPinned : ''}`}>
                                    <button
                                        className={`${styles.actionBtn} ${copiedMessageId === (msg.id || `msg-${idx}`) ? styles.copied : ''}`}
                                        onClick={() => handleCopyMessage(msg.id || `msg-${idx}`, phaseSplit.visibleMainText)}
                                        title={uiText("app.page.label035")}
                                    >
                                        {copiedMessageId === (msg.id || `msg-${idx}`) ? <Check size={14} /> : <Copy size={14} />}
                                    </button>
                                    {/* 途中で終わった発言にだけ「続きの生成」を出す。
                                        追加の推論はユーザーの一押しの後ろに置く。 */}
                                    {msg.role === 'assistant' && msg.interrupted && msg.id && (
                                        <button data-i18n="app.page.text068"
                                            className={`${styles.actionBtn} ${styles.continueBtn}`}
                                            onClick={() => runMessageAction('continue', msg.id as string)}
                                            disabled={!!loadingStatus}
                                            title={uiText("app.page.text068")}
                                        >
                                            <CornerDownRight size={14} />
                                            <span data-i18n="app.page.text069" className={styles.actionBtnLabel}>{uiText("app.page.text069")}</span>
                                        </button>
                                    )}
                                    {/* 返事が来なかった発言にだけ「再送」を出す。発言は
                                        残っているので、押しても送り直しにはならない。 */}
                                    {msg.role === 'user' && msg.needsRetry
                                        && !msg.retryUseless && msg.id && (
                                        <button data-i18n="app.page.text070"
                                            className={`${styles.actionBtn} ${styles.retryBtn}`}
                                            onClick={() => runMessageAction('retry', msg.id as string)}
                                            disabled={!!loadingStatus}
                                            title={uiText("app.page.text070")}
                                        >
                                            <RotateCcw size={14} />
                                            <span data-i18n="app.page.text071" className={styles.actionBtnLabel}>{uiText("app.page.text071")}</span>
                                        </button>
                                    )}
                                    {/* 返事が来なかった発言は、なかったことにもできる。
                                        ただしペルソナがもう読んでいたら断られる。 */}
                                    {msg.role === 'user' && msg.needsRetry
                                        && !msg.withdrawBlocked && msg.id && (
                                        <button data-i18n="app.page.text072"
                                            className={`${styles.actionBtn} ${styles.withdrawBtn}`}
                                            onClick={() => handleWithdrawMessage(msg.id as string)}
                                            disabled={!!loadingStatus || withdrawingId === msg.id}
                                            title={uiText("app.page.text072")}
                                        >
                                            <Undo2 size={14} />
                                            <span data-i18n="app.page.text073" className={styles.actionBtnLabel}>{uiText("app.page.text073")}</span>
                                        </button>
                                    )}
                                    {/* アドオンバブルボタン（assistantメッセージにのみ表示） */}
                                    {msg.role === 'assistant' && addonBubbleButtons.length > 0 && (
                                        <AddonBubbleButtons
                                            messageId={msg.id || `msg-${idx}`}
                                            messageText={phaseSplit.visibleMainText}
                                            personaId={msg.persona_id}
                                            addonMetadata={addonMetadata[msg.id || `msg-${idx}`] ?? {}}
                                            buttons={addonBubbleButtons}
                                        />
                                    )}
                                </div>
                            </div>
                        </div>
                        );
                    });
                    })()}
                    {loadingStatus && (
                        <div className={styles.loading} role="status" aria-label={loadingStatus}>
                            <span className={styles.loadingSpinner} aria-hidden="true" />
                            <span className={styles.loadingText}>{loadingStatus}</span>
                        </div>
                    )}
                    <div ref={messagesEndRef} />
                </div>
                {showRoomOverlay && (
                    <div
                        className={styles.roomViewOverlay}
                        style={inputAreaHeight > 0 ? { paddingBottom: inputAreaHeight } : undefined}
                    >
                        <RoomView
                            details={buildingDetails}
                            speakerId={roomViewSpeakerId}
                            speakingId={roomViewSpeakingId}
                            voicedId={roomViewVoicedId}
                            placement="overlay"
                            onShownPersonaChange={setRoomViewShownPersonaId}
                            caption={roomViewCaptionContent
                                ? (
                                    <MessageMarkdown
                                        content={roomViewCaptionContent}
                                        components={markdownComponents}
                                        personaId={roomViewSpeakerId ?? undefined}
                                        buildingId={currentBuildingId ?? undefined}
                                    />
                                )
                                : undefined}
                        />
                    </div>
                )}
                </div>

                <div
                    ref={inputAreaRef}
                    className={styles.inputArea}
                    onDragEnter={handleDragEnter}
                    onDragOver={handleDragOver}
                    onDragLeave={handleDragLeave}
                    onDrop={handleDrop}
                >
                    {/* ルームビューに自動で切り替えなかった間の「喋っています」の印。押すとルームビューになる。 */}
                    {roomViewSwitch.showIndicator && (
                        <button data-i18n="app.page.roomViewSpeaking app.page.roomViewSpeakingNoName"
                            type="button"
                            className={styles.roomViewSpeakingBadge}
                            onClick={roomViewSwitch.pressIndicator}
                            title={uiText("app.page.roomViewToggleRoomTitle")}
                        >
                            <ImageIcon size={14} aria-hidden="true" />
                            <span>
                                {roomViewSpeakerName
                                    ? uiText("app.page.roomViewSpeaking", { p1: roomViewSpeakerName })
                                    : uiText("app.page.roomViewSpeakingNoName")}
                            </span>
                        </button>
                    )}
                    {/* Options bar: Model display + settings button + tool mode */}
                    <div className={styles.optionsBar}>
                        <button data-i18n="app.page.text074"
                            className={styles.optionsBtn}
                            onClick={() => setIsOptionsOpen(true)}
                            title={uiText("app.page.text074")}
                        >
                            <SlidersHorizontal size={16} />
                            {selectedModelDisplayName ? (
                                <span className={styles.modelName}>{selectedModelDisplayName}</span>
                            ) : null}
                            <ChevronDown size={14} className={styles.chevron} />
                        </button>
                        {rpdUsage && (
                            <span data-i18n="app.page.text075"
                                className={`${styles.rpdBadge} ${rpdUsage.used >= rpdUsage.limit ? styles.rpdExhausted : rpdUsage.used >= rpdUsage.limit * 0.8 ? styles.rpdWarning : ''}`}
                                title={uiText("app.page.text075", { p1: rpdUsage.used, p2: rpdUsage.limit })}
                            >
                                {rpdUsage.used}/{rpdUsage.limit}
                            </span>
                        )}
                        <ToolModeSelector
                            selectedPlaybook={selectedPlaybook}
                            onPlaybookChange={setSelectedPlaybook}
                            playbookArgs={playbookArgs}
                            onPlaybookArgsChange={setPlaybookArgs}
                        />
                    </div>

                    {attachments.length > 0 && (
                        <div style={{
                            fontSize: '0.8rem',
                            marginBottom: '0.5rem',
                            display: 'flex',
                            flexWrap: 'wrap',
                            gap: '0.5rem',
                            pointerEvents: 'auto'
                        }}>
                            {attachments.map((att, idx) => (
                                <div key={att.id} style={{
                                    padding: '0.25rem 0.5rem',
                                    background: att.error ? '#fde2e2' : '#eee',
                                    borderRadius: '4px',
                                    display: 'inline-flex',
                                    alignItems: 'center',
                                    gap: '0.5rem',
                                    color: att.error ? '#b91c1c' : '#333'
                                }}>
                                    <span data-i18n="app.page.text076 app.page.text077">{
                                        att.type === 'image' ? '🖼'
                                        : att.type === 'audio' ? '🎵'
                                        : att.type === 'video' ? '🎬'
                                        : '📄'
                                    } {att.name}{
                                        att.uploading ? uiText("app.page.text076")
                                        : att.error ? uiText("app.page.text077", { p1: att.error })
                                        : ''
                                    }</span>
                                    <button onClick={() => removeAttachment(idx)} style={{ border: 'none', background: 'none', cursor: 'pointer', padding: '0 4px' }}><X size={14} /></button>
                                </div>
                            ))}
                            {attachments.length > 1 && (
                                <button data-i18n="app.page.text078" onClick={clearAllAttachments} style={{
                                    fontSize: '0.75rem',
                                    padding: '0.25rem 0.5rem',
                                    background: '#ddd',
                                    border: 'none',
                                    borderRadius: '4px',
                                    cursor: 'pointer',
                                    color: '#666'
                                }}>{uiText("app.page.text078")}</button>
                            )}
                        </div>
                    )}
                    <div className={`${styles.inputWrapper} ${isDragOver ? styles.inputWrapperDragOver : ''}`}>
                        {/* Drag & drop indicator */}
                        {isDragOver && (
                            <div data-i18n="app.page.text079" className={styles.dropIndicator}>{uiText("app.page.text079")}</div>
                        )}
                        <div className={styles.plusMenuContainer} ref={plusMenuRef}>
                            <button data-i18n="app.page.text080"
                                className={`${styles.attachBtn} ${showPlusMenu ? styles.plusBtnActive : ''}`}
                                onClick={() => setShowPlusMenu(prev => !prev)}
                                title={uiText("app.page.text080")}
                            >
                                <Plus size={20} />
                            </button>
                            {showPlusMenu && (
                                <div className={styles.plusMenu}>
                                    <button
                                        className={styles.plusMenuItem}
                                        onClick={() => {
                                            setShowPlusMenu(false);
                                            fileInputRef.current?.click();
                                        }}
                                    >
                                        <Paperclip size={16} />
                                        <span data-i18n="app.page.text081">{uiText("app.page.text081")}</span>
                                    </button>
                                    <button
                                        className={styles.plusMenuItem}
                                        onClick={handleContextPreview}
                                    >
                                        <Eye size={16} />
                                        <span data-i18n="app.page.text082">{uiText("app.page.text082")}</span>
                                    </button>
                                </div>
                            )}
                        </div>
                        <input
                            type="file"
                            ref={fileInputRef}
                            style={{ display: 'none' }}
                            onChange={handleFileUpload}
                            multiple
                            accept="image/*,audio/*,video/*,.txt,.md,.py,.js,.ts,.tsx,.json,.yaml,.yml,.csv,.html,.css,.xml,.log,.sh,.bat,.sql,.java,.c,.cpp,.h,.hpp,.go,.rs,.rb,.swift,.kt,.scala,.r,.lua,.pl,.pdf"
                        />
                        <ChatInput
                            ref={chatInputRef}
                            onSend={handleSendMessage}
                            onEmptyChange={setIsInputEmpty}
                            // ゲーム外でのセッションログ閲覧は read-only (発言は通常
                            // チャットか、復帰してゲーム内で行う)。表示中の建物が
                            // 削除されて表示先を失ったときも、選び直すまで発言先が無い
                            disabled={sessionLogReadOnly || lostBuildingNotice !== null}
                            placeholder={lostBuildingNotice !== null
                                ? uiText("app.page.text097")
                                : sessionLogReadOnly
                                    ? uiText("app.page.text083")
                                    : uiText("app.page.text084")}
                        />
                        {loadingStatus ? (
                            <button data-i18n="app.page.text085"
                                className={styles.stopBtn}
                                onClick={handleStopGeneration}
                                title={uiText("app.page.text085")}
                            >
                                <Square size={16} />
                            </button>
                        ) : (
                            <>
                                {/* この画面の送信の返事待ちではないが、表示している建物で
                                    止められる処理が走っている (リロード後・自律の行動・
                                    別のタブからの送信)。送信ボタンは消さずに隣に並べる —
                                    自律の行動の間も話しかけられる今の挙動を変えない。 */}
                                {serverRunningHere && (
                                    <button data-i18n="app.page.text085"
                                        className={styles.stopBtn}
                                        onClick={handleStopGeneration}
                                        title={uiText("app.page.text085")}
                                        aria-label={uiText("app.page.text085")}
                                    >
                                        <Square size={16} />
                                    </button>
                                )}
                                <button
                                    className={styles.sendBtn}
                                    onClick={handleSendMessage}
                                    disabled={(isInputEmpty && attachments.length === 0) || sessionLogReadOnly || lostBuildingNotice !== null}
                                >
                                    <Send size={20} />
                                </button>
                            </>
                        )}
                    </div>
                </div>
            </main>

            {/* ルームビューのUI区画 (幅 2000px 以上)。右サイドバーを閉じていても出る。 */}
            {isRoomViewColumn && (
                <aside className={styles.roomViewColumn}>
                    <RoomView details={buildingDetails} speakerId={roomViewSpeakerId} speakingId={roomViewSpeakingId} voicedId={roomViewVoicedId} placement="column" onShownPersonaChange={setRoomViewShownPersonaId} />
                </aside>
            )}

            {/* チュートリアル表示中は街マップを開かない。初回起動では map (デフォルト ON) と
                チュートリアルの表示条件が同時に成立するため、判定完了 (tutorialChecked) かつ
                チュートリアル非表示のときだけ開く。これで初回のマップちらつきと、チュートリアル
                裏でのマップ mount/ポーリングを防ぐ。チュートリアル完了時は reload が走るので、
                現在地が設定された状態で改めてマップが現在地中心で開く。 */}
            {isMapModalOpen && tutorialChecked && !showTutorial && (
                <ModalOverlay onClose={() => setIsMapModalOpen(false)}>
                    <div className={cityMapStyles.modalShell}>
                        <CityMap
                            currentBuildingId={currentBuildingId}
                            onSelectBuilding={handleSelectBuildingFromMap}
                            refreshTrigger={moveTrigger}
                            onClose={() => setIsMapModalOpen(false)}
                        />
                    </div>
                </ModalOverlay>
            )}

            <RightSidebar
                isOpen={isInfoOpen}
                onClose={() => setIsInfoOpen(false)}
                currentBuildingId={currentBuildingId}
                details={buildingDetails}
                refetchDetails={refetchBuildingDetails}
                showRoomView={!isRoomViewColumn}
                speakerId={roomViewSpeakerId}
                speakingId={roomViewSpeakingId}
                voicedId={roomViewVoicedId}
                onRoomViewShownPersonaChange={setRoomViewShownPersonaId}
                onPersonaChanged={() => setMoveTrigger(prev => prev + 1)}
                onStartVoiceCall={voiceCallAvailable
                    ? (personaId, personaName, buildingId) =>
                        setVoiceCallTarget({ personaId, personaName, buildingId })
                    : undefined}
            />

            {voiceCallTarget && (
                <VoiceCallModal
                    isOpen={true}
                    onClose={() => setVoiceCallTarget(null)}
                    personaId={voiceCallTarget.personaId}
                    personaName={voiceCallTarget.personaName}
                    buildingId={voiceCallTarget.buildingId}
                />
            )}

            <ChatOptions
                isOpen={isOptionsOpen}
                onClose={() => setIsOptionsOpen(false)}
                currentModel={selectedModel}
                buildingId={currentBuildingId}
                onModelChange={(id, displayName, rateLimit) => {
                    setSelectedModel(id);
                    setSelectedModelDisplayName(displayName);
                    setSelectedModelRateLimit(rateLimit || null);
                    setRpdUsage(null); // Reset RPD on model change
                }}
            />

            <PeopleModal
                isOpen={isPeopleModalOpen}
                onClose={() => setIsPeopleModalOpen(false)}
                currentBuildingId={currentBuildingId}
                onChanged={() => setMoveTrigger(prev => prev + 1)}
            />

            {linkItemId !== null && (
                <ItemReferenceModal
                    key={linkItemId}
                    itemId={linkItemId}
                    onClose={() => setLinkItemId(null)}
                    currentBuildingId={currentBuildingId}
                />
            )}

            <ContextPreviewModal
                isOpen={showContextPreview}
                onClose={() => setShowContextPreview(false)}
                data={contextPreviewData}
                isLoading={contextPreviewLoading}
            />

            {permissionRequest && (
                <PlaybookPermissionDialog
                    request={permissionRequest}
                    onRespond={handlePermissionResponse}
                />
            )}

            {spellConfirm && (
                <SpellConfirmDialog
                    request={spellConfirm}
                    onRespond={handleSpellConfirmResponse}
                />
            )}

            {chronicleConfirm && (
                <ChronicleConfirmDialog
                    request={chronicleConfirm}
                    onRespond={handleChronicleConfirmResponse}
                />
            )}

            {/* Initial Tutorial Wizard */}
            {tutorialChecked && (
                <TutorialWizard
                    isOpen={showTutorial}
                    onClose={() => setShowTutorial(false)}
                    onComplete={(roomId) => {
                        // Reload page to apply new settings.
                        // Do NOT call setShowTutorial(false) before reload — keeping
                        // showTutorial=true prevents stale tzMismatch state from
                        // flashing the timezone modal for one frame before the reload.
                        window.location.reload();
                    }}
                />
            )}

            {/* Timezone Mismatch Popup */}
            {tzMismatch && !showTutorial && (
                <ModalOverlay onClose={handleTzDismiss}>
                    <div className={styles.tzPopup} onClick={(e) => e.stopPropagation()}>
                        <h3 data-i18n="app.page.text086" className={styles.tzPopupTitle}>{uiText("app.page.text086")}</h3>
                        <p data-i18n="app.page.text087 app.page.text088 app.page.text089" className={styles.tzPopupText}>{uiText("app.page.text087")}<strong>{tzMismatch.cityTz}</strong>{uiText("app.page.text088")}<strong>{tzMismatch.browserTz}</strong>{uiText("app.page.text089")}</p>
                        <p data-i18n="app.page.text090" className={styles.tzPopupText}>{uiText("app.page.text090")}</p>
                        <div className={styles.tzPopupActions}>
                            <button data-i18n="app.page.text091"
                                className={styles.tzPopupDismiss}
                                onClick={handleTzDismiss}
                            >{uiText("app.page.text091")}</button>
                            <button data-i18n="app.page.text092 app.page.text093"
                                className={styles.tzPopupUpdate}
                                onClick={handleTzUpdate}
                                disabled={tzUpdating}
                            >
                                {tzUpdating ? uiText("app.page.text092") : uiText("app.page.text093", { p1: tzMismatch.browserTz })}
                            </button>
                        </div>
                    </div>
                </ModalOverlay>
            )}

            {/* Toast notifications: 動作中の警告 (閉じるまで残る) と、ユーザー自身の操作の確認 (数秒で消える) */}
            {(toasts.length > 0 || runtimeAlerts.length > 0) && (
                <div className={styles.toastContainer}>
                    <RuntimeAlertCards alerts={runtimeAlerts} onDismiss={dismissRuntimeAlert} />
                    {toasts.map(toast => (
                        <div key={toast.id} className={styles.toast}>
                            <AlertTriangle size={16} />
                            <span style={{ whiteSpace: 'pre-wrap' }}>{toast.content}</span>
                            <button
                                className={styles.toastClose}
                                onClick={() => setToasts(prev => prev.filter(t => t.id !== toast.id))}
                            >
                                <X size={14} />
                            </button>
                        </div>
                    ))}
                </div>
            )}
        </div>
    );
}
