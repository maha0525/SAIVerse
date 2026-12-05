"use client";
import { apiFetch } from '@/i18n/api';

import { t as uiText } from '@/i18n/core';
import { useLocale } from '@/i18n/useLocale';
import { resolveI18nText } from '@/i18n/resolve';

import React, { useState, useEffect, useCallback, useRef, Suspense } from 'react';
import { X, Package, ChevronDown, ChevronRight, Trash2, Plus, Store, ListPlus } from 'lucide-react';
import ModalOverlay from './common/ModalOverlay';
import MCPSection from './MCPSection';
import ActionsPanel from './ActionsPanel';
import OAuthFlowSection, { OAuthFlow } from './OAuthFlowSection';
import { ADDON_PANELS, ADDON_PERSONA_PANELS } from '../addon-panels.generated';
import AddonCatalogPanel from './AddonCatalogPanel';
import AddonActionConfirmDialog, { ConfirmProceedResult, SetupLoadState } from './AddonActionConfirmDialog';
import AddonInstallProgressDialog from './AddonInstallProgressDialog';
import type { SetupAnswers, SetupPlan, SetupQuestion, SetupStep } from './AddonSetupQuestions';
import styles from './AddonManagerModal.module.css';

// ---------------------------------------------------------------------------
// Types (mirroring backend Pydantic models)
// ---------------------------------------------------------------------------

interface AddonParamSchema {
    key: string;
    label: string;
    description?: string;
    type: 'toggle' | 'text' | 'password' | 'number' | 'dropdown' | 'slider' | 'file' | 'dict';
    default: unknown;
    persona_configurable: boolean;
    placeholder?: string;
    options?: string[];
    options_endpoint?: string;
    min?: number;
    max?: number;
    step?: number;
    value_type?: 'int' | 'float';
    accept?: string;
    max_size_mb?: number;
    preview?: 'audio' | 'image';
    // 任意: true でこの行をアコーディオン (折り畳み可能) として描画する。
    // 大きな入力 UI (dict など) や上級者向け項目を普段は折り畳んでおきたい用途で使う。
    collapsible?: boolean;
    default_collapsed?: boolean;  // 初期状態 (collapsible=true 時のみ意味がある)。既定 true。
    // 任意: true の項目は「詳細設定」 セクションにまとめて折り畳まれる。
    // default や ${runtime.*} で自動解決される値、 通常触らない host/port/
    // token などに付与する。 個別の collapsible とは別軸 (= グループ折り
    // 畳み vs 個別行折り畳み)。
    advanced?: boolean;
}

interface AddonInfo {
    addon_name: string;
    display_name: string;
    display_name_en?: string;
    display_name_i18n?: Record<string, string>;
    description: string;
    description_en?: string;
    description_i18n?: Record<string, string>;
    version: string;
    is_enabled: boolean;
    params_schema: AddonParamSchema[];
    params: Record<string, unknown>;
    // API キー・トークンなど伏せ字で返る項目の「値が入っているか」。
    // サーバー側 (_secret_param_keys) が唯一の判定者なので、UI は
    // キー名から推測せずこの辞書だけを見る。
    secret_is_set?: Record<string, boolean>;
    ui_extensions: {
        bubble_buttons: unknown[];
        input_buttons: unknown[];
    };
    oauth_flows?: OAuthFlow[];
}

interface PersonaPersonaConfig {
    persona_id: string;
    persona_name: string;
    params: Record<string, unknown>;
    secret_is_set: Record<string, boolean>;
}

interface AddonManagerModalProps {
    isOpen: boolean;
    onClose: () => void;
}

// ---------------------------------------------------------------------------
// ParamControl — renders a single parameter according to its schema type
// ---------------------------------------------------------------------------

function ParamControl({
    schema,
    value,
    onChange,
    addonName,
    personaId,
    secretIsSet,
    onDeleteSecret,
    onFileSynced,
    enqueueFileOp,
}: {
    schema: AddonParamSchema;
    value: unknown;
    onChange: (key: string, val: unknown) => void;
    addonName?: string;
    personaId?: string;
    // この項目が「伏せ字で返る値」で、かつ実際に値が保存されているとき true。
    // サーバーの secret_is_set をそのまま渡す。
    secretIsSet?: boolean;
    onDeleteSecret?: () => void;
    onFileSynced?: (personaId: string, key: string, val: unknown) => void;
    enqueueFileOp?: <T>(task: () => Promise<T>) => Promise<T>;
}) {
    useLocale();
    const current = value !== undefined ? value : schema.default;

    switch (schema.type) {
        case 'toggle':
            return (
                <label className={styles.toggleLabel}>
                    <input
                        type="checkbox"
                        className={styles.toggleInput}
                        checked={!!current}
                        onChange={(e) => onChange(schema.key, e.target.checked)}
                    />
                    <span className={styles.toggleSlider} />
                </label>
            );

        case 'text':
        case 'password':
            return (
                <TextParamControl
                    schema={schema}
                    value={current}
                    masked={schema.type === 'password'}
                    onChange={onChange}
                    secretIsSet={secretIsSet}
                    onDeleteSecret={onDeleteSecret}
                />
            );

        case 'number':
            return (
                <NumberParamControl
                    schema={schema}
                    value={current}
                    onChange={onChange}
                />
            );

        case 'dropdown':
            return (
                <DropdownParamControl
                    schema={schema}
                    value={current}
                    onChange={onChange}
                    addonName={addonName}
                />
            );

        case 'slider': {
            const min = schema.min ?? 0;
            const max = schema.max ?? 100;
            const step = schema.step ?? 1;
            const snum = typeof current === 'number' ? current : Number(current ?? min);
            return (
                <div className={styles.sliderRow}>
                    <input
                        type="range"
                        className={styles.slider}
                        min={min}
                        max={max}
                        step={step}
                        value={snum}
                        onChange={(e) => {
                            const v = schema.value_type === 'int'
                                ? parseInt(e.target.value, 10)
                                : parseFloat(e.target.value);
                            onChange(schema.key, v);
                        }}
                    />
                    <span className={styles.sliderValue}>{snum}</span>
                </div>
            );
        }

        case 'file':
            return (
                <FileParamControl
                    schema={schema}
                    value={current}
                    onChange={onChange}
                    addonName={addonName}
                    personaId={personaId}
                    onFileSynced={onFileSynced}
                    enqueueFileOp={enqueueFileOp}
                />
            );

        case 'dict':
            return (
                <DictParamControl
                    schema={schema}
                    value={current}
                    onChange={onChange}
                />
            );

        default:
            return <span data-i18n="components.AddonManagerModal.text001" className={styles.unsupported}>{uiText("components.AddonManagerModal.text001", { p1: schema.type })}</span>;
    }
}

// ---------------------------------------------------------------------------
// NumberParamControl — 数値入力 (int / float)
//
// 入力中に即座に親 state を更新して NaN を default に戻してしまうと、
// "1" を消して "2" を打とうとした瞬間に空欄が禁止されて "1" が復活する
// (文字が消せない) バグになる。編集中はローカルの文字列状態を保持し、
// フォーカスが離れたとき (onBlur) や Enter 押下時にパースと clamp を行い、
// 親 state を確定させる。
// ---------------------------------------------------------------------------

