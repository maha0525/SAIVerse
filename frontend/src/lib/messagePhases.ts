/**
 * Pure presentation helpers for phase-separated assistant responses
 * (commentary / final_answer), RoomView captions, and same-Pulse Beat grouping.
 *
 * Kept framework-agnostic so Node CJS tests can import and verify every edge case
 * directly without a browser or backend (docs/intent/phase_response_ui_and_tts.md).
 */

export type MessagePhaseKind = 'commentary' | 'final_answer' | null;

export interface OutputPhaseEntry {
    phase: MessagePhaseKind;
    text: string;
}

export interface PhaseDisplaySplit {
    commentaryEntries: OutputPhaseEntry[];
    finalEntries: OutputPhaseEntry[];
    commentaryText: string;
    finalText: string;
    hasCommentary: boolean;
    hasVisibleFinal: boolean;
    /** True when the Codex-style Level 1 collapsible work container should be shown. */
    showWorkBlock: boolean;
    /** True while streaming commentary before any visible final_answer has arrived. */
    isCommentaryLive: boolean;
    /** Text shown in the main bubble body, Copy action, and Regenerate Audio action. */
    visibleMainText: string;
}

export interface PulseChainFlags {
    samePulseAsPrev: boolean;
    samePulseAsNext: boolean;
    inPulseChain: boolean;
}

export interface PhaseMessageLike {
    content?: string;
    output_phases?: OutputPhaseEntry[];
    _streamingPhases?: OutputPhaseEntry[];
    _streaming?: boolean;
}

export interface PulseChainMessageLike {
    role: string;
    isError?: boolean;
    isWarning?: boolean;
    isInfo?: boolean;
    persona_id?: string;
    _persona_id?: string;
    pulse_id?: string;
    _pulse_id?: string;
}

const IN_HEART_BLOCK_RE = /<in_heart>[\s\S]*?<\/in_heart>/gi;
const SPELL_COMPLETE_LINE_RE = /^[ \t]*\/(?:quick_)?spell\b[^\r\n]*$/i;
const IN_HEART_OPEN_TAG = '<in_heart>';

export function normalizePhaseKind(value: unknown): MessagePhaseKind {
    if (value === 'commentary' || value === 'final_answer') {
        return value;
    }
    return null;
}

export function coerceOutputPhases(value: unknown): OutputPhaseEntry[] | undefined {
    if (!Array.isArray(value)) return undefined;
    const cleaned: OutputPhaseEntry[] = [];
    for (const item of value) {
        if (!item || typeof item !== 'object') return undefined;
        const rec = item as Record<string, unknown>;
        if (typeof rec.text !== 'string') return undefined;
        if (!rec.text) continue;
        cleaned.push({
            phase: normalizePhaseKind(rec.phase),
            text: rec.text,
        });
    }
    return cleaned.length > 0 ? cleaned : undefined;
}

/**
 * Append a live streaming chunk to `_streamingPhases`.
 *
 * Backend emits `{"type": "phase", "phase": "final_answer"}` before the message
 * separator `"\n"`, so a whitespace-only separator chunk at the start of a new
 * `final_answer` entry is ignored rather than creating an empty `final_answer`.
 */
export function appendStreamingPhaseChunk(
    phases: OutputPhaseEntry[] | undefined,
    chunk: string,
    phase: MessagePhaseKind,
): OutputPhaseEntry[] {
    const next = phases ? phases.map((entry) => ({ ...entry })) : [];
    if (!chunk) return next;

    const last = next.length > 0 ? next[next.length - 1] : undefined;
    if (last && last.phase === phase) {
        last.text += chunk;
        return next;
    }

    if (phase === 'final_answer') {
        if (!chunk.trim()) {
            return next;
        }
        const trimmedStart = chunk.startsWith('\n') ? chunk.replace(/^\n+/, '') : chunk;
        if (!trimmedStart) return next;
        next.push({ phase, text: trimmedStart });
        return next;
    }

    next.push({ phase, text: chunk });
    return next;
}

function isIncompleteSpellPrefixLine(line: string): boolean {
    const trimmed = line.trimStart();
    if (!trimmed.startsWith('/')) return false;
    const lower = trimmed.toLowerCase();
    if (lower.startsWith('/spell') || lower.startsWith('/quick_spell')) {
        return true;
    }
    return '/spell'.startsWith(lower) || '/quick_spell'.startsWith(lower);
}

function stripUnclosedInHeartTail(text: string): string {
    const lower = text.toLowerCase();
    const openIdx = lower.indexOf(IN_HEART_OPEN_TAG);
    if (openIdx >= 0) {
        return text.slice(0, openIdx);
    }
    const ltIdx = text.lastIndexOf('<');
    if (ltIdx >= 0) {
        const tail = lower.slice(ltIdx);
        if (IN_HEART_OPEN_TAG.startsWith(tail)) {
            return text.slice(0, ltIdx);
        }
    }
    return text;
}

/**
 * Remove `<in_heart>` tags (including unclosed streaming tails) and raw `/spell`
 * invocation lines (including partial `/` streaming prefixes) to test whether a
 * `final_answer` already contains visible user-facing text.
 */
