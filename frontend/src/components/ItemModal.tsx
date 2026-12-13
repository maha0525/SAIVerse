import { apiFetch } from '@/i18n/api';
import { getFormatLocale, t as uiText } from '@/i18n/core';
import { useLocale } from '@/i18n/useLocale';
import { useState, useEffect, useCallback, useMemo } from 'react';
import { X, FileText, Code2, Pencil, Save, XCircle, Trash2, Settings, ArrowRightLeft, Package, PackagePlus, PackageOpen, Check, Square, Image as ImageIcon, File } from 'lucide-react';
import ReactMarkdown, { defaultUrlTransform, type Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import remarkBreaks from 'remark-breaks';
import styles from './ItemModal.module.css';
import SaiverseLink from './SaiverseLink';
import SaiverseMarkdownImage from './SaiverseMarkdownImage';
import ModalOverlay from './common/ModalOverlay';

const ITEM_MARKDOWN_REMARK_PLUGINS = [remarkGfm, remarkBreaks];
const itemMarkdownUrlTransform = (url: string) =>
    url.startsWith('saiverse://') ? url : defaultUrlTransform(url);

interface Item {
    id: string;
    name: string;
    description?: string;
    type: string;
}

interface BagContentItem {
    id: string;
    name: string;
    type: string;
    description: string;
    is_open?: boolean;
    contained_items?: BagContentItem[];
    contained_count?: number;
}

interface BagItem {
    id: string;
    name: string;
}

/** まとめ収納の選択ビューに並べる、いまいる部屋のアイテム。 */
interface RoomItem {
    id: string;
    name: string;
    type: string;
    description?: string;
}

/** まとめ操作のビュー。null = 通常の中身表示。 */
type BulkMode = 'stow' | 'takeout' | null;

/** 入れ物の中身を、入れ子の入れ物の中身まで含めて数える。 */
const countAllContents = (list: BagContentItem[]): number =>
    list.reduce((n, ci) => n + 1 + countAllContents(ci.contained_items || []), 0);

interface Building {
    id: string;
    name: string;
}

interface ItemDetails {
    ITEM_ID: string;
    /** ペルソナが会話で使う短縮参照 item:N の N。未採番の古い行では null。 */
    SHORT_ID?: number | null;
    NAME: string;
    TYPE: string;
    DESCRIPTION: string;
    FILE_PATH: string;
    STATE_JSON: string;
    OWNER_KIND: string;
    OWNER_ID: string;
    CREATED_AT?: string | null;
}

interface ItemModalProps {
    /** Inventory inspection must not add editing or movement controls. */
    readOnly?: boolean;
    isOpen: boolean;
    onClose: () => void;
    item: Item | null;
    onItemUpdated?: () => void;  // Callback when item is updated
    /** 世界のアイテム配置が変わったことを親へ知らせる。onItemUpdated と違い
     * モーダルを閉じない前提の通知で、まとめ収納のように操作を続ける経路で使う。 */
    onWorldChanged?: () => void;
    /** 親が把握している現在 Building ID。バッグ一覧取得用。
     * 省略すると server-global の user_current_building_id にフォールバックし、
     * マルチデバイス間で他クライアントの操作に汚染される (エリス上書き事故の遠因)。
     */
    currentBuildingId?: string | null;
}

export default function ItemModal({ isOpen, onClose, item, onItemUpdated, onWorldChanged, currentBuildingId, readOnly = false }: ItemModalProps) {
    useLocale();
    const [content, setContent] = useState<string | null>(null);
    const [editContent, setEditContent] = useState<string>('');
    const [isLoading, setIsLoading] = useState(false);
    const [isSaving, setIsSaving] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const [isMarkdown, setIsMarkdown] = useState(true);
    const [isEditing, setIsEditing] = useState(false);

    // Meta editing state
    const [isMetaEditing, setIsMetaEditing] = useState(false);
    const [itemDetails, setItemDetails] = useState<ItemDetails | null>(null);
    const [editName, setEditName] = useState('');
    const [editDescription, setEditDescription] = useState('');
    const [editOwnerKind, setEditOwnerKind] = useState('');
    const [editOwnerId, setEditOwnerId] = useState('');
    const [buildings, setBuildings] = useState<Building[]>([]);
    const [isLoadingBuildings, setIsLoadingBuildings] = useState(false);
    const [isSavingMeta, setIsSavingMeta] = useState(false);
    const [isDeleting, setIsDeleting] = useState(false);
    // 中身のある入れ物を削除するときの「中身をどうするか」の選択欄
    const [showBagDeleteChoice, setShowBagDeleteChoice] = useState(false);
    // 実行中の削除が「中身ごと削除」か (ボタンの「削除中...」表示の出し分け用)
    const [deletingWithContents, setDeletingWithContents] = useState(false);
    const isMetaBusy = isSavingMeta || isDeleting;

    // Bag contents
    const [bagContents, setBagContents] = useState<BagContentItem[]>([]);
    const [isLoadingBagContents, setIsLoadingBagContents] = useState(false);

    // Bag items in current building (for location dropdown)
    const [bagItems, setBagItems] = useState<BagItem[]>([]);

    // Nested item modal for viewing items inside bags
    const [nestedItem, setNestedItem] = useState<Item | null>(null);

    const itemContextBuildingId =
        (itemDetails?.OWNER_KIND === 'building' ? itemDetails.OWNER_ID : currentBuildingId) || undefined;
    const itemContextPersonaId =
        (itemDetails?.OWNER_KIND === 'persona' ? itemDetails.OWNER_ID : undefined) || undefined;

    const markdownComponents = useMemo<Components>(() => ({
        a: ({ href, children }) => <SaiverseLink href={href} personaId={itemContextPersonaId}>{children}</SaiverseLink>,
        img: ({ src, alt }) => (
            <SaiverseMarkdownImage
                src={src}
                alt={alt}
                className={styles.markdownImage}
                context={{ buildingId: itemContextBuildingId, personaId: itemContextPersonaId }}
            />
        ),
    }), [itemContextBuildingId, itemContextPersonaId]);

    // まとめ収納 (部屋 ⇔ Bag) の状態
    const [bulkMode, setBulkMode] = useState<BulkMode>(null);
    const [roomItems, setRoomItems] = useState<RoomItem[]>([]);
    const [isLoadingRoomItems, setIsLoadingRoomItems] = useState(false);
    const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
    const [isBulkRunning, setIsBulkRunning] = useState(false);
    const [bulkError, setBulkError] = useState<string | null>(null);
    // サムネイルの読み込みに失敗したアイテム (アイコン表示へフォールバックする)
    const [thumbErrors, setThumbErrors] = useState<Set<string>>(new Set());

    // Load buildings list
    const loadBuildings = useCallback(async () => {
        if (buildings.length > 0) return; // Already loaded
        setIsLoadingBuildings(true);
        try {
            const res = await apiFetch('/api/user/buildings');
            if (res.ok) {
                const data = await res.json();
                setBuildings(data.buildings || []);
            }
        } catch (err) {
            console.error('Failed to load buildings:', err);
        } finally {
            setIsLoadingBuildings(false);
        }
    }, [buildings.length]);

    // Load item details for meta editing
    const loadItemDetails = useCallback(async (itemId: string) => {
        try {
            const res = await apiFetch(`/api/world/items/${itemId}`);
            if (res.ok) {
                const data: ItemDetails = await res.json();
                setItemDetails(data);
                setEditName(data.NAME);
                setEditDescription(data.DESCRIPTION || '');
                setEditOwnerKind(data.OWNER_KIND || 'world');
                setEditOwnerId(data.OWNER_ID || '');
            }
        } catch (err) {
            console.error('Failed to load item details:', err);
        }
    }, []);

    // Bag の中身を取得する (初回表示と、まとめ操作の後の再取得で共用)
    const loadBagContents = useCallback(async (itemId: string) => {
        setIsLoadingBagContents(true);
        try {
            const res = await apiFetch(`/api/info/item/${itemId}/bag-contents`);
            if (!res.ok) throw new Error('Failed to load bag contents');
            const data = await res.json();
            setBagContents(data.items || []);
        } catch (err) {
            console.error(err);
            setError(uiText("components.ItemModal.text002"));
        } finally {
            setIsLoadingBagContents(false);
        }
    }, []);

    useEffect(() => {
        if (isOpen && item && item.type === 'document') {
            setIsLoading(true);
            setError(null);
            setIsEditing(false);
            setIsMetaEditing(false);
            apiFetch(`/api/info/item/${item.id}`)
                .then(async res => {
                    if (!res.ok) throw new Error("Failed to load content");
                    const data = await res.json();
                    setContent(data.content);
                    setEditContent(data.content);
                })
                .catch(err => {
                    console.error(err);
                    setError(uiText("components.ItemModal.text001"));
                })
                .finally(() => setIsLoading(false));
        } else if (isOpen && item && item.type === 'bag') {
            setError(null);
            setIsEditing(false);
            setIsMetaEditing(false);
            loadBagContents(item.id);
        } else {
            setContent(null);
            setEditContent('');
            setBagContents([]);
            setError(null);
            setIsEditing(false);
            setIsMetaEditing(false);
        }
        // Load item details and buildings (for location and creation date display)
        setItemDetails(null);
        setNestedItem(null);
        // 別のアイテムを開いたら、まとめ操作の途中状態は持ち越さない
        setBulkMode(null);
        setRoomItems([]);
        setSelectedIds(new Set());
        setBulkError(null);
        setShowBagDeleteChoice(false);
        if (isOpen && item) {
            loadItemDetails(item.id);
            if (!readOnly) loadBuildings();
        }
    }, [isOpen, item, loadItemDetails, loadBuildings, loadBagContents, readOnly]);

    const handleStartEdit = () => {
        setEditContent(content || '');
        setIsEditing(true);
        setIsMarkdown(false); // Switch to plain text mode for editing
    };

    const handleCancelEdit = () => {
        setEditContent(content || '');
        setIsEditing(false);
    };

    const handleSave = async () => {
        if (!item) return;

        setIsSaving(true);
        setError(null);

        try {
            const res = await apiFetch(`/api/info/item/${item.id}/content`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ content: editContent })
            });

            if (!res.ok) {
                const data = await res.json();
                throw new Error(data.detail || 'Failed to save');
            }

            setContent(editContent);
            setIsEditing(false);
        } catch (err) {
            console.error(err);
            setError(err instanceof Error ? err.message : uiText("components.ItemModal.text003"));
        } finally {
            setIsSaving(false);
        }
    };

    // Meta editing handlers
    const loadBagItemsInBuilding = useCallback(async () => {
        if (!currentBuildingId) {
            // 親が currentBuildingId を渡し忘れた場合の安全策。
            // server-global にフォールバックするとマルチデバイス汚染リスクがあるため即 return。
            console.warn('[ItemModal] loadBagItemsInBuilding skipped: currentBuildingId not provided');
            return;
        }
        try {
            const res = await apiFetch(`/api/info/details?building_id=${encodeURIComponent(currentBuildingId)}`);
            if (res.ok) {
                const data = await res.json();
                const bags = (data.items || []).filter(
                    (i: { type: string; id: string }) => i.type === 'bag' && i.id !== item?.id
                );
                setBagItems(bags.map((b: { id: string; name: string }) => ({ id: b.id, name: b.name })));
            }
        } catch (err) {
            console.error('Failed to load bag items:', err);
        }
    }, [item?.id, currentBuildingId]);

    const handleStartMetaEdit = async () => {
        if (!item) return;
        await Promise.all([
            loadItemDetails(item.id),
            loadBuildings(),
            loadBagItemsInBuilding(),
        ]);
        setShowBagDeleteChoice(false);
        setIsMetaEditing(true);
        setIsEditing(false);
    };

    const handleCancelMetaEdit = () => {
        if (itemDetails) {
            setEditName(itemDetails.NAME);
            setEditDescription(itemDetails.DESCRIPTION || '');
            setEditOwnerKind(itemDetails.OWNER_KIND || 'world');
            setEditOwnerId(itemDetails.OWNER_ID || '');
        }
        setShowBagDeleteChoice(false);
        setIsMetaEditing(false);
    };

    const handleSaveMeta = async () => {
        if (!item || !itemDetails) return;

        setIsSavingMeta(true);
        setError(null);

        try {
            const res = await apiFetch(`/api/world/items/${item.id}`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    name: editName,
                    item_type: itemDetails.TYPE,
                    description: editDescription,
                    owner_kind: editOwnerKind,
                    owner_id: editOwnerId || null,
                    state_json: itemDetails.STATE_JSON || null,
                    file_path: itemDetails.FILE_PATH || null,
                })
            });

            if (!res.ok) {
                const data = await res.json();
                throw new Error(data.detail || 'Failed to save');
            }

            // Update local item details
            setItemDetails({
                ...itemDetails,
                NAME: editName,
                DESCRIPTION: editDescription,
                OWNER_KIND: editOwnerKind,
                OWNER_ID: editOwnerId,
            });
            setIsMetaEditing(false);

            // Notify parent to refresh
            if (onItemUpdated) {
                onItemUpdated();
            }
        } catch (err) {
            console.error(err);
            setError(err instanceof Error ? err.message : uiText("components.ItemModal.text004"));
        } finally {
            setIsSavingMeta(false);
        }
    };

    // 削除 (設置物の FixtureMetaEditor と同じ手順: 確認 → DELETE → 親へ通知)。
    // 中身のある入れ物だけは確認ダイアログの代わりに「中身をどうするか」の選択欄を出す。
    const handleDelete = async () => {
        if (!item) return;
        if (item.type === 'bag' && bagContents.length > 0) {
            setError(null);
            setShowBagDeleteChoice(true);
            return;
        }
        if (!window.confirm(uiText("components.ItemModal.text040"))) return;
        await runDelete(false);
    };

    /** DELETE を 1 本送る。失敗は manager の "Error: ..." を _check_result が 400 に写す。 */
    const requestDelete = async (path: string) => {
        const res = await apiFetch(path, { method: 'DELETE' });
        if (!res.ok) {
            const data = await res.json().catch(() => null);
            throw new Error(
                data && typeof data.detail === 'string'
                    ? data.detail
                    : uiText("components.ItemModal.text041")
            );
        }
    };

    /**
     * アイテムを削除する。
     * withContents=false: 入れ物なら中身はサーバー側で入れ物があった場所へ出される。
     * withContents=true: 中身をすべて消してから入れ物を消す (「中身ごと削除」)。
     */
    const runDelete = async (withContents: boolean) => {
        if (!item) return;

        setIsDeleting(true);
        setDeletingWithContents(withContents);
        setError(null);

        const itemPath = `/api/world/items/${encodeURIComponent(item.id)}`;
        let contentsDeleted = false;
        try {
            if (withContents) {
                await requestDelete(`${itemPath}/contents`);
                contentsDeleted = true;
            }
            await requestDelete(itemPath);

            setShowBagDeleteChoice(false);
            setIsMetaEditing(false);
            if (onItemUpdated) {
                // 親 (RightSidebar) は再取得してモーダルを閉じる
                onItemUpdated();
            } else {
                // 通知先の無い呼び出し元 (リンクから開いたモーダル等) では、
                // 消えたアイテムを開いたままにしない
                if (onWorldChanged) onWorldChanged();
                onClose();
            }
        } catch (err) {
            console.error(err);
            const reason = err instanceof Error ? err.message : uiText("components.ItemModal.text041");
            if (contentsDeleted) {
                // 中身はもう消えていて、入れ物だけが残っている。その姿を画面に反映する
                setShowBagDeleteChoice(false);
                await loadBagContents(item.id);
                if (onWorldChanged) onWorldChanged();
                setError(uiText("components.ItemModal.text048", { p1: reason }));
            } else {
                setError(reason);
            }
        } finally {
            setIsDeleting(false);
        }
    };

    // --- まとめ収納 (部屋 ⇔ Bag) ---

    // いまいる部屋のアイテムを取得する (この Bag 自身は除く)
    const loadRoomItems = useCallback(async () => {
        if (!currentBuildingId || !item) return;
        setIsLoadingRoomItems(true);
        try {
            const res = await fetch(`/api/info/details?building_id=${encodeURIComponent(currentBuildingId)}`);
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            const data = await res.json();
            const list: RoomItem[] = (data.items || [])
                .filter((i: RoomItem) => i.id !== item.id)
                .map((i: RoomItem) => ({ id: i.id, name: i.name, type: i.type, description: i.description }));
            setRoomItems(list);
        } catch (err) {
            console.error('Failed to load room items:', err);
            setRoomItems([]);
            setBulkError(uiText("components.ItemModal.text026"));
        } finally {
            setIsLoadingRoomItems(false);
        }
    }, [currentBuildingId, item]);

    // 「部屋に出す」の行き先。親から渡された現在地を優先し、無ければこの Bag 自身の置き場所を使う。
    const takeoutBuildingId = currentBuildingId
        || (itemDetails?.OWNER_KIND === 'building' ? itemDetails.OWNER_ID : null)
        || null;

    const toggleSelected = (id: string) => {
        setSelectedIds(prev => {
            const next = new Set(prev);
            if (next.has(id)) next.delete(id);
            else next.add(id);
            return next;
        });
    };

    const handleStartStow = async () => {
        setBulkError(null);
        setSelectedIds(new Set());
        setBulkMode('stow');
        await loadRoomItems();
    };

    const handleStartTakeout = () => {
        setBulkError(null);
        setSelectedIds(new Set());
        setBulkMode('takeout');
    };

    const handleCancelBulk = () => {
        setBulkMode(null);
        setSelectedIds(new Set());
        setBulkError(null);
    };

    /** 選択したアイテムを 1 個ずつ順に移動する。途中で失敗したらそこで中断する。 */
    const runBulkMove = async (ids: string[], ownerKind: 'bag' | 'building', ownerId: string) => {
        if (!item || ids.length === 0) return;

        const nameOf = (id: string) =>
            roomItems.find(r => r.id === id)?.name
            || bagContents.find(c => c.id === id)?.name
            || id;

        setIsBulkRunning(true);
        setBulkError(null);

        let moved = 0;
        let failureMessage: string | null = null;

        for (const id of ids) {
            try {
                // 他のフィールドを保つため、いまの値を取ってから置き場所だけ差し替える
                const getRes = await fetch(`/api/world/items/${id}`);
                if (!getRes.ok) throw new Error(uiText("components.ItemModal.text027", { p1: getRes.status }));
                const current: ItemDetails = await getRes.json();

                const putRes = await fetch(`/api/world/items/${id}`, {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        name: current.NAME,
                        item_type: current.TYPE,
                        description: current.DESCRIPTION || '',
                        owner_kind: ownerKind,
                        owner_id: ownerId,
                        state_json: current.STATE_JSON || null,
                        file_path: current.FILE_PATH || null,
                    }),
                });
                if (!putRes.ok) {
                    let detail = `HTTP ${putRes.status}`;
                    try {
                        const errBody = await putRes.json();
                        if (errBody?.detail) detail = String(errBody.detail);
                    } catch {
                        // エラー本文が JSON でない場合はステータスコードのまま伝える
                    }
                    throw new Error(detail);
                }
                moved += 1;
            } catch (err) {
                const reason = err instanceof Error ? err.message : String(err);
                failureMessage = uiText("components.ItemModal.text028", { p1: moved, p2: nameOf(id), p3: reason });
                break;
            }
        }

        if (moved > 0) {
            await loadBagContents(item.id);
            if (onWorldChanged) onWorldChanged();
        }

        if (failureMessage) {
            setBulkError(failureMessage);
            // 移動できなかった分は選択したまま残し、再実行できるようにする
            setSelectedIds(new Set(ids.slice(moved)));
            if (ownerKind === 'bag') await loadRoomItems();
        } else {
            setSelectedIds(new Set());
            setBulkMode(null);
        }

        setIsBulkRunning(false);
    };

    const handleRunStow = () => {
        if (!item) return;
        runBulkMove(Array.from(selectedIds), 'bag', item.id);
    };

    const handleRunTakeout = () => {
        if (!takeoutBuildingId) return;
        runBulkMove(Array.from(selectedIds), 'building', takeoutBuildingId);
    };

    const renderTypeIcon = (type: string) => (
        type === 'picture' ? <ImageIcon size={18} />
            : type === 'bag' ? <Package size={18} />
            : <File size={18} />
    );

    // Get current building name
    const getCurrentBuildingName = () => {
        if (editOwnerKind !== 'building') return null;
        const building = buildings.find(b => b.id === editOwnerId);
        return building?.name || editOwnerId;
    };

    if (!isOpen || !item) return null;

    // Display name (use edited name if meta editing, otherwise item name)
    const displayName = isMetaEditing ? editName : (itemDetails?.NAME || item.name);
    const displayDescription = isMetaEditing ? editDescription : (itemDetails?.DESCRIPTION || item.description);
    const totalBagContents = countAllContents(bagContents);

    return (
        <ModalOverlay onClose={onClose} className={styles.overlay}>
            <div className={styles.modal} onClick={e => e.stopPropagation()}>
                <div className={styles.header}>
                    <h2>{displayName}</h2>
                    <div className={styles.headerActions}>
                        {!readOnly && !isMetaEditing && (
                            <button data-i18n="components.ItemModal.text005"
                                className={styles.metaEditBtn}
                                onClick={handleStartMetaEdit}
                                title={uiText("components.ItemModal.text005")}
                            >
                                <Settings size={20} />
                            </button>
                        )}
                        <button className={styles.closeBtn} onClick={onClose}>
                            <X size={24} />
                        </button>
                    </div>
                </div>

                {isMetaEditing ? (
                    <div className={styles.metaEditSection}>
                        <div className={styles.metaEditForm}>
                            <div className={styles.formGroup}>
                                <label data-i18n="components.ItemModal.text006" htmlFor="itemName">{uiText("components.ItemModal.text006")}</label>
                                <input
                                    id="itemName"
                                    type="text"
                                    value={editName}
                                    onChange={(e) => setEditName(e.target.value)}
                                    className={styles.input}
                                    disabled={isMetaBusy}
                                />
                            </div>
                            <div className={styles.formGroup}>
                                <label data-i18n="components.ItemModal.text007" htmlFor="itemDescription">{uiText("components.ItemModal.text007")}</label>
                                <textarea
                                    id="itemDescription"
                                    value={editDescription}
                                    onChange={(e) => setEditDescription(e.target.value)}
                                    className={styles.descriptionTextarea}
                                    rows={3}
                                    disabled={isMetaBusy}
                                />
                            </div>
                            <div className={styles.formGroup}>
                                <label data-i18n="components.ItemModal.text008" htmlFor="itemLocation">
                                    <ArrowRightLeft size={16} style={{ marginRight: 6, verticalAlign: 'middle' }} />{uiText("components.ItemModal.text008")}</label>
                                <select
                                    id="itemLocation"
                                    value={editOwnerKind === 'bag' ? `bag:${editOwnerId}` : editOwnerKind === 'building' ? editOwnerId : 'world'}
                                    onChange={(e) => {
                                        const val = e.target.value;
                                        if (val === 'world') {
                                            setEditOwnerKind('world');
                                            setEditOwnerId('');
                                        } else if (val.startsWith('bag:')) {
                                            setEditOwnerKind('bag');
                                            setEditOwnerId(val.slice(4));
                                        } else {
                                            setEditOwnerKind('building');
                                            setEditOwnerId(val);
                                        }
                                    }}
                                    className={styles.select}
                                    disabled={isMetaBusy || isLoadingBuildings}
                                >
                                    <option data-i18n="components.ItemModal.text009" value="world">{uiText("components.ItemModal.text009")}</option>
                                    <optgroup label={uiText("components.ItemModal.label001")}>
                                        {buildings.map(b => (
                                            <option key={b.id} value={b.id}>{b.name}</option>
                                        ))}
                                    </optgroup>
                                    {bagItems.length > 0 && (
                                        <optgroup label={uiText("components.ItemModal.label002")}>
                                            {bagItems.map(b => (
                                                <option key={b.id} value={`bag:${b.id}`}>📦 {b.name}</option>
                                            ))}
                                        </optgroup>
                                    )}
                                </select>
                            </div>
                            {showBagDeleteChoice ? (
                                <div className={styles.deleteChoice}>
                                    <p data-i18n="components.ItemModal.text042 components.ItemModal.text043" className={styles.deleteChoiceText}>
                                        {uiText("components.ItemModal.text042", { p1: itemDetails?.NAME || item.name, p2: bagContents.length })}
                                        {totalBagContents > bagContents.length && (
                                            <> {uiText("components.ItemModal.text043", { p1: totalBagContents })}</>
                                        )}
                                    </p>
                                    <p data-i18n="components.ItemModal.text045" className={styles.deleteChoiceNote}>
                                        {uiText("components.ItemModal.text045")}
                                    </p>
                                    <div className={styles.metaEditActions}>
                                        {/* 取り返しのつかない方は左端に離して置く (通常の削除ボタンと同じ配置) */}
                                        <button
                                            className={`${styles.toggleBtn} ${styles.deleteBtn}`}
                                            onClick={() => runDelete(true)}
                                            disabled={isMetaBusy}
                                        >
                                            <Trash2 size={16} />
                                            <span data-i18n="components.ItemModal.text038 components.ItemModal.text046">{isDeleting && deletingWithContents ? uiText("components.ItemModal.text038") : uiText("components.ItemModal.text046")}</span>
                                        </button>
                                        <button
                                            className={styles.toggleBtn}
                                            onClick={() => runDelete(false)}
                                            disabled={isMetaBusy}
                                        >
                                            <PackageOpen size={16} />
                                            <span data-i18n="components.ItemModal.text038 components.ItemModal.text044">{isDeleting && !deletingWithContents ? uiText("components.ItemModal.text038") : uiText("components.ItemModal.text044")}</span>
                                        </button>
                                        <button
                                            className={`${styles.toggleBtn} ${styles.cancelBtn}`}
                                            onClick={() => setShowBagDeleteChoice(false)}
                                            disabled={isMetaBusy}
                                        >
                                            <XCircle size={16} />
                                            <span data-i18n="components.ItemModal.text047">{uiText("components.ItemModal.text047")}</span>
                                        </button>
                                    </div>
                                </div>
                            ) : (
                            <div className={styles.metaEditActions}>
                                {/* 削除は保存・キャンセルから離して左端に置く (押し間違い防止) */}
                                <button
                                    className={`${styles.toggleBtn} ${styles.deleteBtn}`}
                                    onClick={handleDelete}
                                    disabled={isMetaBusy}
                                >
                                    <Trash2 size={16} />
                                    <span data-i18n="components.ItemModal.text038 components.ItemModal.text039">{isDeleting ? uiText("components.ItemModal.text038") : uiText("components.ItemModal.text039")}</span>
                                </button>
                                <button
                                    className={`${styles.toggleBtn} ${styles.saveBtn}`}
                                    onClick={handleSaveMeta}
                                    disabled={isMetaBusy}
                                >
                                    <Save size={16} />
                                    <span data-i18n="components.ItemModal.text010 components.ItemModal.text011">{isSavingMeta ? uiText("components.ItemModal.text010") : uiText("components.ItemModal.text011")}</span>
                                </button>
                                <button
                                    className={`${styles.toggleBtn} ${styles.cancelBtn}`}
                                    onClick={handleCancelMetaEdit}
                                    disabled={isMetaBusy}
                                >
                                    <XCircle size={16} />
                                    <span data-i18n="components.ItemModal.text012">{uiText("components.ItemModal.text012")}</span>
                                </button>
                            </div>
                            )}
                        </div>
                        {error && <div className={styles.error}>{error}</div>}
                    </div>
                ) : (
                    <>
                        <div className={styles.meta}>
                            <span className={styles.badge}>{item.type}</span>
                            <span className={styles.id}>{uiText("components.ItemModal.label003")}<code>{item.id}</code></span>
                            {itemDetails?.SHORT_ID != null && (
                                <span data-i18n="components.ItemModal.text037"
                                    className={styles.id}
                                    title={uiText("components.ItemModal.text037")}
                                >
                                    <code>item:{itemDetails.SHORT_ID}</code>
                                </span>
                            )}
                            {itemDetails && itemDetails.OWNER_KIND === 'building' && (
                                <span className={styles.location}>
                                    <ArrowRightLeft size={14} style={{ marginRight: 4 }} />
                                    {buildings.find(b => b.id === itemDetails.OWNER_ID)?.name || itemDetails.OWNER_ID}
                                </span>
                            )}
                            {itemDetails?.CREATED_AT && (
                                <span className={styles.createdAt}>
                                    {new Date(itemDetails.CREATED_AT).toLocaleString(getFormatLocale(), { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })}
                                </span>
                            )}
                        </div>

                        {displayDescription && (
                            <div className={styles.description}>
                                {displayDescription}
                            </div>
                        )}
                    </>
                )}

                <div className={styles.body}>
                    {item.type === 'picture' ? (
                        <div className={styles.imageContainer}>
                            <img
                                src={`/api/info/item/${item.id}`}
                                alt={item.name}
                                className={styles.image}
                            />
                        </div>
                    ) : item.type === 'document' ? (
                        <div className={styles.documentContainer}>
                            <div className={styles.documentHeader}>
                                <div className={styles.viewToggle}>
                                    <button data-i18n="components.ItemModal.text013"
                                        className={`${styles.toggleBtn} ${isMarkdown && !isEditing ? styles.active : ''}`}
                                        onClick={() => { setIsMarkdown(true); setIsEditing(false); }}
                                        title={uiText("components.ItemModal.text013")}
                                        disabled={isEditing}
                                    >
                                        <FileText size={16} />
                                        <span>{uiText("components.ItemModal.label004")}</span>
                                    </button>
                                    <button data-i18n="components.ItemModal.text014"
                                        className={`${styles.toggleBtn} ${!isMarkdown && !isEditing ? styles.active : ''}`}
                                        onClick={() => { setIsMarkdown(false); setIsEditing(false); }}
                                        title={uiText("components.ItemModal.text014")}
                                        disabled={isEditing}
                                    >
                                        <Code2 size={16} />
                                        <span>{uiText("components.ItemModal.label005")}</span>
                                    </button>
                                </div>
                                <div className={styles.editActions}>
                                    {!readOnly && (!isEditing ? (
                                        <button data-i18n="components.ItemModal.text015"
                                            className={`${styles.toggleBtn} ${styles.editBtn}`}
                                            onClick={handleStartEdit}
                                            title={uiText("components.ItemModal.text015")}
                                            disabled={!content || isLoading}
                                        >
                                            <Pencil size={16} />
                                            <span>{uiText("components.ItemModal.label006")}</span>
                                        </button>
                                    ) : (
                                        <>
                                            <button data-i18n="components.ItemModal.text016"
                                                className={`${styles.toggleBtn} ${styles.saveBtn}`}
                                                onClick={handleSave}
                                                title={uiText("components.ItemModal.text016")}
                                                disabled={isSaving}
                                            >
                                                <Save size={16} />
                                                <span data-i18n="components.ItemModal.text017">{isSaving ? uiText("components.ItemModal.text017") : 'Save'}</span>
                                            </button>
                                            <button data-i18n="components.ItemModal.text018"
                                                className={`${styles.toggleBtn} ${styles.cancelBtn}`}
                                                onClick={handleCancelEdit}
                                                title={uiText("components.ItemModal.text018")}
                                                disabled={isSaving}
                                            >
                                                <XCircle size={16} />
                                                <span>{uiText("components.ItemModal.label007")}</span>
                                            </button>
                                        </>
                                    ))}
                                </div>
                            </div>
                            {isLoading && <div data-i18n="components.ItemModal.text019" className={styles.loading}>{uiText("components.ItemModal.text019")}</div>}
                            {error && <div className={styles.error}>{error}</div>}
                            {content !== null && !isLoading && (
                                isEditing ? (
                                    <textarea
                                        className={styles.editTextarea}
                                        value={editContent}
                                        onChange={(e) => setEditContent(e.target.value)}
                                        disabled={isSaving}
                                    />
                                ) : isMarkdown ? (
                                    <div className={styles.markdownContent}>
                                        <ReactMarkdown
                                            remarkPlugins={ITEM_MARKDOWN_REMARK_PLUGINS}
                                            urlTransform={itemMarkdownUrlTransform}
                                            components={markdownComponents}
                                        >{content}</ReactMarkdown>
                                    </div>
                                ) : (
                                    <pre className={styles.documentContent}>
                                        {content}
                                    </pre>
                                )
                            )}
                        </div>
                    ) : item.type === 'audio' ? (
                        <div className={styles.imageContainer}>
                            <audio data-i18n="components.ItemModal.text020"
                                controls
                                preload="metadata"
                                src={`/api/info/item/${item.id}`}
                                style={{ width: '100%' }}
                            >{uiText("components.ItemModal.text020")}</audio>
                        </div>
                    ) : item.type === 'video' ? (
                        <div className={styles.imageContainer}>
                            <video data-i18n="components.ItemModal.text021"
                                controls
                                preload="metadata"
                                src={`/api/info/item/${item.id}`}
                                style={{ width: '100%', maxHeight: '70vh' }}
                            >{uiText("components.ItemModal.text021")}</video>
                        </div>
                    ) : item.type === 'bag' ? (
                        <div className={styles.bagContainer}>
                            {/* まとめ収納の操作列。currentBuildingId が無いときは「しまう」を出さない
                                (loadBagItemsInBuilding と同じ守り: 部屋を特定できないまま操作させない)。 */}
                            {!readOnly && <div className={styles.bulkBar}>
                                {bulkMode === null ? (
                                    <>
                                        {currentBuildingId && (
                                            <button
                                                className={styles.bulkBtn}
                                                onClick={handleStartStow}
                                                disabled={isLoadingBagContents}
                                            >
                                                <PackagePlus size={16} />
                                                <span data-i18n="components.ItemModal.text029">{uiText("components.ItemModal.text029")}</span>
                                            </button>
                                        )}
                                        {takeoutBuildingId && bagContents.length > 0 && (
                                            <button
                                                className={styles.bulkBtn}
                                                onClick={handleStartTakeout}
                                                disabled={isLoadingBagContents}
                                            >
                                                <PackageOpen size={16} />
                                                <span data-i18n="components.ItemModal.text030">{uiText("components.ItemModal.text030")}</span>
                                            </button>
                                        )}
                                    </>
                                ) : (
                                    <>
                                        <button
                                            className={`${styles.bulkBtn} ${styles.bulkRunBtn}`}
                                            onClick={bulkMode === 'stow' ? handleRunStow : handleRunTakeout}
                                            disabled={isBulkRunning || selectedIds.size === 0}
                                        >
                                            {bulkMode === 'stow' ? <PackagePlus size={16} /> : <PackageOpen size={16} />}
                                            <span data-i18n="components.ItemModal.text031 components.ItemModal.text032 components.ItemModal.text033">
                                                {isBulkRunning
                                                    ? uiText("components.ItemModal.text031")
                                                    : bulkMode === 'stow'
                                                        ? uiText("components.ItemModal.text032", { p1: selectedIds.size })
                                                        : uiText("components.ItemModal.text033", { p1: selectedIds.size })}
                                            </span>
                                        </button>
                                        <button
                                            className={`${styles.bulkBtn} ${styles.bulkCancelBtn}`}
                                            onClick={handleCancelBulk}
                                            disabled={isBulkRunning}
                                        >
                                            <XCircle size={16} />
                                            <span data-i18n="components.ItemModal.text034">{uiText("components.ItemModal.text034")}</span>
                                        </button>
                                    </>
                                )}
                            </div>}
                            {bulkError && <div className={styles.error}>{bulkError}</div>}
                            {bulkMode === 'stow' ? (
                                <>
                                    {isLoadingRoomItems && <div data-i18n="components.ItemModal.text035" className={styles.loading}>{uiText("components.ItemModal.text035")}</div>}
                                    {!isLoadingRoomItems && (
                                        roomItems.length > 0 ? (
                                            <div className={styles.bagGrid}>
                                                {roomItems.map(ri => {
                                                    const checked = selectedIds.has(ri.id);
                                                    return (
                                                        <div
                                                            key={ri.id}
                                                            className={`${styles.bagCard} ${styles[`bagCard_${ri.type}`] || ''} ${checked ? styles.bagCardSelected : ''}`}
                                                            role="checkbox"
                                                            aria-checked={checked}
                                                            tabIndex={0}
                                                            onClick={() => { if (!isBulkRunning) toggleSelected(ri.id); }}
                                                            onKeyDown={(e) => {
                                                                if (e.key === 'Enter' || e.key === ' ') {
                                                                    e.preventDefault();
                                                                    if (!isBulkRunning) toggleSelected(ri.id);
                                                                }
                                                            }}
                                                        >
                                                            <div className={`${styles.bagCardCheck} ${checked ? styles.bagCardCheckOn : ''}`}>
                                                                {checked ? <Check size={14} /> : <Square size={14} />}
                                                            </div>
                                                            {ri.type === 'picture' && !thumbErrors.has(ri.id) ? (
                                                                <div className={styles.bagCardThumb}>
                                                                    <img
                                                                        src={`/api/info/item/${ri.id}?thumb=1`}
                                                                        alt={ri.name}
                                                                        loading="lazy"
                                                                        onError={() => setThumbErrors(prev => {
                                                                            const next = new Set(prev);
                                                                            next.add(ri.id);
                                                                            return next;
                                                                        })}
                                                                    />
                                                                </div>
                                                            ) : (
                                                                <div className={styles.bagCardIcon}>
                                                                    {renderTypeIcon(ri.type)}
                                                                </div>
                                                            )}
                                                            <div className={styles.bagCardInfo}>
                                                                <div className={styles.bagCardName}>{ri.name}</div>
                                                                {ri.description && (
                                                                    <div className={styles.bagCardDesc}>{ri.description}</div>
                                                                )}
                                                            </div>
                                                        </div>
                                                    );
                                                })}
                                            </div>
                                        ) : (
                                            <div data-i18n="components.ItemModal.text036" className={styles.bagEmpty}>{uiText("components.ItemModal.text036")}</div>
                                        )
                                    )}
                                </>
                            ) : (
                                <>
                                    {isLoadingBagContents && <div data-i18n="components.ItemModal.text022" className={styles.loading}>{uiText("components.ItemModal.text022")}</div>}
                                    {error && <div className={styles.error}>{error}</div>}
                                    {!isLoadingBagContents && (
                                        bagContents.length > 0 ? (
                                            <div className={styles.bagGrid}>
                                                {bagContents.map(ci => {
                                                    const selecting = bulkMode === 'takeout';
                                                    const checked = selectedIds.has(ci.id);
                                                    return (
                                                        <div
                                                            key={ci.id}
                                                            className={`${styles.bagCard} ${styles[`bagCard_${ci.type}`] || ''} ${selecting && checked ? styles.bagCardSelected : ''}`}
                                                            // 選択モード中はしまう側のカードと同じくキーボードでも切り替えられる形にする
                                                            role={selecting ? 'checkbox' : undefined}
                                                            aria-checked={selecting ? checked : undefined}
                                                            tabIndex={selecting ? 0 : undefined}
                                                            onKeyDown={selecting ? (e) => {
                                                                if (e.key === 'Enter' || e.key === ' ') {
                                                                    e.preventDefault();
                                                                    if (!isBulkRunning) toggleSelected(ci.id);
                                                                }
                                                            } : undefined}
                                                            onClick={() => {
                                                                if (selecting) {
                                                                    if (!isBulkRunning) toggleSelected(ci.id);
                                                                } else {
                                                                    setNestedItem({ id: ci.id, name: ci.name, type: ci.type, description: ci.description });
                                                                }
                                                            }}
                                                        >
                                                            {selecting && (
                                                                <div className={`${styles.bagCardCheck} ${checked ? styles.bagCardCheckOn : ''}`}>
                                                                    {checked ? <Check size={14} /> : <Square size={14} />}
                                                                </div>
                                                            )}
                                                            <div className={styles.bagCardIcon}>
                                                                {renderTypeIcon(ci.type)}
                                                            </div>
                                                            <div className={styles.bagCardInfo}>
                                                                <div className={styles.bagCardName}>
                                                                    {ci.name}
                                                                    {ci.type === 'bag' && ci.contained_count != null && (
                                                                        <span className={styles.bagCardCount}> ({ci.contained_count})</span>
                                                                    )}
                                                                </div>
                                                                {ci.description && (
                                                                    <div className={styles.bagCardDesc}>{ci.description}</div>
                                                                )}
                                                            </div>
                                                        </div>
                                                    );
                                                })}
                                            </div>
                                        ) : (
                                            <div data-i18n="components.ItemModal.text023" className={styles.bagEmpty}>{uiText("components.ItemModal.text023")}</div>
                                        )
                                    )}
                                </>
                            )}
                        </div>
                    ) : (
                        <div data-i18n="components.ItemModal.text024 components.ItemModal.text025" className={styles.unsupported}>{uiText("components.ItemModal.text024")}{item.type}{uiText("components.ItemModal.text025")}</div>
                    )}
                </div>

                {/* Nested item modal for items inside bags */}
                {nestedItem && (
                    <ItemModal
                        isOpen={true}
                        onClose={() => setNestedItem(null)}
                        item={nestedItem}
                        readOnly={readOnly}
                        onItemUpdated={onItemUpdated}
                        onWorldChanged={() => {
                            // 入れ子の Bag で動かした分を、この階層の中身表示にも反映する
                            loadBagContents(item.id);
                            if (onWorldChanged) onWorldChanged();
                        }}
                        currentBuildingId={currentBuildingId}
                    />
                )}
            </div>
        </ModalOverlay>
    );
}