export interface NumberParamCommitResult {
    text: string;
    value: number;
}

export function formatNumberInitial(schema: AddonParamSchema, v: unknown): string {
    const fallbackValue = typeof schema.default === 'number'
        ? schema.default
        : (schema.min ?? 0);
    if (typeof v === 'number' && !isNaN(v)) return String(v);
    if (v !== undefined && v !== null && v !== '') {
        const n = Number(v);
        if (!isNaN(n)) return String(n);
    }
    return String(fallbackValue);
}

export function resolveNumberParamCommit(schema: AddonParamSchema, raw: string): NumberParamCommitResult {
    const fallbackValue = typeof schema.default === 'number'
        ? schema.default
        : (schema.min ?? 0);

    const trimmed = raw.trim();
    if (trimmed === '') {
        return { text: String(fallbackValue), value: fallbackValue };
    }

    let parsed = schema.value_type === 'int'
        ? parseInt(trimmed, 10)
        : parseFloat(trimmed);

    if (isNaN(parsed)) {
        return { text: String(fallbackValue), value: fallbackValue };
    }

    if (schema.min !== undefined && parsed < schema.min) {
        parsed = schema.min;
    }
    if (schema.max !== undefined && parsed > schema.max) {
        parsed = schema.max;
    }

    return { text: String(parsed), value: parsed };
}

export function NumberParamControl({
    schema,
    value,
    onChange,
}: {
    schema: AddonParamSchema;
    value: unknown;
    onChange: (key: string, val: unknown) => void;
}) {
    const fallbackValue = typeof schema.default === 'number'
        ? schema.default
        : (schema.min ?? 0);

    const [textValue, setTextValue] = useState<string>(() => formatNumberInitial(schema, value));
    const isFocusedRef = useRef(false);

    useEffect(() => {
        if (!isFocusedRef.current) {
            setTextValue(formatNumberInitial(schema, value));
        }
    }, [value, fallbackValue]);

    const commitValue = (raw: string) => {
        const result = resolveNumberParamCommit(schema, raw);
        setTextValue(result.text);
        onChange(schema.key, result.value);
    };

    return (
        <input
            type="number"
            className={styles.numberInput}
            value={textValue}
            min={schema.min}
            max={schema.max}
            step={schema.step ?? (schema.value_type === 'int' ? 1 : 0.05)}
            placeholder={schema.placeholder ?? String(fallbackValue)}
            onFocus={() => {
                isFocusedRef.current = true;
            }}
            onChange={(e) => {
                setTextValue(e.target.value);
            }}
            onBlur={(e) => {
                isFocusedRef.current = false;
                commitValue(e.target.value);
            }}
            onKeyDown={(e) => {
                if (e.key === 'Enter') {
                    e.currentTarget.blur();
                }
            }}
        />
    );
}

// ---------------------------------------------------------------------------
// TextParamControl — 1 行テキスト入力 (text / password 共通)
//
// API キーやトークンはサーバーが伏せ字 (********) にして返すので、欄に見えて
// いる文字は本物の値ではない。 そのため欄を空にして保存しても、サーバーは
// 「触っていない」と判断して元の値を書き戻す (= 消えない)。 削除の意思表示は
// 値 null を送ることでしか行えないので、その口をこのボタンとして出す。
// ---------------------------------------------------------------------------

function TextParamControl({
    schema,
    value,
    masked,
    onChange,
    secretIsSet,
    onDeleteSecret,
}: {
    schema: AddonParamSchema;
    value: unknown;
    masked: boolean;
    onChange: (key: string, val: unknown) => void;
    secretIsSet?: boolean;
    onDeleteSecret?: () => void;
}) {
    useLocale();
    const input = (
        <input
            type={masked ? 'password' : 'text'}
            className={styles.textInput}
            value={String(value ?? '')}
            placeholder={schema.placeholder ?? ''}
            autoComplete={masked ? 'off' : undefined}
            onChange={(e) => onChange(schema.key, e.target.value)}
        />
    );

    // 値が保存されている secret 項目にだけ削除ボタンを出す
    if (!secretIsSet || !onDeleteSecret) return input;

    const handleDelete = () => {
        const ok = window.confirm(
            uiText("components.AddonManagerModal.text002", { p1: schema.label })
            + uiText("components.AddonManagerModal.text003")
            + uiText("components.AddonManagerModal.text004")
        );
        if (ok) onDeleteSecret();
    };

    return (
        <div className={styles.secretInputRow}>
            {input}
            <button data-i18n="components.AddonManagerModal.text005 components.AddonManagerModal.text006"
                type="button"
                className={styles.secretDeleteBtn}
                onClick={handleDelete}
                title={uiText("components.AddonManagerModal.text005")}
                aria-label={uiText("components.AddonManagerModal.text006", { p1: schema.label })}
            >
                <Trash2 size={13} />
            </button>
        </div>
    );
}

// ---------------------------------------------------------------------------
// DropdownParamControl — static options or dynamically fetched from addon API
// ---------------------------------------------------------------------------

function DropdownParamControl({
    schema,
    value,
    onChange,
    addonName,
}: {
    schema: AddonParamSchema;
    value: unknown;
    onChange: (key: string, val: unknown) => void;
    addonName?: string;
}) {
    useLocale();
    const [dynamicOptions, setDynamicOptions] = useState<string[] | null>(null);
    const [loading, setLoading] = useState(false);

    useEffect(() => {
        if (!schema.options_endpoint || !addonName) return;
        const ep = schema.options_endpoint;
        const url = ep.startsWith('/') ? ep : `/api/addon/${addonName}/${ep}`;
        setLoading(true);
        apiFetch(url)
            .then((r) => r.json())
            .then((data) => {
                // 想定レスポンス: {"options": [...]} または [...]（プレーン配列）
                const opts: unknown = Array.isArray(data) ? data : data?.options;
                if (Array.isArray(opts)) {
                    setDynamicOptions(opts.map((o) => String(o)));
                }
            })
            .catch(() => setDynamicOptions([]))
            .finally(() => setLoading(false));
    }, [schema.options_endpoint, addonName]);

    const options = dynamicOptions ?? schema.options ?? [];
    const current = value !== undefined ? value : schema.default;

    return (
        <select
            className={styles.select}
            value={String(current ?? '')}
            onChange={(e) => onChange(schema.key, e.target.value)}
            disabled={loading}
        >
            {loading && <option data-i18n="components.AddonManagerModal.text007" value="">{uiText("components.AddonManagerModal.text007")}</option>}
            {!loading && options.length === 0 && <option data-i18n="components.AddonManagerModal.text008" value="">{uiText("components.AddonManagerModal.text008")}</option>}
            {!loading && options.map((opt) => (
                <option key={opt} value={opt}>{opt}</option>
            ))}
        </select>
    );
}

// ---------------------------------------------------------------------------
// DictParamControl — editable key/value table for dict-type params
//
// addon.json で `type: "dict"` を指定したパラメータを編集するための UI。
// 値は `Record<string, string>` として保存される (現バージョンは値型 string のみ)。
// 既存値に非文字列が含まれていた場合は表示時に String() で文字列化される。
// ---------------------------------------------------------------------------

