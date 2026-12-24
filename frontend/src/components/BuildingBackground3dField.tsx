import { apiFetch, decodeUIMessages } from '@/i18n/api';
import { getFormatLocale, t as uiText } from '@/i18n/core';
import { useLocale } from '@/i18n/useLocale';
import { useCallback, useEffect, useRef, useState } from 'react';
import { Loader2 } from 'lucide-react';
import styles from './BuildingBackground3dField.module.css';

interface Background3dInfo {
    filename: string;
    size_bytes: number;
    url: string;
}

type Busy = { kind: 'upload'; progress: number } | { kind: 'remove' } | { kind: 'capture' };

interface BuildingBackground3dFieldProps {
    buildingId: string;
    /** ルームビューに 3D 背景を出すか。切り替えは、設定画面の「保存」で反映する。 */
    enabled: boolean;
    onEnabledChange: (enabled: boolean) => void;
    /** ファイルを入れた・外したとき (その場で反映済み)。ルームビューを読み直すために使う。 */
    onFileChanged?: () => void;
    /** 3D の部屋を写した絵を受け取ったとき。設定画面の「保存」で、内装画像になる。 */
    onCaptured: (imageUrl: string) => void;
    /** 部屋を写している間は true。写し終わる前に保存すると、写した絵が入らないため。 */
    onCapturingChange: (capturing: boolean) => void;
}

function detailText(body: unknown): string | null {
    const detail = body && typeof body === 'object' ? (body as { detail?: unknown }).detail : null;
    return typeof detail === 'string' && detail ? detail : null;
}

function formatSize(bytes: number): string {
    const mb = bytes / (1024 * 1024);
    return `${mb.toLocaleString(getFormatLocale(), { maximumFractionDigits: 1 })} MB`;
}

/** 送った割合を知らせるために XMLHttpRequest を使う (fetch では送る側の進み具合が取れない)。 */
function postBackground(url: string, file: File, onProgress: (percent: number) => void): Promise<{ ok: boolean; status: number; body: unknown }> {
    return new Promise((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        xhr.open('POST', url);
        xhr.upload.onprogress = event => {
            if (event.lengthComputable && event.total > 0) onProgress(Math.floor((event.loaded / event.total) * 100));
        };
        xhr.onload = () => {
            let body: unknown = null;
            try { body = decodeUIMessages(JSON.parse(xhr.responseText)); } catch { body = null; }
            resolve({ ok: xhr.status >= 200 && xhr.status < 300, status: xhr.status, body });
        };
        xhr.onerror = () => reject(new TypeError('network'));
        const form = new FormData();
        form.append('file', file);
        xhr.send(form);
    });
}

/** captureRoomImage の失敗を、画面に出す文にする。理由の種類は lib/vrmAvatarEngine の LoadFailure が持つ。 */
function captureFailureText(err: unknown): string {
    const reason = err && typeof err === 'object' ? (err as { reason?: unknown }).reason : null;
    if (reason === 'network') return uiText("components.BuildingSettingsModal.bg3dNetworkError");
    if (reason === 'http') return uiText("components.VrmAvatar.bgReasonHttp", { p1: String((err as { detail?: unknown }).detail ?? '') });
    if (reason === 'webgl') return uiText("components.VrmAvatar.reasonWebgl");
    return uiText("components.VrmAvatar.bgReasonParse");
}

/** Building ごとの、終わっていない「入れる・外す」。設定画面を閉じて開き直しても続いているので、
 * 開き直した欄は、これが終わってから今のファイルを読む (古いファイルの名前を出さないため)。 */
const runningChanges = new Map<string, Promise<void>>();

/** Building の設定画面の「3D 背景」の欄 (docs/intent/screen_avatar.md「3D 背景」)。
 * 呼び出し側は key={buildingId} を付けて、Building ごとに作り直すこと。 */
