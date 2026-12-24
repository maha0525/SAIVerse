import { t as uiText } from '@/i18n/core';
import { useLocale } from '@/i18n/useLocale';
import { useEffect, useReducer, useRef, useState, type ReactNode } from 'react';
import styles from './VrmAvatar.module.css';
import type { AvatarFramingMode, RoomStageView, VrmAvatarStatus } from '@/lib/vrmAvatarMath';
import type { RoomStageLease } from '@/lib/vrmAvatarEngine';

// ⚠ lib/vrmAvatarEngine (three と @pixiv/three-vrm を読むモジュール) は、型だけを
// import type で読み、実物は下の loadEngine の動的 import でだけ読む。この部品の枠が
// 画面に見えるまで loadEngine を呼ばないので、three はそれまで読み込まれない
// (docs/intent/screen_avatar.md 必ず守ること 9)。
type EngineModule = typeof import('@/lib/vrmAvatarEngine');
let enginePromise: Promise<EngineModule> | null = null;
function loadEngine(): Promise<EngineModule> {
    if (!enginePromise) {
        enginePromise = import('@/lib/vrmAvatarEngine').catch(err => {
            enginePromise = null;
            throw err;
        });
    }
    return enginePromise;
}

/** 利用者が閉じた失敗の知らせ (URL と理由の組)。狭い画面ではログに重ねるルームビューが
 * 喋るたびにマウントし直されるので、部品の中ではなくここに持ち、同じ知らせを出し直さない。 */
const dismissedFailures = new Set<string>();

const IDLE_VIEW: RoomStageView = {
    avatarShown: false, roomShown: false, avatar: { phase: 'idle' }, background: { phase: 'idle' },
};

interface VrmAvatarProps {
    /** VRM を返す API の URL (Occupant.avatar_vrm_url)。3D アバターを出さないときは null。 */
    avatarUrl: string | null;
    /** 3D 背景を返す API の URL (BuildingDetails.background_3d_url)。無ければ null。 */
    backgroundUrl: string | null;
    /** ペルソナの名前 (canvas の読み上げ用の名前)。 */
    name: string;
    /** 部屋の名前 (3D の部屋だけを描いているときの、canvas の読み上げ用の名前)。 */
    buildingName: string;
    framing: AvatarFramingMode;
    /** このペルソナがいま喋っているか。喋っている間だけ口を開け閉めする。 */
    speaking: boolean;
    /** このペルソナの声が鳴っているか。鳴っている間は、口の開きを声の音量に合わせる。 */
    voiced: boolean;
    /** 3D アバターが見えていない間 (VRM が無い・読み込み中・失敗・別の部品が canvas を持っている) に
     * 出す立ち絵。3D の部屋が見えていれば、その上に重なる。 */
    fallback: ReactNode;
    /** 3D アバターが見えている間に、canvas の上に重ねて出すもの (名前の札)。 */
    overlay?: ReactNode;
}

/** ルームビューの 3D アバターと 3D 背景 (docs/intent/screen_avatar.md 設計 3 と「3D 背景」)。
 * 読み込んだ物は lib/vrmAvatarEngine が一組だけ持ち、この部品はそれを借りて、
 * 自分の枠の中に canvas を置く。この部品の枠は、置かれた親 (ルームビューの枠) の全体を覆う。
 * 3D アバターが見えない間は fallback (立ち絵のカード) を出す。 */