function DictParamControl({
    schema,
    value,
    onChange,
}: {
    schema: AddonParamSchema;
    value: unknown;
    onChange: (key: string, val: unknown) => void;
}) {
    useLocale();
    type Row = { id: number; k: string; v: string };

    const nextIdRef = React.useRef<number>(0);
    const [rows, setRows] = React.useState<Row[]>(() => {
        const dict = (value && typeof value === 'object' && !Array.isArray(value))
            ? (value as Record<string, unknown>)
            : {};
        const initial = Object.entries(dict).map(([k, v]) => ({
            id: nextIdRef.current++,
            k,
            v: typeof v === 'string' ? v : String(v ?? ''),
        }));
        return initial;
    });

    const commit = (next: Row[]) => {
        const dict: Record<string, string> = {};
        for (const r of next) {
            const k = r.k.trim();
            if (!k) continue;
            dict[k] = r.v;
        }
        onChange(schema.key, dict);
    };

    const updateRow = (id: number, patch: Partial<Pick<Row, 'k' | 'v'>>) => {
        setRows((prev) => {
            const next = prev.map((r) => r.id === id ? { ...r, ...patch } : r);
            commit(next);
            return next;
        });
    };

    const addRow = () => {
        setRows((prev) => [...prev, { id: nextIdRef.current++, k: '', v: '' }]);
        // 新規空行は commit しない (空キーはサーバ送信時に除外されるため)
    };

    const deleteRow = (id: number) => {
        setRows((prev) => {
            const next = prev.filter((r) => r.id !== id);
            commit(next);
            return next;
        });
    };

    return (
        <div className={styles.dictControl}>
            {rows.length > 0 && (
                <div className={styles.dictHeader}>
                    <span data-i18n="components.AddonManagerModal.text009" className={styles.dictHeaderCell}>{uiText("components.AddonManagerModal.text009")}</span>
                    <span data-i18n="components.AddonManagerModal.text010" className={styles.dictHeaderCell}>{uiText("components.AddonManagerModal.text010")}</span>
                    <span className={styles.dictHeaderSpacer} />
                </div>
            )}
            {rows.length === 0 && (
                <span data-i18n="components.AddonManagerModal.text011" className={styles.dictEmpty}>{uiText("components.AddonManagerModal.text011")}</span>
            )}
            {rows.map((row) => (
                <div key={row.id} className={styles.dictRow}>
                    <input
                        type="text"
                        className={styles.dictKeyInput}
                        value={row.k}
                        placeholder={uiText("components.AddonManagerModal.label001")}
                        onChange={(e) => updateRow(row.id, { k: e.target.value })}
                    />
                    <input
                        type="text"
                        className={styles.dictValueInput}
                        value={row.v}
                        placeholder={uiText("components.AddonManagerModal.label002")}
                        onChange={(e) => updateRow(row.id, { v: e.target.value })}
                    />
                    <button data-i18n="components.AddonManagerModal.text012"
                        className={styles.dictDeleteBtn}
                        onClick={() => deleteRow(row.id)}
                        title={uiText("components.AddonManagerModal.text012")}
                        type="button"
                    >
                        <Trash2 size={13} />
                    </button>
                </div>
            ))}
            <button data-i18n="components.AddonManagerModal.text013"
                className={styles.dictAddBtn}
                onClick={addRow}
                type="button"
            >
                <Plus size={13} />{uiText("components.AddonManagerModal.text013")}</button>
        </div>
    );
}

// ---------------------------------------------------------------------------
// FileParamControl — file upload / preview / delete
// ---------------------------------------------------------------------------

function FileParamControl({
    schema,
    value,
    onChange,
    addonName,
    personaId,
    onFileSynced,
    enqueueFileOp,
}: {
    schema: AddonParamSchema;
    value: unknown;
    onChange: (key: string, val: unknown) => void;
    addonName?: string;
    personaId?: string;
    onFileSynced?: (personaId: string, key: string, val: unknown) => void;
    enqueueFileOp?: <T>(task: () => Promise<T>) => Promise<T>;
}) {
    useLocale();
    const [uploading, setUploading] = React.useState(false);
    const [error, setError] = React.useState<string | null>(null);
    // 差し替えや削除→再アップロード時に URL を変えて <audio> / <img> を確実に
    // 再マウント・再取得させるためのキャッシュバスター。
    const [previewNonce, setPreviewNonce] = React.useState<number>(() => Date.now());
    const fileInputRef = React.useRef<HTMLInputElement>(null);

    const hasFile = !!value;
    const canUpload = !!addonName && !!personaId;

    // Build API URLs
    const fileApiBase = canUpload
        ? `/api/addon/${addonName}/config/persona/${encodeURIComponent(personaId!)}/file/${schema.key}`
        : null;

    // ペルソナ切替時にも nonce を進めて旧キャッシュを絶対に踏まないようにする
    React.useEffect(() => {
        setPreviewNonce((n) => n + 1);
        setError(null);
    }, [fileApiBase]);

    const previewUrl = hasFile && fileApiBase
        ? `${fileApiBase}?v=${previewNonce}`
        : null;

    const runSerialized = <T,>(task: () => Promise<T>): Promise<T> => (
        enqueueFileOp ? enqueueFileOp(task) : task()
    );

    const handleUpload = async (file: File) => {
        if (!fileApiBase || !personaId) return;
        const targetPersonaId = personaId;
        const targetApiBase = fileApiBase;
        setUploading(true);
        setError(null);
        try {
            await runSerialized(async () => {
                const formData = new FormData();
                formData.append('file', file);
                const res = await apiFetch(targetApiBase, {
                    method: 'POST',
                    body: formData,
                });
                if (!res.ok) {
                    const body = await res.json().catch(() => ({ detail: res.statusText }));
                    throw new Error(body.detail || `Upload failed: ${res.status}`);
                }
                const data = await res.json();
                setPreviewNonce((n) => n + 1);
                if (onFileSynced) {
                    onFileSynced(targetPersonaId, schema.key, data.path);
                } else {
                    onChange(schema.key, data.path);
                }
            });
        } catch (err) {
            setError(err instanceof Error ? err.message : 'Upload failed');
        } finally {
            setUploading(false);
        }
    };

    const handleDelete = async () => {
        if (!fileApiBase || !personaId || uploading) return;
        const targetPersonaId = personaId;
        const targetApiBase = fileApiBase;
        setUploading(true);
        setError(null);
        try {
            await runSerialized(async () => {
                const res = await apiFetch(targetApiBase, { method: 'DELETE' });
                if (!res.ok) {
                    const body = await res.json().catch(() => ({ detail: res.statusText }));
                    throw new Error(body.detail || `Delete failed: ${res.status}`);
                }
                setPreviewNonce((n) => n + 1);
                if (onFileSynced) {
                    onFileSynced(targetPersonaId, schema.key, undefined);
                } else {
                    onChange(schema.key, undefined);
                }
            });
        } catch (err) {
            setError(err instanceof Error ? err.message : 'Delete failed');
        } finally {
            setUploading(false);
        }
    };

    const handleFileSelect = (e: React.ChangeEvent<HTMLInputElement>) => {
        const f = e.target.files?.[0];
        if (!uploading && f) handleUpload(f);
        if (e.target) e.target.value = '';
    };

    const handleDrop = (e: React.DragEvent) => {
        e.preventDefault();
        if (uploading) return;
        const f = e.dataTransfer.files[0];
        if (f) handleUpload(f);
    };

    return (
        <div className={styles.fileControl}>
            {/* Current file info + preview */}
            {hasFile && previewUrl && (
                <div className={styles.filePreviewRow}>
                    {schema.preview === 'audio' && (
                        <audio key={previewUrl} controls src={previewUrl} className={styles.audioPreview}>
                            <track kind="captions" />
                        </audio>
                    )}
                    {schema.preview === 'image' && (
                        <img key={previewUrl} src={previewUrl} alt={schema.label} className={styles.imagePreview} />
                    )}
                    {!schema.preview && (
                        <span className={styles.fileNameDisplay}>
                            {String(value).split(/[\\/]/).pop()}
                        </span>
                    )}
                    <button data-i18n="components.AddonManagerModal.text014"
                        type="button"
                        className={styles.fileDeleteBtn}
                        onClick={handleDelete}
                        disabled={uploading}
                        title={uiText("components.AddonManagerModal.text014")}
                    >
                        <Trash2 size={13} />
                    </button>
                </div>
            )}

            {/* Upload area */}
            <div
                className={`${styles.fileDropArea} ${uploading ? styles.fileUploading : ''}`}
                onDragOver={(e) => e.preventDefault()}
                onDrop={handleDrop}
                onClick={() => {
                    if (!uploading) fileInputRef.current?.click();
                }}
            >
                <span data-i18n="components.AddonManagerModal.text015 components.AddonManagerModal.text016 components.AddonManagerModal.text017" className={styles.fileDropText}>
                    {uploading
                        ? uiText("components.AddonManagerModal.text015")
                        : hasFile
                            ? uiText("components.AddonManagerModal.text016")
                            : uiText("components.AddonManagerModal.text017")}
                </span>
                {schema.description && !hasFile && (
                    <span className={styles.fileHint}>{schema.description}</span>
                )}
                <input
                    ref={fileInputRef}
                    type="file"
                    style={{ display: 'none' }}
                    accept={schema.accept}
                    onChange={handleFileSelect}
                />
            </div>

            {/* Error display */}
            {error && <span className={styles.fileError}>{error}</span>}

            {/* Size limit hint */}
            {!hasFile && schema.max_size_mb && (
                <span data-i18n="components.AddonManagerModal.text018" className={styles.fileHint}>{uiText("components.AddonManagerModal.text018")}{schema.max_size_mb >= 1024 ? `${(schema.max_size_mb / 1024).toFixed(1)} GB` : `${schema.max_size_mb} MB`}
                    {schema.accept && ` / ${schema.accept.split(',').map(t => t.split('/')[1]).join(', ')}`}
                </span>
            )}
        </div>
    );
}