export function sanitizeVisiblePhaseText(text: string): string {
    if (!text) return '';
    const rawLines = text.split('\n');
    const keptLines: string[] = [];
    for (let i = 0; i < rawLines.length; i++) {
        const line = rawLines[i];
        const isLast = i === rawLines.length - 1;
        if (SPELL_COMPLETE_LINE_RE.test(line)) {
            continue;
        }
        if (isLast && isIncompleteSpellPrefixLine(line)) {
            continue;
        }
        keptLines.push(line);
    }
    const withoutSpells = keptLines.join('\n');
    const withoutClosedHeart = withoutSpells.replace(IN_HEART_BLOCK_RE, '');
    const withoutUnclosedHeart = stripUnclosedInHeartTail(withoutClosedHeart);
    return withoutUnclosedHeart.trim();
}

export function hasVisibleFinalAnswer(text: string): boolean {
    return sanitizeVisiblePhaseText(text).length > 0;
}

/**
 * Split a message's phase list into collapsible commentary + primary final_answer.
 *
 * Fail-closed guarantee: whenever `final_answer` is absent (after completion),
 * unlabeled entries exist alongside commentary, or `phases` is missing, falls back
 * to rendering `fallbackContent` directly so the main bubble body is never empty.
 */
export function splitDisplayPhases(
    phases: OutputPhaseEntry[] | undefined,
    fallbackContent: string,
    isStreaming: boolean,
): PhaseDisplaySplit {
    const emptyFallback: PhaseDisplaySplit = {
        commentaryEntries: [],
        finalEntries: [],
        commentaryText: '',
        finalText: '',
        hasCommentary: false,
        hasVisibleFinal: false,
        showWorkBlock: false,
        isCommentaryLive: false,
        visibleMainText: fallbackContent,
    };
    if (!phases || phases.length === 0) {
        return emptyFallback;
    }

    const commentaryEntries: OutputPhaseEntry[] = [];
    const finalEntries: OutputPhaseEntry[] = [];
    for (const entry of phases) {
        const text = entry.text.trim();
        if (!text) continue;
        if (entry.phase === 'commentary') {
            commentaryEntries.push({ phase: 'commentary', text });
        } else if (entry.phase === 'final_answer') {
            finalEntries.push({ phase: 'final_answer', text });
        } else {
            // Unlabeled phase entry present -> do not hide any part of the response.
            return emptyFallback;
        }
    }

    const commentaryText = commentaryEntries.map((e) => e.text).join('\n\n');
    const finalText = finalEntries.map((e) => e.text).join('\n\n');
    const hasCommentary = commentaryEntries.length > 0;
    const hasVisibleFinal = hasVisibleFinalAnswer(finalText);
    const isCommentaryLive = isStreaming && hasCommentary && !hasVisibleFinal;
    const showWorkBlock = hasCommentary && (hasVisibleFinal || isCommentaryLive);
    const visibleMainText = hasVisibleFinal ? finalText : fallbackContent;

    return {
        commentaryEntries,
        finalEntries,
        commentaryText,
        finalText,
        hasCommentary,
        hasVisibleFinal,
        showWorkBlock,
        isCommentaryLive,
        visibleMainText,
    };
}

/**
 * Select the RoomView caption text for a streaming, audio-playing, or lingering
 * post-audio message:
 *   - Once visible `final_answer` text exists, always show `final_answer` only.
 *   - While `commentary` is arriving before `final_answer`, show `commentary` immediately.
 *   - Otherwise fall back to `msg.content`.
 */
export function selectRoomViewCaptionText(
    msg: PhaseMessageLike | undefined,
): string | undefined {
    if (!msg) return undefined;
    const phases = msg._streaming
        ? (msg._streamingPhases ?? msg.output_phases)
        : (msg.output_phases ?? msg._streamingPhases);
    if (phases && phases.length > 0) {
        const split = splitDisplayPhases(phases, msg.content || '', !!msg._streaming);
        if (split.hasVisibleFinal) {
            return split.finalText;
        }
        if (split.hasCommentary) {
            return split.commentaryText;
        }
    }
    return msg.content || undefined;
}

function pulseSpeakerId(msg: PulseChainMessageLike | undefined): string | undefined {
    if (!msg) return undefined;
    if (msg.role !== 'assistant' || msg.isError || msg.isWarning || msg.isInfo) {
        return undefined;
    }
    return msg.persona_id || msg._persona_id || undefined;
}

function pulseIdOf(msg: PulseChainMessageLike | undefined): string | undefined {
    if (!msg) return undefined;
    const raw = msg.pulse_id || msg._pulse_id;
    return typeof raw === 'string' && raw.length > 0 ? raw : undefined;
}

function isSamePulsePair(
    a: PulseChainMessageLike | undefined,
    b: PulseChainMessageLike | undefined,
): boolean {
    const spA = pulseSpeakerId(a);
    const spB = pulseSpeakerId(b);
    if (!spA || spA !== spB) return false;
    const pA = pulseIdOf(a);
    const pB = pulseIdOf(b);
    return !!pA && pA === pB;
}

/**
 * Compute visual same-Pulse chaining flags over the **visible** message list
 * (i.e. after filtering out hidden movement notices).
 *
 * Independent utterances with different `pulse_id` or missing `pulse_id`
 * (legacy DB rows) are never linked.
 */
export function computePulseChainFlags<T extends PulseChainMessageLike>(
    visibleMessages: readonly T[],
): PulseChainFlags[] {
    return visibleMessages.map((msg, idx) => {
        const samePulseAsPrev =
            idx > 0 && isSamePulsePair(visibleMessages[idx - 1], msg);
        const samePulseAsNext =
            idx + 1 < visibleMessages.length &&
            isSamePulsePair(msg, visibleMessages[idx + 1]);
        return {
            samePulseAsPrev,
            samePulseAsNext,
            inPulseChain: samePulseAsPrev || samePulseAsNext,
        };
    });
}