export default function VrmAvatar({ avatarUrl, backgroundUrl, name, buildingName, framing, speaking, voiced, fallback, overlay }: VrmAvatarProps) {
    useLocale();
    const rootRef = useRef<HTMLDivElement>(null);
    const hostRef = useRef<HTMLDivElement>(null);
    const leaseRef = useRef<RoomStageLease | null>(null);
    // IntersectionObserver の無いブラウザでは、見えているものとして扱う。
    const [visible, setVisible] = useState(() => typeof IntersectionObserver === 'undefined');
    const [engine, setEngine] = useState<EngineModule | null>(null);
    const [engineError, setEngineError] = useState<string | null>(null);
    const [view, setView] = useState<RoomStageView>(IDLE_VIEW);
    const [, rerender] = useReducer((n: number) => n + 1, 0);

    // この部品の枠が画面に見えているか。右サイドバーが引っ込んでいる (display: none か
    // 画面の外へずらしてある) 間や、スクロールで枠が外に出ている間は見えていない。
    useEffect(() => {
        const el = rootRef.current;
        if (!el || typeof IntersectionObserver === 'undefined') return;
        const observer = new IntersectionObserver(entries => {
            const last = entries[entries.length - 1];
            if (last) setVisible(last.isIntersecting);
        });
        observer.observe(el);
        return () => observer.disconnect();
    }, []);

    // 初めて見えたときに、3D のライブラリを読み込む。
    useEffect(() => {
        if (!visible || engine || engineError !== null) return;
        let cancelled = false;
        loadEngine().then(
            mod => { if (!cancelled) setEngine(mod); },
            err => { if (!cancelled) setEngineError(err instanceof Error ? err.message : ''); },
        );
        return () => { cancelled = true; };
    }, [visible, engine, engineError]);

    // canvas を借りる。URL が替わっても借り直さず、下の update で知らせる (部屋やペルソナが
    // 替わったときに、替わっていないほうを読み直さないため)。
    useEffect(() => {
        if (!engine) return;
        const lease = engine.borrowRoomStage(setView);
        leaseRef.current = lease;
        return () => {
            lease.release();
            if (leaseRef.current === lease) leaseRef.current = null;
        };
    }, [engine]);

    // この部品の様子を知らせる (借りた直後にも一度知らせる — 上の effect の後に走る)。
    useEffect(() => {
        leaseRef.current?.update({ avatarUrl, backgroundUrl, host: hostRef.current, visible, framing, speaking, voiced });
    }, [engine, avatarUrl, backgroundUrl, visible, framing, speaking, voiced]);

    const engineFailure: VrmAvatarStatus | null = engineError !== null
        ? { phase: 'failed', reason: 'engine', detail: engineError || undefined }
        : null;
    const avatarStatus = (avatarUrl && engineFailure) || view.avatar;
    const backgroundStatus = (backgroundUrl && engineFailure) || view.background;
    // WebGL やライブラリの失敗は、VRM と 3D 背景のどちらにも同じ理由で起きるので、一度だけ知らせる。
    const sameFailure = avatarStatus.phase === 'failed' && backgroundStatus.phase === 'failed'
        && (avatarStatus.reason === 'engine' || avatarStatus.reason === 'webgl');
    const avatarShown = !engineFailure && view.avatarShown;
    const roomShown = !engineFailure && view.roomShown;
    const label = avatarShown
        ? uiText("components.RoomView.alt002", { p1: name })
        : uiText("components.RoomView.alt001", { p1: buildingName });
    const dismiss = (key: string) => {
        dismissedFailures.add(key);
        rerender();
    };

    return (
        <div ref={rootRef} className={styles.stage}>
            <div
                ref={hostRef}
                className={`${styles.canvasHost} ${avatarShown || roomShown ? styles.canvasShown : ''} ${avatarShown ? styles.canvasInteractive : ''}`}
                {...(avatarShown || roomShown ? { role: 'img', 'aria-label': label } : { 'aria-hidden': true })}
            />
            {avatarShown ? overlay : fallback}
            <div className={styles.messages}>
                <StageMessage kind="avatar" url={avatarUrl} status={avatarStatus} onDismiss={dismiss} />
                {!sameFailure && <StageMessage kind="background" url={backgroundUrl} status={backgroundStatus} onDismiss={dismiss} />}
            </div>
        </div>
    );
}

/** 読み込みの進み具合か、読み込めなかった理由。どちらでもなければ何も出さない。 */
function StageMessage({ kind, url, status, onDismiss }: {
    kind: 'avatar' | 'background';
    url: string | null;
    status: VrmAvatarStatus;
    onDismiss: (key: string) => void;
}) {
    useLocale();
    const isAvatar = kind === 'avatar';
    if (status.phase === 'loading') {
        const p1 = String(status.progress);
        return (
            <div className={styles.progress} role="status">
                {status.progress !== null
                    ? (isAvatar ? uiText("components.VrmAvatar.loadingPercent", { p1 }) : uiText("components.VrmAvatar.bgLoadingPercent", { p1 }))
                    : (isAvatar ? uiText("components.VrmAvatar.loading") : uiText("components.VrmAvatar.bgLoading"))}
            </div>
        );
    }
    if (status.phase !== 'failed') return null;
    const key = `${url}|${status.reason}`;
    if (dismissedFailures.has(key)) return null;
    const title = isAvatar ? uiText("components.VrmAvatar.failed") : uiText("components.VrmAvatar.bgFailed");
    const reason = isAvatar
        ? failureReasonText(status.reason, status.detail)
        : backgroundFailureReasonText(status.reason, status.detail);
    return (
        <button
            type="button"
            className={styles.notice}
            onClick={() => onDismiss(key)}
            title={uiText("components.VrmAvatar.dismiss")}
            aria-label={`${title} ${reason} ${uiText("components.VrmAvatar.dismiss")}`}
        >
            <span className={styles.noticeTitle}>{title}</span>
            <span className={styles.noticeReason}>{reason}</span>
            <span className={styles.noticeClose} aria-hidden="true">×</span>
        </button>
    );
}

type FailureReason = Extract<VrmAvatarStatus, { phase: 'failed' }>['reason'];

function backgroundFailureReasonText(reason: FailureReason, detail?: string): string {
    switch (reason) {
        case 'http':
            if (detail === '404') return uiText("components.VrmAvatar.bgReasonNotFound");
            return uiText("components.VrmAvatar.bgReasonHttp", { p1: detail ?? '' });
        case 'network': return uiText("components.VrmAvatar.bgReasonNetwork");
        case 'parse': return uiText("components.VrmAvatar.bgReasonParse");
        case 'contextLost': return uiText("components.VrmAvatar.bgReasonContextLost");
        default: return failureReasonText(reason, detail);
    }
}

function failureReasonText(reason: FailureReason, detail?: string): string {
    switch (reason) {
        case 'webgl': return uiText("components.VrmAvatar.reasonWebgl");
        case 'http':
            if (detail === '404') return uiText("components.VrmAvatar.reasonNotFound");
            return uiText("components.VrmAvatar.reasonHttp", { p1: detail ?? '' });
        case 'network': return uiText("components.VrmAvatar.reasonNetwork");
        case 'parse': return uiText("components.VrmAvatar.reasonParse");
        case 'notVrm': return uiText("components.VrmAvatar.reasonNotVrm");
        case 'contextLost': return uiText("components.VrmAvatar.reasonContextLost");
        case 'engine': return uiText("components.VrmAvatar.reasonEngine");
    }
}