// ---------------------------------------------------------------------------
// ParamRow — paramLabel + control の 1 行。schema.collapsible が true のとき
// アコーディオン (折り畳み可能なヘッダ + ボディ) として描画する。
// ---------------------------------------------------------------------------

function ParamRow({
    schema,
    children,
}: {
    schema: AddonParamSchema;
    children: React.ReactNode;
}) {
    useLocale();
    const isCollapsible = !!schema.collapsible;
    const [collapsed, setCollapsed] = useState<boolean>(
        isCollapsible ? (schema.default_collapsed ?? true) : false
    );

    if (isCollapsible) {
        return (
            <div className={styles.paramRowAccordion}>
                <button
                    type="button"
                    className={styles.paramRowAccordionHeader}
                    onClick={() => setCollapsed((v) => !v)}
                    aria-expanded={!collapsed}
                >
                    {collapsed ? <ChevronRight size={14} /> : <ChevronDown size={14} />}
                    <span className={styles.paramLabel}>{schema.label}</span>
                </button>
                {!collapsed && (
                    <div className={styles.paramRowAccordionBody}>
                        {children}
                    </div>
                )}
            </div>
        );
    }

    return (
        <div className={`${styles.paramRow} ${schema.type === 'dict' ? styles.paramRowStacked : ''}`}>
            <span className={styles.paramLabel}>{schema.label}</span>
            {children}
        </div>
    );
}

// ---------------------------------------------------------------------------
// ParamsSection — list of parameters with global + per-persona sections
// ---------------------------------------------------------------------------