export default function BuildingBackground3dField({ buildingId, enabled, onEnabledChange, onFileChanged, onCaptured, onCapturingChange }: BuildingBackground3dFieldProps) {
    useLocale();
    const api = `/api/world/buildings/${encodeURIComponent(buildingId)}/background-3d`;
    // undefined = まだ読めていない。読めるまでは、入れる・外すを押せない。
    const [file, setFile] = useState<Background3dInfo | null | undefined>(undefined);
    const [busy, setBusy] = useState<Busy | null>(null);
    const [error, setError] = useState<string | null>(null);
    const [captured, setCaptured] = useState(false);
    const inputRef = useRef<HTMLInputElement>(null);
    const mounted = useRef(true);

    useEffect(() => {
        mounted.current = true;
        return () => { mounted.current = false; };
    }, []);

    const capturing = busy?.kind === 'capture';
    useEffect(() => {
        if (!capturing) return;
        onCapturingChange(true);
        return () => onCapturingChange(false);
    }, [capturing, onCapturingChange]);

    const load = useCallback(async () => {
        try {
            await runningChanges.get(buildingId);
            const res = await apiFetch(`${api}/info`);
            const body = await res.json().catch(() => null);
            if (!mounted.current) return;
            if (res.ok) setFile(body?.file ?? null);
            else setError(detailText(body) ?? `HTTP ${res.status}`);
        } catch {
            if (mounted.current) setError(uiText("components.BuildingSettingsModal.bg3dNetworkError"));
        }
    }, [api, buildingId]);
    useEffect(() => { void load(); }, [load]);

    /** 一つの操作を行う。run は、失敗した理由を例外 (message) で返す。TypeError は通信の失敗。 */
    const operate = async (kind: Busy, run: () => Promise<void>, failed: (reason: string) => string) => {
        setBusy(kind);
        setError(null);
        setCaptured(false);
        try {
            await run();
        } catch (err) {
            console.error('[BuildingBackground3dField]', err);
            const reason = err instanceof Error && err.message && !(err instanceof TypeError)
                ? err.message
                : uiText("components.BuildingSettingsModal.bg3dNetworkError");
            if (mounted.current) setError(failed(reason));
        } finally {
            if (mounted.current) setBusy(null);
        }
    };

    /** 入れる・外すを、終わるまで runningChanges に載せて行う。 */
    const change = (work: Promise<void>) => {
        const running = work.finally(() => {
            if (runningChanges.get(buildingId) === running) runningChanges.delete(buildingId);
        });
        runningChanges.set(buildingId, running);
        return running;
    };

    const upload = (chosen: File) => change(operate({ kind: 'upload', progress: 0 }, async () => {
        const res = await postBackground(api, chosen, progress => {
            if (mounted.current) setBusy({ kind: 'upload', progress });
        });
        if (!res.ok) throw new Error(detailText(res.body) ?? `HTTP ${res.status}`);
        // 入れたファイルは、設定画面を閉じた後でもルームビューへ反映する。
        onFileChanged?.();
        if (mounted.current) setFile((res.body as { file: Background3dInfo }).file);
    }, p1 => uiText("components.BuildingSettingsModal.bg3dUploadFailed", { p1 })));

    const remove = async () => {
        if (!file || !confirm(uiText("components.BuildingSettingsModal.bg3dRemoveConfirm", { p1: file.filename }))) return;
        await change(operate({ kind: 'remove' }, async () => {
            const res = await apiFetch(api, { method: 'DELETE' });
            if (!res.ok) throw new Error(detailText(await res.json().catch(() => null)) ?? `HTTP ${res.status}`);
            onFileChanged?.();
            if (mounted.current) setFile(null);
        }, p1 => uiText("components.BuildingSettingsModal.bg3dRemoveFailed", { p1 })));
    };

    const capture = async () => {
        if (!file) return;
        await operate({ kind: 'capture' }, async () => {
            // three を読むのは、このボタンを押したとき (必ず守ること 9)。
            const { captureRoomImage } = await import('@/lib/vrmAvatarEngine');
            const blob = await captureRoomImage(file.url).catch(err => {
                console.error('[BuildingBackground3dField] capture', err);
                // 読み込みの中で出た例外の英語の文を、そのまま画面に出さない。
                throw new Error(captureFailureText(err));
            });
            const form = new FormData();
            form.append('file', blob, 'room.jpg');
            const res = await apiFetch('/api/media/upload', { method: 'POST', body: form });
            const body = await res.json().catch(() => null);
            if (!res.ok || typeof body?.url !== 'string') throw new Error(detailText(body) ?? `HTTP ${res.status}`);
            if (!mounted.current) return;
            onCaptured(body.url);
            setCaptured(true);
        }, p1 => uiText("components.BuildingSettingsModal.bg3dCaptureFailed", { p1 }));
    };

    const disabled = busy !== null || file === undefined;
    return (
        <div className={styles.field}>
            <span className={styles.label} data-i18n="components.BuildingSettingsModal.bg3dLabel">{uiText("components.BuildingSettingsModal.bg3dLabel")}</span>
            <input
                ref={inputRef}
                type="file"
                accept=".glb"
                hidden
                onChange={e => {
                    const chosen = e.target.files?.[0];
                    // 同じファイルをもう一度選べるように、選んだ値はすぐ空にする。
                    e.target.value = '';
                    if (chosen) void upload(chosen);
                }}
            />
            {file && (
                <div className={styles.file}>
                    <span className={styles.fileName}>{file.filename}</span>
                    <span className={styles.fileSize}>{formatSize(file.size_bytes)}</span>
                </div>
            )}
            <div className={styles.actions}>
                <button type="button" className={styles.button} disabled={disabled} onClick={() => inputRef.current?.click()}>
                    {file ? uiText("components.BuildingSettingsModal.bg3dReplace") : uiText("components.BuildingSettingsModal.bg3dChoose")}
                </button>
                {file && (
                    <button type="button" className={styles.button} disabled={disabled} onClick={() => void remove()}>
                        {uiText("components.BuildingSettingsModal.bg3dRemove")}
                    </button>
                )}
                {file && (
                    <button type="button" className={styles.button} disabled={disabled} onClick={() => void capture()}>
                        {uiText("components.BuildingSettingsModal.bg3dCapture")}
                    </button>
                )}
                {busy && (
                    <span className={styles.progress} role="status">
                        <Loader2 size={14} className="spin" />
                        {busy.kind === 'upload'
                            ? (busy.progress < 100
                                ? uiText("components.BuildingSettingsModal.bg3dUploading", { p1: String(busy.progress) })
                                : uiText("components.BuildingSettingsModal.bg3dProcessing"))
                            : busy.kind === 'remove'
                                ? uiText("components.BuildingSettingsModal.bg3dRemoving")
                                : uiText("components.BuildingSettingsModal.bg3dCapturing")}
                    </span>
                )}
            </div>
            {error && <div className={styles.error} role="alert">{error}</div>}
            {captured && <div className={styles.done} role="status">{uiText("components.BuildingSettingsModal.bg3dCaptured")}</div>}
            {file && (
                <label className={styles.toggle}>
                    <input type="checkbox" checked={enabled} onChange={e => onEnabledChange(e.target.checked)} />
                    <span data-i18n="components.BuildingSettingsModal.bg3dShow">{uiText("components.BuildingSettingsModal.bg3dShow")}</span>
                </label>
            )}
            <small className={styles.hint} data-i18n="components.BuildingSettingsModal.bg3dDescription">{uiText("components.BuildingSettingsModal.bg3dDescription")}</small>
        </div>
    );
}