function ParamsSection({
    addon,
    personas,
    onConfigChanged,
}: {
    addon: AddonInfo;
    personas: { id: string; name: string }[];
    onConfigChanged?: () => void | Promise<void>;
}) {
    useLocale();
    const [globalParams, setGlobalParams] = useState<Record<string, unknown>>(addon.params ?? {});
    const configRevisionRef = useRef<number>(0);
    const [configRevision, setConfigRevision] = useState<number>(0);
    const bumpConfigRevision = useCallback(() => {
        configRevisionRef.current += 1;
        setConfigRevision(configRevisionRef.current);
    }, []);
    const getConfigRevision = useCallback(() => configRevisionRef.current, []);
    const isInitialParamsRef = useRef<boolean>(true);

    // 外部から AddonConfig が更新された場合 (= addon panel 内で内部的に
    // params を書き換えた、 例: stackchan-addon のペアリング操作で
    // master_token を rotate) は、 親 (AddonManagerModal) が addon を再
    // fetch して props.addon.params を新しい値で渡してくる。 ここで state
    // を追従させないと UI 表示が古いまま (= まはー指摘の不整合)。
    useEffect(() => {
        setGlobalParams(addon.params ?? {});
        if (isInitialParamsRef.current) {
            isInitialParamsRef.current = false;
        } else {
            bumpConfigRevision();
        }
    }, [addon.params, bumpConfigRevision]);

    // 「値が保存されている secret 項目」の一覧。削除ボタンの出し分けに使う。
    const [globalSecretIsSet, setGlobalSecretIsSet] = useState<Record<string, boolean>>(
        addon.secret_is_set ?? {},
    );
    useEffect(() => {
        setGlobalSecretIsSet(addon.secret_is_set ?? {});
    }, [addon.secret_is_set]);

    const [personaConfigs, setPersonaConfigs] = useState<PersonaPersonaConfig[]>([]);
    const [saving, setSaving] = useState(false);
    const [selectedPersonaId, setSelectedPersonaId] = useState<string>('');

    const configurableSchemas = addon.params_schema.filter((s) => !s.persona_configurable);
    const basicSchemas = configurableSchemas.filter((s) => !s.advanced);
    const advancedSchemas = configurableSchemas.filter((s) => s.advanced);
    const personaConfigurableSchemas = addon.params_schema.filter((s) => s.persona_configurable);
    const oauthFlows = addon.oauth_flows ?? [];
    const hasOAuthFlows = oauthFlows.length > 0;
    const PersonaPanel = ADDON_PERSONA_PANELS?.[addon.addon_name];
    const hasPersonaSection =
        personaConfigurableSchemas.length > 0 || hasOAuthFlows || Boolean(PersonaPanel);
    const [showAdvanced, setShowAdvanced] = useState(false);

    // 保存は 1 本の鎖に並べて順番に流す。
    //
    // 入力のたびに await せず PUT を投げていたため、続けて編集すると**到着順が
    // 逆転して古い body が後から着き、新しい編集を消す**ことがあった。グローバル
    // 側は body 全体を保存する形なので影響が大きく、鍵の削除と別項目の編集が
    // 前後すると、消したはずの鍵が古い実値で復活しうる (Codex 2026-08-30)。
    const saveChainRef = useRef<Promise<unknown>>(Promise.resolve());
    const enqueueSave = <T,>(task: () => Promise<T>): Promise<T> => {
        const next = saveChainRef.current.then(task, task);
        // 鎖は失敗で切らさない (1 回の失敗で以降の保存が止まらないように)
        saveChainRef.current = next.then(() => undefined, () => undefined);
        return next;
    };
    const flushPendingSaves = useCallback(async (): Promise<void> => {
        await saveChainRef.current;
    }, []);

    // 保存（グローバル）。成功したかどうかを返す (削除操作の巻き戻し判定に使う)
    const saveGlobal = useCallback(async (params: Record<string, unknown>): Promise<boolean> => {
        setSaving(true);
        try {
            const res = await apiFetch(`/api/addon/${addon.addon_name}/config`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ params }),
            });
            if (!res.ok) {
                const body = await res.json().catch(() => ({}));
                throw new Error(body.detail || `Save failed: ${res.status}`);
            }
            return true;
        } catch (err) {
            alert(err instanceof Error ? err.message : 'Addon config save failed');
            return false;
        } finally {
            setSaving(false);
        }
    }, [addon.addon_name]);

    const handleGlobalChange = (key: string, val: unknown) => {
        bumpConfigRevision();
        const next = { ...globalParams, [key]: val };
        setGlobalParams(next);
        void enqueueSave(() => saveGlobal(next));
    };

    /**
     * secret 項目 (API キー等) の削除。値 null が「消す」の意思表示で、
     * 空欄は「触っていない」と解釈されて元の値が書き戻される (サーバー側の
     * update_addon_config を参照)。保存に失敗したら見た目を元に戻す。
     */
    const deleteGlobalSecret = async (key: string) => {
        bumpConfigRevision();
        const previousValue = globalParams[key];
        const next = { ...globalParams, [key]: null };
        setGlobalParams(next);
        setGlobalSecretIsSet((prev) => ({ ...prev, [key]: false }));
        const ok = await enqueueSave(() => saveGlobal(next));
        if (!ok) {
            // 戻すのは「この鍵だけ」、しかも**待つ間に誰も触っていなければ**。
            // 丸ごと巻き戻すと他項目の編集を巻き添えにし、無条件に戻すと同じ鍵へ
            // 打ち直した新しい入力を古い値で上書きする (Codex 2026-08-30)。
            setGlobalParams((prev) => (
                prev[key] === null ? { ...prev, [key]: previousValue } : prev
            ));
            setGlobalSecretIsSet((prev) => ({ ...prev, [key]: true }));
        }
    };

    // ペルソナ設定のロード（per-persona params がある時だけ取得）
    useEffect(() => {
        if (personaConfigurableSchemas.length === 0) return;
        Promise.all(
            personas.map((p) =>
                apiFetch(`/api/addon/${addon.addon_name}/config/persona/${p.id}`)
                    .then((r) => r.json())
                    .then((data) => ({
                        persona_id: p.id,
                        persona_name: p.name,
                        params: data.params ?? {},
                        secret_is_set: data.secret_is_set ?? {},
                    }))
            )
        ).then((configs) => {
            // 全 persona 分を保持。空なら defaults でレンダーされるので filter しない
            setPersonaConfigs(configs);
        });
    }, [addon.addon_name, personas, personaConfigurableSchemas.length]);

    /**
     * 1キー単位で merge 保存する。API 側は merge セマンティクスなので、
     * 既存の他キー (OAuth トークン等) は破壊されない。
     */
    const savePersona = async (personaId: string, partial: Record<string, unknown>): Promise<boolean> => {
        try {
            const res = await apiFetch(`/api/addon/${addon.addon_name}/config/persona/${personaId}`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ params: partial }),
            });
            if (!res.ok) {
                const body = await res.json().catch(() => ({}));
                throw new Error(body.detail || `Save failed: ${res.status}`);
            }
            return true;
        } catch (err) {
            alert(err instanceof Error ? err.message : 'Persona config save failed');
            return false;
        }
    };

    const handlePersonaFileSynced = (personaId: string, key: string, val: unknown) => {
        // POST/DELETE /file/{key} 側がすでに DB の params_json を更新済みなので、
        // ここでは UI state の同期と configRevision 更新だけ行い、冗長な PUT を送らない
        // (アップロード直後の削除と PUT が競合して旧パスを書き戻すレースを防ぐ)。
        bumpConfigRevision();
        setPersonaConfigs((prev) => {
            const idx = prev.findIndex((c) => c.persona_id === personaId);
            if (idx >= 0) {
                return prev.map((c) => {
                    if (c.persona_id !== personaId) return c;
                    const nextParams = { ...c.params };
                    if (val === undefined) {
                        delete nextParams[key];
                    } else {
                        nextParams[key] = val;
                    }
                    return { ...c, params: nextParams };
                });
            }
            if (val === undefined) return prev;
            const personaName = personas.find((p) => p.id === personaId)?.name ?? personaId;
            return [
                ...prev,
                { persona_id: personaId, persona_name: personaName, params: { [key]: val }, secret_is_set: {} },
            ];
        });
    };

    const handlePersonaChange = (personaId: string, key: string, val: unknown) => {
        bumpConfigRevision();
        setPersonaConfigs((prev) => {
            const idx = prev.findIndex((c) => c.persona_id === personaId);
            if (idx >= 0) {
                return prev.map((c) =>
                    c.persona_id === personaId ? { ...c, params: { ...c.params, [key]: val } } : c
                );
            }
            // まだ personaConfigs に居なければ新規エントリ
            const personaName = personas.find((p) => p.id === personaId)?.name ?? personaId;
            return [
                ...prev,
                { persona_id: personaId, persona_name: personaName, params: { [key]: val }, secret_is_set: {} },
            ];
        });
        // merge 保存: 変更したキーだけ送る (順序が逆転しないよう鎖に並べる)
        void enqueueSave(() => savePersona(personaId, { [key]: val }));
    };

    /**
     * ペルソナ別 secret 項目の削除。グローバル側と同じく null が「消す」の
     * 意思表示で、空欄では消えない。失敗したら見た目を元に戻す。
     */
    const deletePersonaSecret = async (personaId: string, key: string) => {
        bumpConfigRevision();
        const previousValue = personaConfigs
            .find((c) => c.persona_id === personaId)?.params[key];
        setPersonaConfigs((cur) =>
            cur.map((c) =>
                c.persona_id === personaId
                    ? {
                        ...c,
                        params: { ...c.params, [key]: null },
                        secret_is_set: { ...c.secret_is_set, [key]: false },
                    }
                    : c
            )
        );
        const ok = await enqueueSave(() => savePersona(personaId, { [key]: null }));
        if (!ok) {
            // グローバル側と同じ理由で、戻すのはこの鍵だけ、かつ待つ間に
            // 触られていないときだけ。
            setPersonaConfigs((cur) =>
                cur.map((c) => {
                    if (c.persona_id !== personaId) return c;
                    if (c.params[key] !== null) return c;   // 待つ間に編集された
                    return {
                        ...c,
                        params: { ...c.params, [key]: previousValue },
                        secret_is_set: { ...c.secret_is_set, [key]: true },
                    };
                })
            );
        }
    };

    if (configurableSchemas.length === 0 && !hasPersonaSection) {
        return <p data-i18n="components.AddonManagerModal.text019" className={styles.noParams}>{uiText("components.AddonManagerModal.text019")}</p>;
    }

    // 選択中ペルソナの params。未保存ペルソナでは空 dict を使い、各 ParamControl が default にフォールバックする
    const selectedPersonaConfig = personaConfigs.find((c) => c.persona_id === selectedPersonaId);
    const selectedPersonaParams: Record<string, unknown> = selectedPersonaConfig?.params ?? {};
    const selectedPersonaSecretIsSet: Record<string, boolean> = selectedPersonaConfig?.secret_is_set ?? {};

    return (
        <div className={styles.paramsSection}>
            {/* Global params: 通常設定 + 詳細設定 (折りたたみ) */}
            {configurableSchemas.length > 0 && (
                <div className={styles.paramsGroup}>
                    <div data-i18n="components.AddonManagerModal.text020" className={styles.paramsGroupLabel}>{uiText("components.AddonManagerModal.text020")}</div>
                    {basicSchemas.map((schema) => (
                        <ParamRow key={schema.key} schema={schema}>
                            <ParamControl
                                schema={schema}
                                value={globalParams[schema.key]}
                                onChange={handleGlobalChange}
                                addonName={addon.addon_name}
                                secretIsSet={globalSecretIsSet[schema.key]}
                                onDeleteSecret={() => deleteGlobalSecret(schema.key)}
                            />
                        </ParamRow>
                    ))}
                    {advancedSchemas.length > 0 && (
                        <div className={styles.advancedSection}>
                            <button data-i18n="components.AddonManagerModal.text021"
                                type="button"
                                className={styles.advancedToggle}
                                onClick={() => setShowAdvanced((v) => !v)}
                                aria-expanded={showAdvanced}
                            >
                                {showAdvanced ? '▼' : '▶'}{uiText("components.AddonManagerModal.text021")}{advancedSchemas.length})
                            </button>
                            {showAdvanced && (
                                <div className={styles.advancedBody}>
                                    {advancedSchemas.map((schema) => (
                                        <ParamRow key={schema.key} schema={schema}>
                                            <ParamControl
                                                schema={schema}
                                                value={globalParams[schema.key]}
                                                onChange={handleGlobalChange}
                                                addonName={addon.addon_name}
                                                secretIsSet={globalSecretIsSet[schema.key]}
                                                onDeleteSecret={() => deleteGlobalSecret(schema.key)}
                                            />
                                        </ParamRow>
                                    ))}
                                </div>
                            )}
                        </div>
                    )}
                    {saving && <span data-i18n="components.AddonManagerModal.text022" className={styles.savingHint}>{uiText("components.AddonManagerModal.text022")}</span>}
                </div>
            )}

            {/* Per-persona section: per-persona params + OAuth flows are aligned to the same selected persona */}
            {hasPersonaSection && (
                <div className={styles.personaSection}>
                    <div className={styles.personaSectionHeader}>
                        <span data-i18n="components.AddonManagerModal.text023" className={styles.paramsGroupLabel}>{uiText("components.AddonManagerModal.text023")}</span>
                    </div>

                    <select
                        className={styles.personaSelector}
                        value={selectedPersonaId}
                        onChange={(e) => setSelectedPersonaId(e.target.value)}
                    >
                        <option data-i18n="components.AddonManagerModal.text024" value="">{uiText("components.AddonManagerModal.text024")}</option>
                        {personas.map((p) => (
                            <option key={p.id} value={p.id}>{p.name}</option>
                        ))}
                    </select>

                    {selectedPersonaId && (
                        <>
                            {/* Per-persona params: 未保存でも default 値で編集可能 */}
                            {personaConfigurableSchemas.length > 0 && (
                                <div className={styles.personaConfigBlock}>
                                    {personaConfigurableSchemas.map((schema) => (
                                        <ParamRow key={schema.key} schema={schema}>
                                            <ParamControl
                                                schema={schema}
                                                value={selectedPersonaParams[schema.key]}
                                                onChange={(key, val) => handlePersonaChange(selectedPersonaId, key, val)}
                                                addonName={addon.addon_name}
                                                personaId={selectedPersonaId}
                                                secretIsSet={selectedPersonaSecretIsSet[schema.key]}
                                                onDeleteSecret={() => deletePersonaSecret(selectedPersonaId, schema.key)}
                                                onFileSynced={handlePersonaFileSynced}
                                                enqueueFileOp={enqueueSave}
                                            />
                                        </ParamRow>
                                    ))}
                                </div>
                            )}

                            {/* OAuth flows: 選択中ペルソナに紐付く外部サービス連携 */}
                            {hasOAuthFlows && (
                                <OAuthFlowSection
                                    addonName={addon.addon_name}
                                    flows={oauthFlows}
                                    personaId={selectedPersonaId}
                                />
                            )}

                            {/* Per-persona custom panel: expansion_data/<addon>/ui/PersonaPanel.tsx */}
                            {PersonaPanel && (
                                <Suspense fallback={<p className={styles.loadingText}>{uiText("components.AddonManagerModal.label003")}</p>}>
                                    <PersonaPanel
                                        addon={{
                                            addon_name: addon.addon_name,
                                            display_name: addon.display_name,
                                            version: addon.version,
                                            description: addon.description,
                                        }}
                                        personaId={selectedPersonaId}
                                        personaName={personas.find((p) => p.id === selectedPersonaId)?.name ?? selectedPersonaId}
                                        personas={personas}
                                        addonApiBase={`/api/addon/${addon.addon_name}`}
                                        onConfigChanged={onConfigChanged}
                                        flushPendingSaves={flushPendingSaves}
                                        configRevision={configRevision}
                                        getConfigRevision={getConfigRevision}
                                    />
                                </Suspense>
                            )}
                        </>
                    )}
                </div>
            )}
        </div>
    );
}

// ---------------------------------------------------------------------------
// 導入時の質問をもう一度開く (GET /api/addon-catalog/installed/{id}/options)
//
// 保存済みの答えの選択肢には selected: true が付いて返る。質問を持たない
// アドオン (Elyth・X・stackchan、手で入れたもの) は questions が空、または
// 4xx になる — どちらも「選択肢を追加」の操作を出さない。
// ---------------------------------------------------------------------------

async function fetchSetupOptions(addonName: string): Promise<SetupPlan> {
    const res = await apiFetch(`/api/addon-catalog/installed/${encodeURIComponent(addonName)}/options`);
    if (!res.ok) {
        const text = await res.text().catch(() => '');
        let detail = `HTTP ${res.status}${text ? `: ${text}` : ''}`;
        try {
            const parsed = JSON.parse(text);
            if (parsed && typeof parsed.detail === 'string') detail = parsed.detail;
        } catch {
            // JSON でなければ本文をそのまま使う
        }
        throw new Error(detail);
    }
    const data: { questions?: SetupQuestion[]; steps?: SetupStep[] } = await res.json();
    return { questions: data.questions ?? [], steps: data.steps ?? [] };
}

// ---------------------------------------------------------------------------
// AddonCard — single addon row with expand/collapse
// ---------------------------------------------------------------------------

function AddonCard({
    addon,
    personas,
    onToggleEnabled,
    onConfigChanged,
}: {
    addon: AddonInfo;
    personas: { id: string; name: string }[];
    /** ``mcpSettled`` = 戻った時点で MCP 側の反映が終わっていたか。
     *  false なら畳んでいる途中、null なら待っていない (有効化)。 */
    onToggleEnabled: (addonName: string, enabled: boolean, mcpSettled?: boolean | null) => void;
    onConfigChanged?: () => void | Promise<void>;
}) {
    const currentLocale = useLocale();
    const [expanded, setExpanded] = useState(false);

    // 導入時の質問を持つアドオンだけに「選択肢を追加」を出す
    const [hasSetupOptions, setHasSetupOptions] = useState(false);
    const [optionsConfirm, setOptionsConfirm] = useState<SetupLoadState | null>(null);
    const [optionsProgress, setOptionsProgress] = useState<{ answers: SetupAnswers } | null>(null);
    // 「選択肢を追加」を押すたびに番号を進める。閉じたあとに届いた応答を捨てるため。
    const optionsSeqRef = useRef(0);

    useEffect(() => {
        let alive = true;
        fetchSetupOptions(addon.addon_name)
            .then((plan) => { if (alive) setHasSetupOptions(plan.questions.length > 0); })
            .catch(() => { if (alive) setHasSetupOptions(false); });
        return () => { alive = false; };
    }, [addon.addon_name]);

    const openSetupOptions = async () => {
        const seq = ++optionsSeqRef.current;
        setOptionsConfirm({ status: 'loading' });
        try {
            // 押した時点の保存済みの答えを取り直す (開いたままの画面の古い状態を使わない)
            const plan = await fetchSetupOptions(addon.addon_name);
            if (seq !== optionsSeqRef.current) return;
            setOptionsConfirm({ status: 'ready', plan, needsSetup: true });
        } catch (err) {
            if (seq !== optionsSeqRef.current) return;
            const msg = err instanceof Error ? err.message : String(err);
            console.error('[AddonManager] load setup options failed:', msg);
            setOptionsConfirm({ status: 'error', message: msg });
        }
    };

    const closeSetupOptions = () => {
        optionsSeqRef.current++;
        setOptionsConfirm(null);
    };

    const handleSetupOptionsProceed = ({ answers }: ConfirmProceedResult) => {
        optionsSeqRef.current++;
        setOptionsConfirm(null);
        setOptionsProgress({ answers: answers ?? {} });
    };

    const handleSetupOptionsProgressClose = async () => {
        setOptionsProgress(null);
        try {
            const plan = await fetchSetupOptions(addon.addon_name);
            setHasSetupOptions(plan.questions.length > 0);
        } catch {
            // 取り直せなくても操作は出したままにする (次に押したときに理由が出る)
        }
        await onConfigChanged?.();
    };

    const handleToggle = async (e: React.ChangeEvent<HTMLInputElement>) => {
        const enabled = e.target.checked;
        try {
            const res = await apiFetch(`/api/addon/${addon.addon_name}/enabled`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ is_enabled: enabled }),
            });
            if (!res.ok) {
                const body = await res.json().catch(() => ({}));
                throw new Error(body.detail || `Toggle failed: ${res.status}`);
            }
            const body = await res.json().catch(() => ({}));
            onToggleEnabled(addon.addon_name, enabled, body.mcp_settled ?? null);
        } catch (err) {
            alert(err instanceof Error ? err.message : 'Addon toggle failed');
        }
    };

    const dispName = resolveI18nText(addon.display_name_i18n, currentLocale, addon.display_name_en, addon.display_name || addon.addon_name);
    const descText = resolveI18nText(addon.description_i18n, currentLocale, addon.description_en, addon.description);

    return (
        <div className={`${styles.addonCard} ${!addon.is_enabled ? styles.disabled : ''}`}>
            <div className={styles.addonCardHeader}>
                <button data-i18n="components.AddonManagerModal.text025 components.AddonManagerModal.text026"
                    className={styles.expandBtn}
                    onClick={() => setExpanded((v) => !v)}
                    aria-label={expanded ? uiText("components.AddonManagerModal.text025") : uiText("components.AddonManagerModal.text026")}
                >
                    {expanded ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
                </button>
                <div className={styles.addonMeta} onClick={() => setExpanded((v) => !v)}>
                    <div className={styles.addonMetaRow}>
                        <span className={styles.addonName}>{dispName}</span>
                        {addon.version && (
                            <span className={styles.addonVersion}>v{addon.version}</span>
                        )}
                    </div>
                    {descText && (
                        <span className={styles.addonDesc}>{descText}</span>
                    )}
                </div>
                {hasSetupOptions && (
                    <button data-i18n="components.AddonManagerModal.text035 components.AddonManagerModal.text036"
                        type="button"
                        className={styles.setupOptionsBtn}
                        onClick={(e) => { e.stopPropagation(); void openSetupOptions(); }}
                        title={uiText("components.AddonManagerModal.text036")}
                    >
                        <ListPlus size={13} />{uiText("components.AddonManagerModal.text035")}</button>
                )}
                <label className={styles.enabledToggle} onClick={(e) => e.stopPropagation()}>
                    <input
                        type="checkbox"
                        className={styles.toggleInput}
                        checked={addon.is_enabled}
                        onChange={handleToggle}
                    />
                    <span className={styles.toggleSlider} />
                </label>
            </div>
            {expanded && addon.is_enabled && (
                <div className={styles.addonCardBody}>
                    <ParamsSection addon={addon} personas={personas} onConfigChanged={onConfigChanged} />
                    <MCPSection addonName={addon.addon_name} defaultCollapsed={true} />
                    <ActionsPanel addonName={addon.addon_name} />
                    {(() => {
                        const AddonPanel = ADDON_PANELS[addon.addon_name];
                        if (!AddonPanel) return null;
                        return (
                            <Suspense fallback={<p className={styles.loadingText}>{uiText("components.AddonManagerModal.label003")}</p>}>
                                <AddonPanel
                                    addon={{
                                        addon_name: addon.addon_name,
                                        display_name: addon.display_name,
                                        version: addon.version,
                                        description: addon.description,
                                    }}
                                    personas={personas}
                                    addonApiBase={`/api/addon/${addon.addon_name}`}
                                    onConfigChanged={onConfigChanged}
                                />
                            </Suspense>
                        );
                    })()}
                </div>
            )}
            {expanded && !addon.is_enabled && (
                <div className={styles.addonCardBody}>
                    <p data-i18n="components.AddonManagerModal.text027" className={styles.disabledNote}>{uiText("components.AddonManagerModal.text027")}</p>
                </div>
            )}
            {optionsConfirm && (
                <AddonActionConfirmDialog
                    displayName={dispName}
                    description={descText}
                    operation="options"
                    setup={optionsConfirm}
                    onCancel={closeSetupOptions}
                    onProceed={handleSetupOptionsProceed}
                />
            )}
            {optionsProgress && (
                <AddonInstallProgressDialog
                    addonId={addon.addon_name}
                    displayName={dispName}
                    operation="options"
                    answers={optionsProgress.answers}
                    onClose={handleSetupOptionsProgressClose}
                />
            )}
        </div>
    );
}

// ---------------------------------------------------------------------------
// AddonManagerModal — main modal
// ---------------------------------------------------------------------------

type AddonManagerTab = 'installed' | 'catalog';

export default function AddonManagerModal({ isOpen, onClose }: AddonManagerModalProps) {
    useLocale();
    const [activeTab, setActiveTab] = useState<AddonManagerTab>('installed');
    const [addons, setAddons] = useState<AddonInfo[]>([]);
    const [personas, setPersonas] = useState<{ id: string; name: string }[]>([]);
    const [loading, setLoading] = useState(false);
    const [fetchError, setFetchError] = useState<string | null>(null);
    // アドオンのトグルを MCP セクションへ伝えるための数。進めると取り直す。
    const [mcpRefreshKey, setMcpRefreshKey] = useState(0);
    // 畳み終わりを待ち切れなかったときの、遅れての取り直しタイマー。
    // モーダルを閉じたら止める (閉じた後に状態を触らない)。
    const settleTimerRef = useRef<number | null>(null);
    useEffect(() => () => {
        if (settleTimerRef.current !== null) {
            window.clearTimeout(settleTimerRef.current);
        }
    }, []);

    // addons のみ再 fetch。 addon panel 内で AddonConfig が内部的に書き
    // 換わった (= stackchan-addon のペアリング操作で master_token rotate)
    // 時に呼んで、 ParamsSection の表示を最新値に追従させる。
    const refetchAddons = useCallback(async (): Promise<void> => {
        try {
            const r = await apiFetch('/api/addon/');
            if (!r.ok) throw new Error(`/api/addon/ ${r.status} ${r.statusText}`);
            const addonData = await r.json();
            setAddons(Array.isArray(addonData) ? addonData : []);
        } catch (err: unknown) {
            const msg = err instanceof Error ? err.message : String(err);
            console.error('[AddonManager] refetchAddons failed:', msg);
        }
    }, []);

    useEffect(() => {
        if (!isOpen) return;
        setLoading(true);
        setFetchError(null);
        Promise.all([
            apiFetch('/api/addon/').then((r) => {
                if (!r.ok) throw new Error(`/api/addon/ ${r.status} ${r.statusText}`);
                return r.json();
            }),
            apiFetch('/api/people/').then((r) => {
                if (!r.ok) throw new Error(`/api/people/ ${r.status} ${r.statusText}`);
                return r.json();
            }),
        ]).then(([addonData, peopleData]) => {
            setAddons(Array.isArray(addonData) ? addonData : []);
            const list = Array.isArray(peopleData)
                ? peopleData.map((p: { id?: string; AIID?: string; name?: string; AINAME?: string }) => ({
                    id: p.id ?? p.AIID ?? '',
                    name: p.name ?? p.AINAME ?? p.id ?? '',
                }))
                : [];
            setPersonas(list);
        }).catch((err: unknown) => {
            const msg = err instanceof Error ? err.message : String(err);
            setFetchError(msg);
            console.error('[AddonManager] fetch failed:', msg);
        }).finally(() => setLoading(false));
    }, [isOpen]);

    const handleToggleEnabled = (
        addonName: string,
        enabled: boolean,
        mcpSettled?: boolean | null,
    ) => {
        setAddons((prev) =>
            prev.map((a) => a.addon_name === addonName ? { ...a, is_enabled: enabled } : a)
        );
        // MCP セクションはアドオンカードの外に居るので、自分ではトグルに
        // 気づけない。ここで取り直しを促さないと、無効にしたアドオンの
        // サーバー行がモーダルを開き直すまで残る。
        setMcpRefreshKey((k) => k + 1);

        // 反映が終わったと言い切れない回は、いま取り直したものが最終形とは
        // 限らない。少し置いてもう一度取り直す。
        //   false = 待ち切れなかった (畳んでいる途中)
        //   null  = そもそも待っていない (有効化。サーバー登録との競合で
        //           行がまだ出ていないことがある)
        if (mcpSettled !== true) {
            if (settleTimerRef.current !== null) {
                window.clearTimeout(settleTimerRef.current);
            }
            settleTimerRef.current = window.setTimeout(() => {
                settleTimerRef.current = null;
                setMcpRefreshKey((k) => k + 1);
            }, 3000);
        }
    };

    if (!isOpen) return null;

    return (
        <ModalOverlay onClose={onClose}>
            <div className={styles.modal} onClick={(e) => e.stopPropagation()}>
                <div className={styles.header}>
                    <div className={styles.headerTitle}>
                        <Package size={22} />
                        <h2 data-i18n="components.AddonManagerModal.text028">{uiText("components.AddonManagerModal.text028")}</h2>
                    </div>
                    <button className={styles.closeButton} onClick={onClose}>
                        <X size={20} />
                    </button>
                </div>

                <div className={styles.tabRow}>
                    <button data-i18n="components.AddonManagerModal.text029"
                        className={`${styles.tab} ${activeTab === 'installed' ? styles.tabActive : ''}`}
                        onClick={() => setActiveTab('installed')}
                    >
                        <Package size={14} />{uiText("components.AddonManagerModal.text029")}</button>
                    <button data-i18n="components.AddonManagerModal.text030"
                        className={`${styles.tab} ${activeTab === 'catalog' ? styles.tabActive : ''}`}
                        onClick={() => setActiveTab('catalog')}
                    >
                        <Store size={14} />{uiText("components.AddonManagerModal.text030")}</button>
                </div>

                <div className={styles.content}>
                    {activeTab === 'installed' && (
                        <>
                            {!loading && !fetchError && (
                                <MCPSection defaultCollapsed={true} refreshKey={mcpRefreshKey} />
                            )}
                            {loading && <p data-i18n="components.AddonManagerModal.text031" className={styles.loadingText}>{uiText("components.AddonManagerModal.text031")}</p>}
                            {!loading && fetchError && (
                                <div className={styles.errorState}>
                                    <p data-i18n="components.AddonManagerModal.text032">{uiText("components.AddonManagerModal.text032")}</p>
                                    <p className={styles.errorDetail}>{fetchError}</p>
                                </div>
                            )}
                            {!loading && !fetchError && addons.length === 0 && (
                                <div className={styles.emptyState}>
                                    <Package size={40} className={styles.emptyIcon} />
                                    <p data-i18n="components.AddonManagerModal.text033">{uiText("components.AddonManagerModal.text033")}</p>
                                    <p data-i18n="components.AddonManagerModal.text034" className={styles.emptyHint}>{uiText("components.AddonManagerModal.text034")}</p>
                                </div>
                            )}
                            {!loading && addons.map((addon) => (
                                <AddonCard
                                    key={addon.addon_name}
                                    addon={addon}
                                    personas={personas}
                                    onToggleEnabled={handleToggleEnabled}
                                    onConfigChanged={refetchAddons}
                                />
                            ))}
                        </>
                    )}

                    {activeTab === 'catalog' && (
                        <AddonCatalogPanel onInstalledChanged={refetchAddons} />
                    )}
                </div>
            </div>
        </ModalOverlay>
    );
}
