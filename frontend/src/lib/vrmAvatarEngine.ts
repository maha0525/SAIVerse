/** ルームビューの 3D アバターと 3D 背景を描く (docs/intent/screen_avatar.md 設計 3 と「3D 背景」)。
 *
 * ⚠ three と @pixiv/three-vrm を import するのは、このモジュールだけ。このモジュールは
 * components/VrmAvatar.tsx と components/BuildingSettingsModal.tsx から動的 import (`import()`) で
 * だけ読む。静的に import すると、3D を使わない利用者の画面にも three が載る (必ず守ること 9)。
 *
 * VRM は一体 25〜150MB あるので、読み込んだ VRM と 3D 背景、それを描く renderer・scene・camera・
 * canvas は、このモジュールの中に一組だけ持つ (GPU に置く VRM と 3D 背景は、同時に一つずつまで)。
 * ルームビューの部品 (借り手) は borrowRoomStage で借り、canvas を持つ借り手だけが、
 * 自分の枠の中に canvas を置く。どの借り手が canvas を持つかは chooseAvatarHolder
 * (lib/vrmAvatarMath.ts) で決める。
 * - 持ち主の URL の VRM と 3D 背景を持つ。別の URL になったら、その片方だけを入れ替える
 *   (部屋を移っても、同じペルソナの VRM は読み直さない)。
 * - その URL の借り手が一人もいなくなっても、VRM_KEEP_AFTER_RELEASE_MS の間は持っておく。
 * - VRM と 3D 背景は、別々に読み込み、別々に失敗する。片方が失敗しても、もう片方は描く。
 * - 3D アバターが見えているときは、描画のループを回す (持ち主が画面に見えていて、タブが表に
 *   出ている間だけ)。利用者は canvas の上で、カメラを回したり寄ったり引いたりできる
 *   (OrbitControls。docs/intent/screen_avatar.md「カメラを回す・寄せる」)。
 * - 3D の部屋だけのときは、決まった向きから、変わったときに一枚だけ描く。カメラは動かせない。 */
import * as THREE from 'three';
import { GLTFLoader, type GLTF } from 'three/examples/jsm/loaders/GLTFLoader.js';
import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js';
import { VRMHumanBoneList, VRMLoaderPlugin, VRMUtils, type VRM, type VRMHumanBoneName } from '@pixiv/three-vrm';
import {
    AVATAR_CAMERA_FOV_DEG,
    HIDE_WHEN_CAMERA_BEYOND,
    MOUTH_CLOSE_TIME_CONSTANT_SEC,
    MOUTH_OPEN_TIME_CONSTANT_SEC,
    ORBIT_MAX_POLAR_RAD,
    ORBIT_MIN_POLAR_RAD,
    VRM_KEEP_AFTER_RELEASE_MS,
    HIDE_WHEN_BLOCKING_PERSONA,
    addTriangleCells,
    avatarPixelRatio,
    blinkWeight,
    BLINK_TOTAL_SEC,
    blocksBody,
    bodyExtentOf,
    breathingSway,
    chooseAvatarHolder,
    clampOrbitTarget,
    computeAvatarFraming,
    computeAvatarOrbitLimits,
    ROOM_DEFAULT_VIEW,
    coverReferenceView,
    decideMouthTarget,
    dragTargetHeightDelta,
    isBeyondAnyPlane,
    isDoubleTap,
    keepsZoomAim,
    matchFollowerBones,
    maxPolarAboveFloor,
    nextBlinkDelaySec,
    parseHidePlanes,
    pointedHeightOnBodyPlane,
    restArmRotationZ,
    smoothToward,
    stripNameNumberSuffix,
    tapFromPress,
    zoomTargetHeight,
    type AvatarBonePositions,
    type AvatarFramingMode,
    type AvatarOrbitLimits,
    type BodyExtent,
    type FollowerCandidate,
    type FollowerSourceBone,
    type HidePlane,
    type PointerSample,
    type RoomStageView,
    type Tap,
    type VrmAvatarFailure,
    type VrmAvatarStatus,
} from './vrmAvatarMath';
// three に依らない小さなモジュール。鳴っている声の音量を読む。
import { getVoiceLevel } from './voiceLevelMeter';

/** 部屋の外側 (壁が消えた向こう側) を塗る色。後ろの内装画像が透けて見えないようにする。 */
const ROOM_CLEAR_COLOR = 0x14161f;
/** カメラに付いた光の強さ。three-vrm の例と同じ明るさ。 */
const HEADLIGHT_INTENSITY = Math.PI;
/** 3D 背景に灯りが入っているときの、カメラに付いた光の強さ。部屋の灯りだけだと後ろ姿が
 * 暗くなるので、弱く残す。 */
const HEADLIGHT_INTENSITY_WITH_ROOM_LIGHTS = HEADLIGHT_INTENSITY * 0.35;
/** 内装画像にする絵の幅 (px)。受け取る側 (/api/media/upload) が縮める。 */
const ROOM_IMAGE_WIDTH = 1600;

export interface RoomStageBorrowerState {
    /** VRM を返す API の URL。3D アバターを出さないときは null。 */
    avatarUrl: string | null;
    /** 3D 背景を返す API の URL。無ければ null。 */
    backgroundUrl: string | null;
    /** canvas を置く要素。持ち主になったら、canvas をこの中へ移す。 */
    host: HTMLElement | null;
    /** この借り手の枠が画面に見えているか (IntersectionObserver の判定)。 */
    visible: boolean;
    framing: AvatarFramingMode;
    /** このペルソナがいま喋っているか。持ち主の値だけを口に使う。 */
    speaking: boolean;
    /** このペルソナの声が鳴っているか。持ち主の値だけを口に使う。鳴っていて音量が読めれば、
     * 口の開きを音量に合わせる。 */
    voiced: boolean;
}

export interface RoomStageLease {
    update(state: RoomStageBorrowerState): void;
    release(): void;
}

interface Borrower extends RoomStageBorrowerState {
    id: number;
    visibleSince: number;
    onChange: (view: RoomStageView) => void;
    lastView: RoomStageView | null;
}

/** 体とは別の armature (服や髪の armature) にある bone と、それが姿勢を写す体の raw bone の組。 */
interface FollowerBone {
    node: THREE.Object3D;
    source: THREE.Object3D;
    /** rest のときの `inverse(source.matrixWorld) × node.matrixWorld`。 */
    offset: THREE.Matrix4;
}

/** 読み込む物 (VRM か 3D 背景) 一つ分の、共通の部分。 */
interface Slot {
    url: string;
    status: 'loading' | 'ready';
    progress: number | null;
    abort: AbortController;
    /** その URL の借り手がいなくなってから、捨てるまでの待ち。 */
    disposeTimer: ReturnType<typeof setTimeout> | null;
}

interface AvatarSlot extends Slot {
    vrm: VRM | null;
    bones: AvatarBonePositions | null;
    /** 体とは別の armature にあって、体の姿勢を写す bone (buildFollowerBones)。親が先に来る順。 */
    followers: FollowerBone[];
    // 動きの状態
    time: number;
    mouth: number;
    blinkElapsed: number | null;
    blinkWait: number;
}

/** 読み込んだ 3D の部屋。Anchor_Stand が原点に来て +Z を向くように、root を置いてある。 */
interface RoomModel {
    root: THREE.Group;
    /** 描かないことがある node。planes は「カメラがこの面より外へ出たら描かない」という印の面。
     * cells は「ペルソナの体を隠すときだけ描かない」という印の付いた node の、物のある升目 (印が無ければ null)。 */
    hideable: { node: THREE.Object3D; planes: HidePlane[]; cells: Set<number> | null }[];
    hasLights: boolean;
    reference: {
        position: THREE.Vector3;
        quaternion: THREE.Quaternion;
        fovDeg: number;
        aspect: number;
        viewOffset: { x: number; y: number };
    } | null;
    /** 描く範囲の遠い端。 */
    far: number;
}

interface BackgroundSlot extends Slot {
    model: RoomModel | null;
}

interface Entry {
    avatar: AvatarSlot | null;
    background: BackgroundSlot | null;
    /** いま scene に出している VRM と 3D 背景 (present が決める)。 */
    shownAvatar: AvatarSlot | null;
    shownBackground: BackgroundSlot | null;
    /** 見せていた物を捨てたので、present で見た目を決め直す必要がある。 */
    stale: boolean;
    /** 3D の部屋だけを、決まった向きから描くときのカメラ。 */
    roomCamera: THREE.PerspectiveCamera;
    /** 使っているカメラに付けて、見ている側を照らす光。 */
    headlight: THREE.DirectionalLight;
    /** 3D の部屋の床に置く、足元の丸い影。 */
    contactShadow: THREE.Mesh;
    renderer: THREE.WebGLRenderer;
    scene: THREE.Scene;
    camera: THREE.PerspectiveCamera;
    canvas: HTMLCanvasElement;
    /** 前の一枚を描いた時刻 (requestAnimationFrame の時刻、ミリ秒)。ループが止まると null。 */
    lastFrameAt: number | null;
    raf: number | null;
    resizeObserver: ResizeObserver | null;
    observedHost: HTMLElement | null;
    framing: AvatarFramingMode | null;
    size: { width: number; height: number };
    onContextLost: (event: Event) => void;
    // カメラの操作 (docs/intent/screen_avatar.md「カメラを回す・寄せる」)
    controls: OrbitControls;
    /** 距離の上下限と、回る中心を置いてよい範囲。骨の位置が読めるまでは null。 */
    orbit: AvatarOrbitLimits | null;
    /** 最初の構図に置いた後で、利用者がカメラを動かしたか。動かしていなければ、枠の大きさが
     * 変わったときに、大きさに合わせて最初の構図を計算し直す。 */
    userMoved: boolean;
    /** resetCamera の中でカメラを置き直している間は true (その間の 'change' は利用者の操作ではない)。 */
    placingCamera: boolean;
    /** 指が触れている pointer (pointerId → 触れた所)。ダブルタップの判定に使う。 */
    touchPresses: Map<number, PointerSample>;
    /** 指が二本以上触れた後、全部離れるまでは true (指二本の操作をタップと数えない)。 */
    touchMulti: boolean;
    /** 一つ前のタップ。 */
    lastTap: Tap | null;
    /** 指が触れている pointer の、いまの位置 (pointerId → clientX / clientY)。指二本の間を求めるのに使う。 */
    touchPoints: Map<number, { x: number; y: number }>;
    /** 指がちょうど二本触れている間の、前に見た二本の指の間の高さ (clientY)。指の本数が変わったら null。 */
    pinchMidY: number | null;
    /** 右ドラッグの最中なら、その pointer と、前に見た高さ (clientY)。 */
    verticalDrag: { pointerId: number; lastY: number } | null;
    /** 寄る先として前に決めた、ポインターの位置と、指している高さ。ホイールではポインターが
     * ほとんど動かない間 (keepsZoomAim)、指二本では本数が変わるまで、この高さを使い続ける。 */
    zoomAim: { pinch: boolean; x: number; y: number; pointedY: number | null } | null;
    /** OrbitControls が寄る・引くを受け付けてから、その update() が終わるまでの間だけ、
     * 指している高さを持つ (installCameraListeners)。 */
    zoomStep: { pointedY: number | null } | null;
    onControlsChange: () => void;
    onDoubleClick: (event: MouseEvent) => void;
    onPointerDown: (event: PointerEvent) => void;
    onPointerMove: (event: PointerEvent) => void;
    onPointerUp: (event: PointerEvent) => void;
    onPointerCancel: (event: PointerEvent) => void;
}

const borrowers = new Map<number, Borrower>();
let nextBorrowerId = 1;
let visibilityCounter = 0;
let holderId: number | null = null;
let entry: Entry | null = null;
/** 読み込めなかった URL と理由。同じ URL は、ページを開き直すまで読み直さない
 * (喋るたびに 100MB を読み直して、毎回同じ失敗をしないため)。VRM を入れ直すと URL の
 * `?v=` が変わるので、新しいファイルは読みに行く。 */
const failures = new Map<string, { reason: VrmAvatarFailure; detail?: string }>();
/** WebGL が使えないと分かったら、どの URL も試さない。 */
let webglUnavailable: { detail?: string } | null = null;
let documentListenerInstalled = false;

export function borrowRoomStage(onChange: (view: RoomStageView) => void): RoomStageLease {
    installDocumentListener();
    const id = nextBorrowerId++;
    borrowers.set(id, {
        id, onChange, lastView: null, avatarUrl: null, backgroundUrl: null,
        host: null, visible: false, visibleSince: 0, framing: 'upper', speaking: false, voiced: false,
    });
    return {
        update(state) {
            const b = borrowers.get(id);
            if (!b) return;
            if (state.visible && !b.visible) b.visibleSince = ++visibilityCounter;
            Object.assign(b, state);
            recompute();
        },
        release() {
            if (!borrowers.delete(id)) return;
            if (holderId === id) holderId = null;
            recompute();
        },
    };
}

function installDocumentListener() {
    if (documentListenerInstalled || typeof document === 'undefined') return;
    documentListenerInstalled = true;
    document.addEventListener('visibilitychange', () => {
        updateLoop();
        if (entry && document.visibilityState === 'visible') drawIfStopped(entry);
    });
}

/** 借り手の変化のたびに呼ぶ。持ち主を決め直し、必要なら VRM と 3D 背景を読み込み・捨て、
 * canvas を持ち主の枠へ移し、描画のループを動かすか止めるかを決め、借り手へ様子を知らせる。 */
function recompute() {
    const list = Array.from(borrowers.values());
    holderId = chooseAvatarHolder(list, holderId);
    const holder = holderId !== null ? borrowers.get(holderId) ?? null : null;

    if (holder && holder.visible && !webglUnavailable) {
        const wanted = (url: string | null) => (url && !failures.has(url) ? url : null);
        const avatarUrl = wanted(holder.avatarUrl);
        const backgroundUrl = wanted(holder.backgroundUrl);
        if (!entry && (avatarUrl || backgroundUrl)) entry = createEntry();
        if (entry && avatarUrl && entry.avatar?.url !== avatarUrl) {
            dropAvatar(entry);
            const slot: AvatarSlot = {
                ...newSlot(avatarUrl), vrm: null, bones: null, followers: [],
                time: 0, mouth: 0, blinkElapsed: null, blinkWait: nextBlinkDelaySec(Math.random()),
            };
            entry.avatar = slot;
            void loadAvatar(entry, slot);
        }
        if (entry && backgroundUrl && entry.background?.url !== backgroundUrl) {
            dropBackground(entry);
            const slot: BackgroundSlot = { ...newSlot(backgroundUrl), model: null };
            entry.background = slot;
            void loadBackground(entry, slot);
        }
    }

    if (entry) {
        const e = entry;
        // その URL の借り手が一人もいなければ、しばらく持ってから捨てる。
        keepOrDispose(e, 'avatar', list);
        keepOrDispose(e, 'background', list);
        if (!e.avatar && !e.background) {
            disposeEntry(e);
            entry = null;
        } else if (holder?.host) {
            let moved = false;
            if (e.canvas.parentElement !== holder.host) {
                holder.host.appendChild(e.canvas);
                moved = true;
            }
            observeHost(e, holder.host);
            const changed = present(e, holder);
            updateLoop();
            if (moved || changed) drawIfStopped(e);
        }
    }

    updateLoop();
    notifyAll();
}

function newSlot(url: string): Slot {
    return { url, status: 'loading', progress: null, abort: new AbortController(), disposeTimer: null };
}

function keepOrDispose(e: Entry, kind: 'avatar' | 'background', list: readonly Borrower[]) {
    const slot = e[kind];
    if (!slot) return;
    const uses = (b: Borrower) => (kind === 'avatar' ? b.avatarUrl : b.backgroundUrl) === slot.url;
    if (list.some(uses)) {
        if (slot.disposeTimer) clearTimeout(slot.disposeTimer);
        slot.disposeTimer = null;
    } else if (!slot.disposeTimer) {
        slot.disposeTimer = setTimeout(() => {
            slot.disposeTimer = null;
            if (entry !== e || e[kind] !== slot || Array.from(borrowers.values()).some(uses)) return;
            if (kind === 'avatar') dropAvatar(e); else dropBackground(e);
            recompute();
        }, VRM_KEEP_AFTER_RELEASE_MS);
    }
}

/** 持ち主に合わせて、scene に出す物・光・背景の色・カメラを決める。見た目が変わったら true。 */
function present(e: Entry, holder: Borrower): boolean {
    const avatar = e.avatar?.status === 'ready' && e.avatar.url === holder.avatarUrl ? e.avatar : null;
    const background = e.background?.status === 'ready' && e.background.url === holder.backgroundUrl ? e.background : null;
    const avatarChanged = avatar !== e.shownAvatar;
    const backgroundChanged = background !== e.shownBackground;
    const framingChanged = e.framing !== holder.framing;
    e.framing = holder.framing;
    if (!e.stale && !avatarChanged && !backgroundChanged && !framingChanged) return false;
    e.stale = false;
    e.shownAvatar = avatar;
    e.shownBackground = background;

    if (e.avatar?.vrm) e.avatar.vrm.scene.visible = !!avatar;
    if (e.background?.model) e.background.model.root.visible = !!background;
    const model = background?.model ?? null;
    e.renderer.setClearColor(model ? ROOM_CLEAR_COLOR : 0x000000, model ? 1 : 0);
    e.headlight.intensity = model?.hasLights ? HEADLIGHT_INTENSITY_WITH_ROOM_LIGHTS : HEADLIGHT_INTENSITY;
    attachHeadlight(e.headlight, avatar ? e.camera : e.roomCamera);
    e.contactShadow.visible = !!avatar && !!model;
    e.camera.far = model ? model.far : AVATAR_CAMERA_FAR;
    // 影の大きさは体の幅に合わせる。
    if (avatar?.bones) {
        const { hips, leftUpperArm, rightUpperArm } = avatar.bones;
        const width = leftUpperArm && rightUpperArm ? Math.abs(leftUpperArm.x - rightUpperArm.x) : 0.3;
        e.contactShadow.position.set(hips.x, CONTACT_SHADOW_HEIGHT, hips.z);
        e.contactShadow.scale.setScalar(Math.min(Math.max(width * 2.6, 0.3), 1.5));
    }

    if (!avatar) {
        e.controls.enabled = false;
        if (model) placeRoomCamera(e.roomCamera, model, e.size.width, e.size.height);
    } else if (avatarChanged || framingChanged) {
        // ペルソナか構図 ('upper' と 'full') が替わったら、利用者が動かしたカメラも最初の構図に戻す。
        resetCamera(e);
    } else {
        syncAspect(e);
    }
    return true;
}

function statusFor(b: Borrower, url: string | null, slot: Slot | null | undefined): VrmAvatarStatus {
    if (!url) return { phase: 'idle' };
    const failure = webglUnavailable
        ? { reason: 'webgl' as const, detail: webglUnavailable.detail }
        : failures.get(url);
    if (failure) return { phase: 'failed', reason: failure.reason, detail: failure.detail };
    if (b.id !== holderId || !slot || slot.url !== url) return { phase: 'idle' };
    return slot.status === 'loading' ? { phase: 'loading', progress: slot.progress } : { phase: 'ready' };
}

function viewFor(b: Borrower): RoomStageView {
    const attached = !!entry && b.id === holderId && !!b.host && entry.canvas.parentElement === b.host;
    return {
        avatarShown: attached && !!entry?.shownAvatar,
        roomShown: attached && !!entry?.shownBackground,
        avatar: statusFor(b, b.avatarUrl, entry?.avatar),
        background: statusFor(b, b.backgroundUrl, entry?.background),
    };
}

function sameStatus(a: VrmAvatarStatus, b: VrmAvatarStatus): boolean {
    if (a.phase === 'loading' && b.phase === 'loading') return a.progress === b.progress;
    if (a.phase === 'failed' && b.phase === 'failed') return a.reason === b.reason && a.detail === b.detail;
    return a.phase === b.phase;
}

function notifyAll() {
    for (const b of Array.from(borrowers.values())) {
        const view = viewFor(b);
        const last = b.lastView;
        if (last && last.avatarShown === view.avatarShown && last.roomShown === view.roomShown
            && sameStatus(last.avatar, view.avatar) && sameStatus(last.background, view.background)) continue;
        b.lastView = view;
        b.onChange(view);
    }
}

const AVATAR_CAMERA_FAR = 50;
/** 足元の影を、床からどれだけ浮かせるか (床の面と重なってちらつかないように)。 */
const CONTACT_SHADOW_HEIGHT = 0.004;

function createEntry(): Entry | null {
    let renderer: THREE.WebGLRenderer;
    try {
        renderer = new THREE.WebGLRenderer({ alpha: true, antialias: true, premultipliedAlpha: true });
    } catch (err) {
        webglUnavailable = { detail: err instanceof Error ? err.message : undefined };
        return null;
    }
    renderer.setClearColor(0x000000, 0);
    renderer.setPixelRatio(avatarPixelRatio(typeof window !== 'undefined' ? window.devicePixelRatio : 1));
    const canvas = renderer.domElement;
    canvas.style.width = '100%';
    canvas.style.height = '100%';
    canvas.style.display = 'block';

    const scene = new THREE.Scene();
    const camera = new THREE.PerspectiveCamera(AVATAR_CAMERA_FOV_DEG, 1, 0.05, AVATAR_CAMERA_FAR);
    camera.position.set(0, 1.3, 3);
    const roomCamera = new THREE.PerspectiveCamera(ROOM_DEFAULT_VIEW.fovDeg, 1, 0.05, AVATAR_CAMERA_FAR);
    const headlight = createHeadlight();
    attachHeadlight(headlight, camera);
    const contactShadow = createContactShadow();
    contactShadow.visible = false;
    scene.add(camera, roomCamera, contactShadow);

    const controls = createControls(camera, canvas);

    const e: Entry = {
        avatar: null, background: null, shownAvatar: null, shownBackground: null, stale: false,
        renderer, scene, camera, roomCamera, headlight, contactShadow, canvas,
        lastFrameAt: null, raf: null, resizeObserver: null, observedHost: null,
        framing: null, size: { width: 0, height: 0 },
        onContextLost: () => {},
        controls, orbit: null, userMoved: false, placingCamera: false,
        touchPresses: new Map(), touchMulti: false, lastTap: null,
        touchPoints: new Map(), pinchMidY: null, verticalDrag: null, zoomAim: null, zoomStep: null,
        onControlsChange: () => {},
        onDoubleClick: () => {},
        onPointerDown: () => {},
        onPointerMove: () => {},
        onPointerUp: () => {},
        onPointerCancel: () => {},
    };
    // GPU のメモリが足りずに描画が失われたのなら、多く使っているのはたいてい 3D 背景なので、
    // まず背景だけをあきらめて作り直す。背景が無いのに失われたら、VRM をあきらめる。
    e.onContextLost = (event: Event) => {
        event.preventDefault();
        if (entry !== e) return;
        const lost = e.background ?? e.avatar;
        if (lost) failures.set(lost.url, { reason: 'contextLost' });
        disposeEntry(e);
        entry = null;
        recompute();
    };
    canvas.addEventListener('webglcontextlost', e.onContextLost);
    installCameraListeners(e);
    return e;
}

/** 見ている側を照らす光。three-vrm の例と同じ明るさの平行光。MToon の影の色は VRM の側に入っている。 */
function createHeadlight(): THREE.DirectionalLight {
    const light = new THREE.DirectionalLight(0xffffff, HEADLIGHT_INTENSITY);
    light.position.set(1, 1, 1).normalize();
    return light;
}

/** 光をカメラの子にして、カメラと一緒に回す (後ろへ回っても、見ている側が照らされる)。
 * 光の向きは、光の位置から光の target へ向かう向きで、どちらもカメラから見た座標で置く。
 * 最初の構図のカメラは回転していない (正面から水平に向いている) ので、カメラから見た
 * (1, 1, 1) は、world の (1, 1, 1) と同じ向きになる。 */
function attachHeadlight(light: THREE.DirectionalLight, camera: THREE.Camera) {
    if (light.parent !== camera) camera.add(light, light.target);
}

/** 足元の丸い影。中心が濃く、外へ向けて薄くなる絵を、床に寝かせた一辺 1m の板に貼る。 */
function createContactShadow(): THREE.Mesh {
    const canvas = document.createElement('canvas');
    canvas.width = canvas.height = 128;
    const g = canvas.getContext('2d');
    if (g) {
        const gradient = g.createRadialGradient(64, 64, 0, 64, 64, 64);
        gradient.addColorStop(0, 'rgba(0, 0, 0, 0.75)');
        gradient.addColorStop(0.45, 'rgba(0, 0, 0, 0.42)');
        gradient.addColorStop(1, 'rgba(0, 0, 0, 0)');
        g.fillStyle = gradient;
        g.fillRect(0, 0, 128, 128);
    }
    const shadow = new THREE.Mesh(
        new THREE.PlaneGeometry(1, 1),
        new THREE.MeshBasicMaterial({ map: new THREE.CanvasTexture(canvas), transparent: true, depthWrite: false }),
    );
    shadow.rotation.x = -Math.PI / 2;
    return shadow;
}

/** canvas の上の操作でカメラを動かす OrbitControls を作る。骨の位置が読めて最初の構図に
 * 置くまでは、操作を受けない (enabled = false)。OrbitControls が受け持つのは、次の二つだけ。
 * - 回す: 左ドラッグ / 指一本。縦は ORBIT_MIN_POLAR_RAD から ORBIT_MAX_POLAR_RAD まで。
 * - 寄る・引く: ホイール / 指二本で広げる・つまむ。OrbitControls はカメラを回る中心へまっすぐ
 *   近づけ・遠ざけるだけにして (zoomToCursor = false)、回る中心の高さを指している高さへ動かすのは
 *   installCameraListeners でする。
 * 右ドラッグと指二本のドラッグで回る中心を上下に動かすのも、installCameraListeners でする。
 * OrbitControls のパン (enablePan) は使わない。中ボタン・Ctrl などを押しながらのドラッグは何もしない。
 * ホイールは OrbitControls が preventDefault するので、canvas の上では右サイドバーもページも
 * スクロールしない。指の操作も、OrbitControls が canvas に touch-action: none を付けるので、
 * canvas の上からはページをスクロールしない。右クリックのメニューは、OrbitControls が
 * contextmenu を preventDefault するので、操作を受けている間 (enabled) は canvas の上に出ない。 */
function createControls(camera: THREE.PerspectiveCamera, canvas: HTMLCanvasElement): OrbitControls {
    const controls = new OrbitControls(camera, canvas);
    // OrbitControls は作った時点で、カメラを target (原点) へ向ける。読み込みの前の向き
    // (正面から水平) を変えないよう、target をカメラの正面に置き直す。
    controls.target.set(camera.position.x, camera.position.y, 0);
    controls.update();
    controls.enabled = false;
    controls.enablePan = false;
    controls.mouseButtons = { LEFT: THREE.MOUSE.ROTATE, MIDDLE: null, RIGHT: null };
    controls.touches = { ONE: THREE.TOUCH.ROTATE, TWO: THREE.TOUCH.DOLLY_PAN };
    // ポインターへ寄る OrbitControls の仕組み (zoomToCursor) は、カメラの向きを変えずに、指した所を
    // 画面の同じ位置に留めたまま寄るので、枠の上の端の近くにある顔を指して寄っても、いちばん寄った
    // ときに顔が真ん中へ来ない (胸やお腹が真ん中に来る)。だから使わない。
    controls.zoomToCursor = false;
    controls.minPolarAngle = ORBIT_MIN_POLAR_RAD;
    controls.maxPolarAngle = ORBIT_MAX_POLAR_RAD;
    // 指を離した後も少しだけ動き続けて止まる。描画のループの中で controls.update() を呼ぶ。
    controls.enableDamping = true;
    controls.dampingFactor = 0.15;
    // canvas の上のカーソルを、つかむ形 (ドラッグ中はつかんでいる形) にする。
    controls.cursorStyle = 'grab';
    return controls;
}

/** OrbitControls (three 0.187.0) の内部のメソッド `_updateZoomParameters(x, y)` の形。型の定義
 * (@types/three) には載っていない。 */
type OrbitControlsZoomHook = { _updateZoomParameters: (x: number, y: number) => void };

/** カメラの操作にかかわる聞き手を付ける。
 * - 'change' (OrbitControls がカメラを動かしたとき): 回る中心を体の範囲へ押し戻し、
 *   利用者が動かしたことを覚える。
 * - 寄る・引く (ホイール / 指二本で広げる・つまむ): OrbitControls がカメラを回る中心へまっすぐ
 *   近づけ・遠ざけた後で、回る中心の高さを動かす (zoomTargetHeight)。寄ったときは、ポインター
 *   (指二本なら二本の指の間) が指している高さ (pointedHeightOnBodyPlane) へ近づけ、いちばん寄った
 *   距離でその高さが枠の真ん中に来る。引いたときは 'full' の構図の高さへ戻していき、いちばん
 *   引いた距離で全身の構図の高さに戻る。カメラも同じだけ上下に動かして、カメラから回る中心への
 *   向きと距離を保つ。
 * - 右ドラッグと、指二本のドラッグ (二本の指の間の動き): 回る中心とカメラを、上下にだけ動かす
 *   (dragTargetHeightDelta)。ポインターを下へ動かすと、映っているペルソナも下へ動く。横の動きは使わない。
 *   指二本では、広げる・つまむと同時に効く。
 * - ダブルクリック (マウス) と、指の短いタップ二回: 最初の構図に戻す。
 *
 * 寄る・引くの後で高さを動かすために、OrbitControls (three 0.187.0) の中に二か所手を入れる。
 * - 内部のメソッド `_updateZoomParameters(x, y)` を、このインスタンスだけ差し替える。OrbitControls は
 *   これを、ホイールでは寄る・引くの直前に (x, y はホイールの clientX / clientY)、指二本では
 *   広げる・つまむの直前に (x, y は二本の指の間の pageX / pageY) 呼ぶ。元のメソッドは
 *   zoomToCursor が false なら何もしないので、差し替えても OrbitControls の動きは変わらない。
 *   指二本のときは、page の座標ではなく、こちらで覚えている指の位置 (touchPoints の clientX / clientY)
 *   から二本の指の間を求める。
 * - `update()` を、このインスタンスだけ包む。寄る・引くは update() の中で距離に反映されるので、
 *   update() の前と後の距離を比べて、高さを動かす。
 * three を上げるときは、OrbitControls.js の `_updateZoomParameters` を呼ぶ所 (`_handleMouseWheel`・
 * `_handleTouchMoveDolly`) と、`update()` の中で寄る・引くを距離に反映する所が変わっていないかを確かめる。 */
function installCameraListeners(e: Entry) {
    const controls = e.controls;
    (controls as unknown as OrbitControlsZoomHook)._updateZoomParameters = (x: number, y: number) => {
        if (!e.orbit) return;
        const pinch = e.touchPoints.size >= 2;
        const point = pinch ? touchMidpoint(e) : { x, y };
        if (!point) return;
        let aim = e.zoomAim;
        if (!aim || aim.pinch !== pinch || (!pinch && !keepsZoomAim(aim, point))) {
            aim = { pinch, x: point.x, y: point.y, pointedY: pointedHeightAt(e, e.orbit, point) };
            e.zoomAim = aim;
        }
        e.zoomStep = { pointedY: aim.pointedY };
    };
    const originalUpdate = controls.update.bind(controls);
    // 3D 背景があるときは、カメラを床より下へ行かせない。どこまで下げられるかは、回る中心の高さと
    // 距離で変わるので、毎回決め直す。
    const limitToFloor = () => {
        controls.maxPolarAngle = e.shownBackground
            ? maxPolarAboveFloor(controls.target.y, cameraDistance(e))
            : ORBIT_MAX_POLAR_RAD;
    };
    controls.update = (deltaTime?: number | null): boolean => {
        limitToFloor();
        const step = e.zoomStep;
        e.zoomStep = null;
        const before = step ? cameraDistance(e) : 0;
        const changed = originalUpdate(deltaTime);
        if (step && e.orbit) {
            const target = controls.target;
            const y = zoomTargetHeight({
                currentY: target.y,
                prevDistance: before,
                newDistance: cameraDistance(e),
                minDistance: e.orbit.minDistance,
                maxDistance: e.orbit.maxDistance,
                pointedY: step.pointedY,
                fullTargetY: e.orbit.fullTargetY,
            });
            shiftTargetHeight(e, e.orbit, y - target.y);
        }
        // 引いたり、中心の高さが動いたりした後の位置で、もう一度確かめる。
        if (e.shownBackground) {
            limitToFloor();
            if (controls.getPolarAngle() > controls.maxPolarAngle + 1e-6) originalUpdate(0);
        }
        return changed;
    };

    e.onControlsChange = () => {
        if (e.orbit) keepTargetInBounds(e, e.orbit);
        if (!e.placingCamera) e.userMoved = true;
    };
    e.onDoubleClick = (event: MouseEvent) => {
        if (!e.controls.enabled) return;
        event.preventDefault();
        resetCamera(e);
    };
    e.onPointerDown = (event: PointerEvent) => {
        // 回したり上下に動かしたりすると、ポインターの下に映るものが変わるので、寄る先は決め直す。
        e.zoomAim = null;
        if (event.pointerType !== 'touch') {
            if (event.button === 2 && e.controls.enabled) {
                e.verticalDrag = { pointerId: event.pointerId, lastY: event.clientY };
            }
            return;
        }
        e.touchPoints.set(event.pointerId, { x: event.clientX, y: event.clientY });
        e.pinchMidY = null;
        e.touchPresses.set(event.pointerId, { timeMs: event.timeStamp, x: event.clientX, y: event.clientY });
        if (e.touchPresses.size > 1) {
            e.touchMulti = true;
            e.lastTap = null;
        }
    };
    // canvas の上の pointermove は、document で聞いている OrbitControls より先に届く。だから
    // 指二本のときは、OrbitControls が広げる・つまむを受け付ける (_updateZoomParameters) 前に、
    // touchPoints がもう今の位置になっている。
    e.onPointerMove = (event: PointerEvent) => {
        if (event.pointerType === 'touch') {
            if (!e.touchPoints.has(event.pointerId)) return;
            e.touchPoints.set(event.pointerId, { x: event.clientX, y: event.clientY });
            if (e.touchPoints.size !== 2) return;
            const mid = touchMidpoint(e);
            if (!mid) return;
            if (e.pinchMidY !== null && e.controls.enabled) moveTargetByDrag(e, mid.y - e.pinchMidY);
            e.pinchMidY = mid.y;
            return;
        }
        const drag = e.verticalDrag;
        if (!drag || drag.pointerId !== event.pointerId) return;
        // 右ボタンだけ先に離した (左ボタンはまだ押している) ときは、pointerup が来ないので、ここで終える。
        if ((event.buttons & 2) === 0 || !e.controls.enabled) {
            e.verticalDrag = null;
            return;
        }
        moveTargetByDrag(e, event.clientY - drag.lastY);
        drag.lastY = event.clientY;
    };
    e.onPointerUp = (event: PointerEvent) => {
        if (event.pointerType !== 'touch') {
            if (e.verticalDrag?.pointerId === event.pointerId) e.verticalDrag = null;
            return;
        }
        e.touchPoints.delete(event.pointerId);
        e.pinchMidY = null;
        e.zoomAim = null;
        const down = e.touchPresses.get(event.pointerId);
        e.touchPresses.delete(event.pointerId);
        if (down && !e.touchMulti) {
            const tap = tapFromPress(down, { timeMs: event.timeStamp, x: event.clientX, y: event.clientY });
            if (tap && isDoubleTap(e.lastTap, tap)) {
                e.lastTap = null;
                if (e.controls.enabled) resetCamera(e);
            } else {
                e.lastTap = tap;
            }
        }
        if (e.touchPresses.size === 0) e.touchMulti = false;
    };
    e.onPointerCancel = (event: PointerEvent) => {
        if (event.pointerType !== 'touch') {
            if (e.verticalDrag?.pointerId === event.pointerId) e.verticalDrag = null;
            return;
        }
        e.touchPoints.delete(event.pointerId);
        e.pinchMidY = null;
        e.zoomAim = null;
        e.touchPresses.delete(event.pointerId);
        e.lastTap = null;
        if (e.touchPresses.size === 0) e.touchMulti = false;
    };
    e.controls.addEventListener('change', e.onControlsChange);
    e.canvas.addEventListener('dblclick', e.onDoubleClick);
    e.canvas.addEventListener('pointerdown', e.onPointerDown);
    e.canvas.addEventListener('pointermove', e.onPointerMove);
    e.canvas.addEventListener('pointerup', e.onPointerUp);
    e.canvas.addEventListener('pointercancel', e.onPointerCancel);
}

function removeCameraListeners(e: Entry) {
    e.controls.removeEventListener('change', e.onControlsChange);
    e.canvas.removeEventListener('dblclick', e.onDoubleClick);
    e.canvas.removeEventListener('pointerdown', e.onPointerDown);
    e.canvas.removeEventListener('pointermove', e.onPointerMove);
    e.canvas.removeEventListener('pointerup', e.onPointerUp);
    e.canvas.removeEventListener('pointercancel', e.onPointerCancel);
}

function cameraDistance(e: Entry): number {
    return e.camera.position.distanceTo(e.controls.target);
}

/** 触れている指のうち、最初の二本の間 (clientX / clientY)。二本に足りなければ null。 */
function touchMidpoint(e: Entry): { x: number; y: number } | null {
    const points = Array.from(e.touchPoints.values());
    if (points.length < 2) return null;
    return { x: (points[0].x + points[1].x) / 2, y: (points[0].y + points[1].y) / 2 };
}

const _aimDirection = new THREE.Vector3();
const _viewDirection = new THREE.Vector3();
/** canvas の上の点 point (clientX / clientY) が指している高さ (pointedHeightOnBodyPlane)。
 * 決められないときは null。 */
function pointedHeightAt(e: Entry, orbit: AvatarOrbitLimits, point: { x: number; y: number }): number | null {
    const rect = e.canvas.getBoundingClientRect();
    if (!(rect.width > 0) || !(rect.height > 0)) return null;
    const ndcX = ((point.x - rect.left) / rect.width) * 2 - 1;
    const ndcY = -((point.y - rect.top) / rect.height) * 2 + 1;
    const camera = e.camera;
    camera.updateMatrixWorld();
    _aimDirection.set(ndcX, ndcY, 0.5).unproject(camera).sub(camera.position);
    _viewDirection.copy(e.controls.target).sub(camera.position);
    const p = camera.position;
    return pointedHeightOnBodyPlane(
        { x: p.x, y: p.y, z: p.z },
        { x: _aimDirection.x, y: _aimDirection.y, z: _aimDirection.z },
        { x: _viewDirection.x, y: _viewDirection.y, z: _viewDirection.z },
        orbit.targetBounds,
    );
}

/** 右ドラッグ・指二本のドラッグの縦の動き dyPx (CSS の px、下向きが正) で、回る中心とカメラを上下に動かす。 */
function moveTargetByDrag(e: Entry, dyPx: number) {
    const orbit = e.orbit;
    if (!orbit || dyPx === 0) return;
    const height = e.canvas.clientHeight || e.size.height;
    shiftTargetHeight(e, orbit, dragTargetHeightDelta(dyPx, height, cameraDistance(e), AVATAR_CAMERA_FOV_DEG));
    e.userMoved = true;
}

/** 回る中心 (controls.target) とカメラを、同じだけ上下に動かす (カメラから中心への向きと距離は
 * 変わらない)。動かした後で、中心を体の範囲へ押し戻す。 */
function shiftTargetHeight(e: Entry, orbit: AvatarOrbitLimits, dy: number) {
    if (!(dy !== 0) || !Number.isFinite(dy)) return;
    e.controls.target.y += dy;
    e.camera.position.y += dy;
    keepTargetInBounds(e, orbit);
}

/** 回る中心 (controls.target) が体の範囲の外へ出ていたら、範囲の中へ押し戻す。カメラも同じだけ
 * 動かして、カメラから中心への向きと距離を保つ (向きを変えずに、横へずらして戻す)。 */
const _clampShift = new THREE.Vector3();
function keepTargetInBounds(e: Entry, orbit: AvatarOrbitLimits) {
    const target = e.controls.target;
    const clamped = clampOrbitTarget({ x: target.x, y: target.y, z: target.z }, orbit.targetBounds);
    if (clamped.x === target.x && clamped.y === target.y && clamped.z === target.z) return;
    _clampShift.set(clamped.x - target.x, clamped.y - target.y, clamped.z - target.z);
    target.add(_clampShift);
    e.camera.position.add(_clampShift);
    e.camera.lookAt(target);
}

function applyOrbitLimits(e: Entry, orbit: AvatarOrbitLimits) {
    e.orbit = orbit;
    e.controls.minDistance = orbit.minDistance;
    e.controls.maxDistance = orbit.maxDistance;
}

/** 読み込みの失敗。画面に出す理由 (VrmAvatarFailure) を持つ。 */
class LoadFailure extends Error {
    constructor(readonly reason: VrmAvatarFailure, readonly detail?: string) {
        super(detail ?? reason);
    }
}

async function fetchModel(url: string, signal: AbortSignal | undefined, onProgress: (percent: number) => void): Promise<ArrayBuffer> {
    try {
        const res = await fetch(url, { signal });
        if (!res.ok) throw new LoadFailure('http', String(res.status));
        return await readWithProgress(res, onProgress);
    } catch (err) {
        if (err instanceof LoadFailure) throw err;
        throw new LoadFailure('network', err instanceof Error ? err.message : undefined);
    }
}

function progressReporter(slot: Slot): (percent: number) => void {
    return percent => {
        slot.progress = percent;
        notifyAll();
    };
}

async function loadAvatar(e: Entry, slot: AvatarSlot) {
    const current = () => entry === e && e.avatar === slot;
    let vrm: VRM | undefined;
    let gltf: GLTF;
    try {
        const buffer = await fetchModel(slot.url, slot.abort.signal, progressReporter(slot));
        if (!current()) return;
        const loader = new GLTFLoader();
        loader.register(parser => new VRMLoaderPlugin(parser));
        gltf = await loader.parseAsync(buffer, '');
        vrm = gltf.userData.vrm as VRM | undefined;
        if (!vrm) {
            VRMUtils.deepDispose(gltf.scene);
            throw new LoadFailure('notVrm');
        }
        if (!current()) {
            VRMUtils.deepDispose(vrm.scene);
            return;
        }
        // three-vrm の例と同じ下ごしらえ: 使われていない頂点を外し、スケルトンをまとめ、
        // VRM 0.x を VRM 1.0 と同じ向き (正面が +Z) へ回す。
        VRMUtils.removeUnnecessaryVertices(gltf.scene);
        VRMUtils.combineSkeletons(gltf.scene);
        VRMUtils.rotateVRM0(vrm);
        vrm.scene.traverse(obj => { obj.frustumCulled = false; });
        vrm.scene.visible = false;
        e.scene.add(vrm.scene);
        // 組は、まだ読み込んだままの rest の姿勢のうちに作る (applyRestPose より前)。
        slot.followers = buildFollowerBones(vrm, gltf);
        applyRestPose(vrm);
        vrm.scene.updateMatrixWorld(true);
        slot.bones = readBonePositions(vrm);
        if (vrm.lookAt) vrm.lookAt.target = e.camera;
        // 最初の一枚を描く前に、ばね (spring bone) を立ち姿に落ち着かせる。毎フレームと同じ順で
        // 呼ぶ (updateVrm)。そうしないと、最初の一枚だけ服の armature が rest の姿勢で出る。
        updateVrm(slot, vrm, 0);
    } catch (err) {
        // slot.vrm はまだ入れていないので、ここで片付ける (failSlot は slot.vrm だけを片付ける)。
        if (vrm) {
            vrm.scene.removeFromParent();
            VRMUtils.deepDispose(vrm.scene);
        }
        if (current()) failSlot(e, slot, err);
        return;
    }

    slot.vrm = vrm;
    slot.status = 'ready';
    recompute();
}

async function loadBackground(e: Entry, slot: BackgroundSlot) {
    const current = () => entry === e && e.background === slot;
    try {
        const buffer = await fetchModel(slot.url, slot.abort.signal, progressReporter(slot));
        if (!current()) return;
        const model = await parseRoom(buffer);
        if (!current()) {
            VRMUtils.deepDispose(model.root);
            return;
        }
        slot.model = model;
        sharpenTextures(model, e.renderer);
        model.root.visible = false;
        e.scene.add(model.root);
        slot.status = 'ready';
    } catch (err) {
        if (current()) failSlot(e, slot, err);
        return;
    }
    recompute();
}

/** GLB の node の名前。GLTFLoader は obj.name を書き換えることがあり、元の名前は userData.name に入る。 */
function gltfNodeName(obj: THREE.Object3D): string {
    return typeof obj.userData.name === 'string' ? obj.userData.name : obj.name;
}

function findByGltfName(root: THREE.Object3D, name: string): THREE.Object3D | null {
    let found: THREE.Object3D | null = null;
    root.traverse(obj => { if (!found && gltfNodeName(obj) === name) found = obj; });
    return found;
}

/** 3D 背景の GLB を読み、Anchor_Stand が原点に来て +Z を向くように置く
 * (docs/intent/screen_avatar.md「ペルソナを部屋に馴染ませる」)。 */
async function parseRoom(buffer: ArrayBuffer): Promise<RoomModel> {
    const gltf = await new GLTFLoader().parseAsync(buffer, '');
    try {
        return buildRoom(gltf);
    } catch (err) {
        VRMUtils.deepDispose(gltf.scene);
        throw err;
    }
}

function buildRoom(gltf: GLTF): RoomModel {
    const root = new THREE.Group();
    root.add(gltf.scene);

    // 印の座標は GLB の座標なので、部屋をずらした後の行列で写す。
    const anchor = findByGltfName(gltf.scene, 'Anchor_Stand');
    if (anchor) {
        root.updateMatrixWorld(true);
        const position = anchor.getWorldPosition(new THREE.Vector3());
        // 体の向きは、床の上での向き (Y 軸まわり) だけを使う。
        const front = new THREE.Vector3(0, 0, 1).applyQuaternion(anchor.getWorldQuaternion(new THREE.Quaternion()));
        const yaw = Math.hypot(front.x, front.z) > 1e-6 ? Math.atan2(front.x, front.z) : 0;
        root.rotation.y = -yaw;
        root.position.copy(position).negate().applyAxisAngle(new THREE.Vector3(0, 1, 0), -yaw);
    }
    root.updateMatrixWorld(true);

    const model: RoomModel = {
        root, hideable: [], hasLights: false, reference: null, far: AVATAR_CAMERA_FAR,
    };
    gltf.scene.traverse(obj => {
        if ((obj as THREE.Light).isLight) model.hasLights = true;
        const planes = parseHidePlanes(obj.userData[HIDE_WHEN_CAMERA_BEYOND]).map(plane => {
            const point = new THREE.Vector3(plane.point.x, plane.point.y, plane.point.z).applyMatrix4(root.matrixWorld);
            const outward = new THREE.Vector3(plane.outward.x, plane.outward.y, plane.outward.z).transformDirection(root.matrixWorld);
            return { point: { x: point.x, y: point.y, z: point.z }, outward: { x: outward.x, y: outward.y, z: outward.z } };
        });
        const mark: unknown = obj.userData[HIDE_WHEN_BLOCKING_PERSONA];
        const cells = mark === true || mark === 1 ? occupiedCells(obj) : null;
        if (planes.length > 0 || cells) model.hideable.push({ node: obj, planes, cells });
    });

    // 広い景色が、遠くで切り取られないようにする。
    const size = new THREE.Box3().setFromObject(gltf.scene).getSize(new THREE.Vector3()).length();
    model.far = Math.min(Math.max(AVATAR_CAMERA_FAR, size * 2), 2000);

    let camera: THREE.PerspectiveCamera | null = null;
    findByGltfName(gltf.scene, 'ReferenceCamera')?.traverse(obj => {
        if (!camera && (obj as THREE.PerspectiveCamera).isPerspectiveCamera) camera = obj as THREE.PerspectiveCamera;
    });
    const reference = camera as THREE.PerspectiveCamera | null;
    if (reference) {
        const offset = reference.userData.viewOffset as { x?: unknown; y?: unknown } | undefined;
        const finite = (v: unknown) => (typeof v === 'number' && Number.isFinite(v) ? v : 0);
        // GLTFLoader は、縦横比の書かれていないカメラを 1 (正方形) として読む。
        const cameras: unknown = gltf.parser.json?.cameras;
        const aspectMissing = reference.aspect === 1 && Array.isArray(cameras)
            && cameras.some((c: { perspective?: { aspectRatio?: number } } | null) => c?.perspective && !c.perspective.aspectRatio);
        model.reference = {
            position: reference.getWorldPosition(new THREE.Vector3()),
            quaternion: reference.getWorldQuaternion(new THREE.Quaternion()),
            fovDeg: reference.fov,
            aspect: aspectMissing ? 16 / 9 : reference.aspect,
            viewOffset: { x: finite(offset?.x), y: finite(offset?.y) },
        };
    }
    return model;
}

/** node とその子の、形のある所の升目 (addTriangleCells)。 */
function occupiedCells(node: THREE.Object3D): Set<number> {
    const cells = new Set<number>();
    const corners = [new THREE.Vector3(), new THREE.Vector3(), new THREE.Vector3()];
    node.traverse(obj => {
        const mesh = obj as THREE.Mesh;
        const position = mesh.isMesh ? mesh.geometry.getAttribute('position') : null;
        if (!position) return;
        const index = mesh.geometry.getIndex();
        const count = index ? index.count : position.count;
        for (let i = 0; i + 2 < count; i += 3) {
            corners.forEach((corner, k) => corner
                .fromBufferAttribute(position, index ? index.getX(i + k) : i + k)
                .applyMatrix4(mesh.matrixWorld));
            addTriangleCells(cells, corners[0], corners[1], corners[2]);
        }
    });
    return cells;
}

/** 床や壁の絵が、斜めから見てもぼやけないようにする。 */
function sharpenTextures(model: RoomModel, renderer: THREE.WebGLRenderer) {
    const anisotropy = Math.min(8, renderer.capabilities.getMaxAnisotropy());
    model.root.traverse(obj => {
        const material = (obj as THREE.Mesh).material;
        for (const m of Array.isArray(material) ? material : [material]) {
            const map = (m as THREE.MeshBasicMaterial | undefined)?.map;
            if (map) map.anisotropy = anisotropy;
        }
    });
}

/** 3D の部屋を、決まった向きから描くカメラを置く。ReferenceCamera が無ければ、部屋全体が入る位置。 */
function placeRoomCamera(camera: THREE.PerspectiveCamera, model: RoomModel, width: number, height: number) {
    if (!(width > 0) || !(height > 0)) return;
    camera.aspect = width / height;
    camera.far = model.far;
    const reference = model.reference;
    if (reference) {
        const view = coverReferenceView(reference.fovDeg, reference.aspect, reference.viewOffset, width, height);
        camera.fov = view.fovDeg;
        camera.position.copy(reference.position);
        camera.quaternion.copy(reference.quaternion);
        camera.setViewOffset(width, height, view.offsetX, view.offsetY, width, height);
    } else {
        const { position, target, fovDeg } = ROOM_DEFAULT_VIEW;
        camera.fov = fovDeg;
        camera.clearViewOffset();
        camera.position.set(position.x, position.y, position.z);
        camera.lookAt(target.x, target.y, target.z);
    }
    camera.updateProjectionMatrix();
    camera.updateMatrixWorld(true);
}

/** カメラが印の面より外にある物と、ペルソナの体を隠している家具を描かず、そうでなくなった物を出す。
 * body は、部屋の中に 3D のペルソナがいないとき null。 */
function hideWhatBlocks(model: RoomModel, camera: THREE.Camera, body: BodyExtent | null) {
    for (const { node, planes, cells } of model.hideable) {
        node.visible = !isBeyondAnyPlane(camera.position, planes)
            && !(cells && body && blocksBody(cells, camera.position, body));
    }
}

/** 3D の部屋だけを、誰もいない部屋を描くときと同じ向きから一枚の絵に写す
 * (Building の設定画面の「3D の部屋を写した絵を、内装画像にする」)。ルームビューがその部屋を
 * もう読み込んであればそれを使い、無ければこの一枚のためだけに読み込んで、すぐ捨てる。 */
export async function captureRoomImage(url: string): Promise<Blob> {
    const e = entry;
    const loaded = e?.background?.url === url ? e.background.model : null;
    if (e && loaded) {
        // 部屋だけを出して写し、すぐ元に戻す。写す所まではこの場で終わるので、画面には映らない。
        const { width, height } = e.size;
        const avatarScene = e.shownAvatar?.vrm?.scene;
        const shadowVisible = e.contactShadow.visible;
        const rootVisible = loaded.root.visible;
        if (avatarScene) avatarScene.visible = false;
        e.contactShadow.visible = false;
        loaded.root.visible = true;
        try {
            return photographRoom(e.renderer, e.scene, loaded, e.headlight);
        } finally {
            if (avatarScene) avatarScene.visible = true;
            e.contactShadow.visible = shadowVisible;
            loaded.root.visible = rootVisible;
            const shown = e.shownBackground?.model;
            e.renderer.setPixelRatio(avatarPixelRatio(window.devicePixelRatio));
            if (width > 0 && height > 0) e.renderer.setSize(width, height, false);
            e.renderer.setClearColor(shown ? ROOM_CLEAR_COLOR : 0x000000, shown ? 1 : 0);
            e.headlight.intensity = shown?.hasLights ? HEADLIGHT_INTENSITY_WITH_ROOM_LIGHTS : HEADLIGHT_INTENSITY;
            attachHeadlight(e.headlight, e.shownAvatar ? e.camera : e.roomCamera);
            if (e.size.width > 0 && (e.shownAvatar || e.shownBackground)) draw(e);
        }
    }

    const model = await parseRoom(await fetchModel(url, undefined, () => {}));
    let renderer: THREE.WebGLRenderer | null = null;
    try {
        renderer = new THREE.WebGLRenderer({ antialias: true });
        sharpenTextures(model, renderer);
        const scene = new THREE.Scene();
        scene.add(model.root);
        return await photographRoom(renderer, scene, model, createHeadlight());
    } finally {
        VRMUtils.deepDispose(model.root);
        renderer?.dispose();
        renderer?.forceContextLoss();
    }
}

/** scene に出ている部屋を描き、canvas の中身を絵にする。描くのと写す (toBlob が canvas の中身を
 * 取る) のは、この関数を呼んだその場で終わる。返す Promise は、絵のファイルができるのを待つだけ。 */
function photographRoom(
    renderer: THREE.WebGLRenderer, scene: THREE.Scene, model: RoomModel, headlight: THREE.DirectionalLight,
): Promise<Blob> {
    const aspect = Math.min(Math.max(model.reference?.aspect ?? 16 / 9, 0.5), 2.5);
    const width = ROOM_IMAGE_WIDTH;
    const height = Math.round(width / aspect);
    const camera = new THREE.PerspectiveCamera(ROOM_DEFAULT_VIEW.fovDeg, aspect, 0.05, model.far);
    placeRoomCamera(camera, model, width, height);
    headlight.intensity = model.hasLights ? HEADLIGHT_INTENSITY_WITH_ROOM_LIGHTS : HEADLIGHT_INTENSITY;
    attachHeadlight(headlight, camera);
    scene.add(camera);
    renderer.setPixelRatio(1);
    renderer.setSize(width, height, false);
    renderer.setClearColor(ROOM_CLEAR_COLOR, 1);
    hideWhatBlocks(model, camera, null);
    renderer.render(scene, camera);
    scene.remove(camera);
    return new Promise((resolve, reject) => {
        renderer.domElement.toBlob(
            blob => (blob ? resolve(blob) : reject(new Error('The canvas could not be turned into an image'))),
            'image/jpeg', 0.92,
        );
    });
}

async function readWithProgress(res: Response, onProgress: (percent: number) => void): Promise<ArrayBuffer> {
    const total = Number(res.headers.get('content-length')) || 0;
    if (!res.body) return res.arrayBuffer();
    const reader = res.body.getReader();
    const chunks: Uint8Array[] = [];
    let received = 0;
    let lastReported = -1;
    for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        if (!value) continue;
        chunks.push(value);
        received += value.byteLength;
        if (total > 0) {
            const percent = Math.min(99, Math.floor((received / total) * 100));
            if (percent !== lastReported) {
                lastReported = percent;
                onProgress(percent);
            }
        }
    }
    const out = new Uint8Array(received);
    let offset = 0;
    for (const chunk of chunks) {
        out.set(chunk, offset);
        offset += chunk.byteLength;
    }
    return out.buffer;
}

/** VRM か 3D 背景の読み込みに失敗した。もう片方はそのまま描き続ける。 */
function failSlot(e: Entry, slot: AvatarSlot | BackgroundSlot, err: unknown) {
    failures.set(slot.url, err instanceof LoadFailure
        ? { reason: err.reason, detail: err.detail }
        : { reason: 'parse', detail: err instanceof Error ? err.message : undefined });
    if (e.avatar === slot) dropAvatar(e);
    if (e.background === slot) dropBackground(e);
    recompute();
}

/** 読み込んだままの T ポーズから、両腕を下ろした立ち姿にする (正規化された humanoid)。 */
function applyRestPose(vrm: VRM) {
    const version = vrm.meta?.metaVersion;
    const leftUpperArm = vrm.humanoid.getNormalizedBoneNode('leftUpperArm');
    const rightUpperArm = vrm.humanoid.getNormalizedBoneNode('rightUpperArm');
    if (leftUpperArm) leftUpperArm.rotation.z = restArmRotationZ('left', version);
    if (rightUpperArm) rightUpperArm.rotation.z = restArmRotationZ('right', version);
}

function readBonePositions(vrm: VRM): AvatarBonePositions | null {
    const at = (name: Parameters<VRM['humanoid']['getRawBoneNode']>[0]) => {
        const node = vrm.humanoid.getRawBoneNode(name);
        if (!node) return null;
        const v = node.getWorldPosition(new THREE.Vector3());
        return { x: v.x, y: v.y, z: v.z };
    };
    const hips = at('hips');
    const head = at('head');
    if (!hips || !head) return null;
    return {
        hips, head,
        leftFoot: at('leftFoot'), rightFoot: at('rightFoot'),
        leftUpperArm: at('leftUpperArm'), rightUpperArm: at('rightUpperArm'),
    };
}

function observeHost(e: Entry, host: HTMLElement) {
    if (e.observedHost === host) return;
    e.resizeObserver?.disconnect();
    e.observedHost = host;
    const measure = () => {
        const width = Math.max(1, Math.round(host.clientWidth));
        const height = Math.max(1, Math.round(host.clientHeight));
        if (width === e.size.width && height === e.size.height) return;
        e.size = { width, height };
        e.renderer.setPixelRatio(avatarPixelRatio(window.devicePixelRatio));
        e.renderer.setSize(width, height, false);
        if (e.shownAvatar) resizeCamera(e);
        else if (e.shownBackground?.model) placeRoomCamera(e.roomCamera, e.shownBackground.model, width, height);
        drawIfStopped(e);
    };
    if (typeof ResizeObserver !== 'undefined') {
        e.resizeObserver = new ResizeObserver(measure);
        e.resizeObserver.observe(host);
    }
    measure();
}

function syncAspect(e: Entry) {
    const { width, height } = e.size;
    if (width > 0 && height > 0) {
        e.camera.aspect = width / height;
    }
    e.camera.updateProjectionMatrix();
}

/** いま見せている物を一枚描く。 */
function draw(e: Entry) {
    const camera = e.shownAvatar ? e.camera : e.roomCamera;
    const model = e.shownBackground?.model;
    const bones = e.shownAvatar?.bones;
    if (model) hideWhatBlocks(model, camera, bones ? bodyExtentOf(bones) : null);
    e.renderer.render(e.scene, camera);
}

/** 描画のループが止まっている間に、見せる物・カメラ・大きさが変わったときに一枚描く。
 * 3D の部屋だけを見せている間は、いつもループが止まっている。 */
function drawIfStopped(e: Entry) {
    if (e.raf === null && e.size.width > 0 && (e.shownAvatar || e.shownBackground)) draw(e);
}

/** カメラを最初の構図 (computeAvatarFraming) に置く。呼ぶのは、見せる VRM が替わったとき、構図 ('upper' / 'full') が替わったとき、利用者がダブルクリック
 * (指ではダブルタップ) したとき、利用者がまだカメラを動かしていない間に枠の大きさが
 * 変わったときだけ。 */
function resetCamera(e: Entry) {
    syncAspect(e);
    const bones = e.shownAvatar?.bones;
    if (bones) {
        const framing = computeAvatarFraming(bones, e.framing ?? 'upper', e.camera.aspect, AVATAR_CAMERA_FOV_DEG);
        const controls = e.controls;
        e.placingCamera = true;
        try {
            // 指を離した後の動きの残り (damping) を、置き直す前に使い切って捨てる。
            // 残すと、最初の構図に戻した後もカメラが少し流れる。
            controls.enableDamping = false;
            controls.update();
            applyOrbitLimits(e, computeAvatarOrbitLimits(bones, framing, e.camera.aspect, AVATAR_CAMERA_FOV_DEG));
            e.camera.position.set(framing.position.x, framing.position.y, framing.position.z);
            controls.target.set(framing.target.x, framing.target.y, framing.target.z);
            controls.update();
        } finally {
            controls.enableDamping = true;
            e.placingCamera = false;
        }
        e.userMoved = false;
        e.zoomAim = null;
        controls.enabled = true;
    } else {
        e.controls.enabled = false;
    }
    drawIfStopped(e);
}

/** 枠の大きさが変わったとき。aspect と投影を直す。利用者がまだカメラを動かしていなければ、
 * 大きさに合わせて最初の構図を計算し直す。動かした後なら、カメラの位置と回る中心は
 * そのまま保ち、距離の上下限と回る中心の範囲だけを、新しい大きさで計算し直す
 * (上下限は枠の縦横比で少し変わるので、ごく細い枠になったときは、次の更新で距離が上下限へ
 * 寄せられることがある)。 */
function resizeCamera(e: Entry) {
    if (!e.userMoved) {
        resetCamera(e);
        return;
    }
    syncAspect(e);
    const bones = e.shownAvatar?.bones;
    if (bones) {
        const framing = computeAvatarFraming(bones, e.framing ?? 'upper', e.camera.aspect, AVATAR_CAMERA_FOV_DEG);
        applyOrbitLimits(e, computeAvatarOrbitLimits(bones, framing, e.camera.aspect, AVATAR_CAMERA_FOV_DEG));
    }
    drawIfStopped(e);
}

function shouldRun(): boolean {
    if (!entry?.shownAvatar) return false;
    const holder = holderId !== null ? borrowers.get(holderId) : undefined;
    if (!holder || !holder.visible) return false;
    if (!holder.host || entry.canvas.parentElement !== holder.host) return false;
    return typeof document === 'undefined' || document.visibilityState === 'visible';
}

function updateLoop() {
    const e = entry;
    if (!e) return;
    if (shouldRun()) {
        if (e.raf !== null) return;
        e.lastFrameAt = null;
        const tick = (now: number) => {
            if (entry !== e || !shouldRun()) {
                e.raf = null;
                e.lastFrameAt = null;
                return;
            }
            e.raf = requestAnimationFrame(tick);
            // 止まっていた間の時間をまとめて進めない (ばねが暴れる)。
            const elapsed = e.lastFrameAt === null ? 0 : (now - e.lastFrameAt) / 1000;
            e.lastFrameAt = now;
            const dt = Math.min(Math.max(elapsed, 0), 1 / 20);
            // 指を離した後の動きの残り (damping) を進める。視線 (vrm.lookAt) がこの一枚の
            // カメラの位置を追うよう、VRM を進める (animate) より先に呼ぶ。
            if (e.controls.enabled) e.controls.update();
            animate(e, dt);
            draw(e);
        };
        e.raf = requestAnimationFrame(tick);
    } else if (e.raf !== null) {
        cancelAnimationFrame(e.raf);
        e.raf = null;
        e.lastFrameAt = null;
    }
}

function animate(e: Entry, dt: number) {
    const slot = e.shownAvatar;
    const vrm = slot?.vrm;
    if (!slot || !vrm) return;
    slot.time += dt;
    const holder = holderId !== null ? borrowers.get(holderId) : undefined;
    const speaking = !!holder?.speaking;
    const voiced = !!holder?.voiced;

    // まばたき (不規則な間隔)
    if (slot.blinkElapsed === null) {
        slot.blinkWait -= dt;
        if (slot.blinkWait <= 0) slot.blinkElapsed = 0;
    }
    let blink = 0;
    if (slot.blinkElapsed !== null) {
        slot.blinkElapsed += dt;
        blink = blinkWeight(slot.blinkElapsed);
        if (slot.blinkElapsed >= BLINK_TOTAL_SEC) {
            slot.blinkElapsed = null;
            slot.blinkWait = nextBlinkDelaySec(Math.random());
        }
    }

    // 口: 声が鳴っていて音量が読めれば音量に合わせ、読めなければ (または文字だけの発話なら)
    // 時間で開け閉めし、どちらでもなければ閉じる (decideMouthTarget)。
    const mouthTarget = decideMouthTarget({
        voiced, speaking, voiceLevel: voiced ? getVoiceLevel() : null, timeSec: slot.time,
    });
    slot.mouth = smoothToward(
        slot.mouth, mouthTarget, dt,
        mouthTarget > slot.mouth ? MOUTH_OPEN_TIME_CONSTANT_SEC : MOUTH_CLOSE_TIME_CONSTANT_SEC,
    );

    const expressions = vrm.expressionManager;
    if (expressions) {
        expressions.setValue('blink', blink);
        expressions.setValue('aa', slot.mouth < 0.01 ? 0 : slot.mouth);
    }

    // 呼吸程度の揺れ
    const spine = vrm.humanoid.getNormalizedBoneNode('spine');
    if (spine) {
        const sway = breathingSway(slot.time);
        spine.rotation.set(sway.x, 0, sway.z);
    }

    updateVrm(slot, vrm, dt);
}

/** VRM を一フレーム分進める。
 *
 * three-vrm の `VRM.update(delta)` (node_modules/@pixiv/three-vrm/lib/three-vrm.module.js の
 * VRM クラス) は、親の `VRMCore.update` で humanoid の更新 (normalized bone の姿勢を raw bone へ
 * 写す)・lookAt・expression を進め、その後で node constraint、spring bone、material の順に
 * 進める。体とは別の armature の bone へ姿勢を写すのは、raw bone の姿勢が決まった後で、
 * spring bone より前でなければならない (写す bone の下に spring bone の鎖が付いている VRM で、
 * 鎖の根が動いた後に揺れを計算するため)。`VRM.update` の途中に処理を差し込む口は無いので、
 * 先に `humanoid.update()` を呼んで raw bone の姿勢を決め、写してから `VRM.update` を呼ぶ。
 * `VRM.update` の中の humanoid の更新は、同じ normalized bone から同じ値をもう一度写すだけになる。 */
function updateVrm(slot: AvatarSlot, vrm: VRM, dt: number) {
    if (slot.followers.length > 0) {
        vrm.humanoid.update();
        copyFollowerPose(slot.followers);
    }
    vrm.update(dt);
}

/** 体の bone と、別の armature の bone を比べるための名前。glTF の node の元の名前から、
 * 末尾の `_数字` を落としたもの。
 *
 * 元の名前は、GLTFLoader が持つ対応 `parser.associations` (Object3D → `{ nodes: 番号 }`) から
 * `parser.json.nodes[番号].name` で取る。VRMUtils の下ごしらえ (removeUnnecessaryVertices・
 * combineSkeletons) は geometry と skeleton を作り直すが、bone の Object3D はそのまま使うので、
 * この対応は崩れない。取れない node は、読み込んだ後の名前を使う。
 *
 * 末尾の `_数字` を落とすのは、同じ名前の node を重ならないようにする付け足しが二か所で
 * 起きるため。一つは VRM を書き出すソフトで、実測した VRM (erys_skimmia) では、ファイルの中の
 * 名前がもう `Hips` (体) と `Hips_2` `Hips_3` (服の armature) になっていた。もう一つは
 * GLTFLoader で、読み込んだ後の名前に `_2` `_3` を付ける。Godot のアドオン
 * (avatar_skeleton_followers.gd) も、同じ `_数字` を落として比べている。 */
function comparableNodeName(gltf: GLTF, obj: THREE.Object3D): string {
    const index = gltf.parser.associations.get(obj)?.nodes;
    const nodes: unknown = gltf.parser.json?.nodes;
    if (index !== undefined && Array.isArray(nodes)) {
        const name: unknown = (nodes[index] as { name?: unknown } | undefined)?.name;
        if (typeof name === 'string' && name) return stripNameNumberSuffix(name);
    }
    return stripNameNumberSuffix(obj.name);
}

/** 体とは別の armature (服や髪の armature) の bone のうち、体の humanoid の bone と同じ名前で
 * rest の位置が近いものを探して組にし、rest のときの相対行列を覚える。Godot のアドオン
 * (sai-vr/scripts/avatar_skeleton_followers.gd) と同じ考え方。VRM の仕様 (VRMC_node_constraint
 * など) で服の追従を書いていない VRM でも、服が体の姿勢に付いてくるようにするため。
 * vrm.scene が rest の姿勢のときに呼ぶ。 */
function buildFollowerBones(vrm: VRM, gltf: GLTF): FollowerBone[] {
    const humanoid = vrm.humanoid;
    const rawToHuman = new Map<THREE.Object3D, VRMHumanBoneName>();
    for (const humanBone of VRMHumanBoneList) {
        const node = humanoid.getRawBoneNode(humanBone);
        if (node && !rawToHuman.has(node)) rawToHuman.set(node, humanBone);
    }
    const hips = humanoid.getRawBoneNode('hips');
    if (!hips) return [];
    vrm.scene.updateMatrixWorld(true);

    // 体の armature: hips の raw bone とその祖先。ここと raw bone に入る手前で、まとまりの根を決める。
    const bodyPath = new Set<THREE.Object3D>();
    for (let n: THREE.Object3D | null = hips; n; n = n.parent) bodyPath.add(n);
    const isBoundary = (n: THREE.Object3D) => n === vrm.scene || bodyPath.has(n) || rawToHuman.has(n);

    const position = (obj: THREE.Object3D) => {
        const v = new THREE.Vector3().setFromMatrixPosition(obj.matrixWorld);
        return { x: v.x, y: v.y, z: v.z };
    };
    const sources: FollowerSourceBone[] = [];
    for (const [node, humanBone] of Array.from(rawToHuman)) {
        sources.push({ humanBone, name: comparableNodeName(gltf, node), position: position(node) });
    }

    const candidates: FollowerCandidate[] = [];
    const candidateNodes: THREE.Object3D[] = [];
    const groupIds = new Map<THREE.Object3D, number>();
    const normalizedRoot = humanoid.normalizedHumanBonesRoot;
    // 親が先に来る順に番号を振る。normalized bone (VRMHumanoidRig の下) は見ない。
    const visit = (obj: THREE.Object3D) => {
        if (obj === normalizedRoot) return;
        if (obj !== vrm.scene && !rawToHuman.has(obj) && !(obj as THREE.Mesh).isMesh) {
            let root = obj;
            while (root.parent && !isBoundary(root.parent)) root = root.parent;
            let group = groupIds.get(root);
            if (group === undefined) {
                group = groupIds.size;
                groupIds.set(root, group);
            }
            candidates.push({ id: candidateNodes.length, group, name: comparableNodeName(gltf, obj), position: position(obj) });
            candidateNodes.push(obj);
        }
        for (const child of obj.children) visit(child);
    };
    visit(vrm.scene);

    const followers: FollowerBone[] = [];
    for (const pair of matchFollowerBones(sources, candidates)) {
        const node = candidateNodes[pair.candidateId];
        const source = humanoid.getRawBoneNode(pair.humanBone as VRMHumanBoneName);
        if (!node || !source) continue;
        const offset = new THREE.Matrix4().copy(source.matrixWorld).invert().multiply(node.matrixWorld);
        followers.push({ node, source, offset });
    }
    return followers;
}

const _followerWorld = new THREE.Matrix4();
const _followerParentInverse = new THREE.Matrix4();

/** 体の raw bone の今の姿勢を、rest のときの相対関係を保ったまま、組になった bone へ写す。
 * 写したい world 行列 `source.matrixWorld × offset` に、親の world 行列の逆行列を掛けて
 * local の行列にし、position・quaternion・scale へ分ける。体の bone と親の world 行列は、
 * 使う直前に祖先から計算し直す (間に写さない bone が挟まっていても、先に写した親の bone の
 * 姿勢が子に効くように)。 */
function copyFollowerPose(followers: readonly FollowerBone[]) {
    for (const f of followers) {
        f.source.updateWorldMatrix(true, false);
        _followerWorld.multiplyMatrices(f.source.matrixWorld, f.offset);
        const parent = f.node.parent;
        if (parent) {
            parent.updateWorldMatrix(true, false);
            _followerParentInverse.copy(parent.matrixWorld).invert();
            _followerWorld.premultiply(_followerParentInverse);
        }
        _followerWorld.decompose(f.node.position, f.node.quaternion, f.node.scale);
    }
}

function closeSlot(slot: Slot) {
    if (slot.disposeTimer) clearTimeout(slot.disposeTimer);
    slot.disposeTimer = null;
    slot.abort.abort();
}

function dropAvatar(e: Entry) {
    const slot = e.avatar;
    if (!slot) return;
    closeSlot(slot);
    if (slot.vrm) {
        e.scene.remove(slot.vrm.scene);
        VRMUtils.deepDispose(slot.vrm.scene);
        slot.vrm = null;
    }
    e.avatar = null;
    if (e.shownAvatar === slot) {
        e.shownAvatar = null;
        e.stale = true;
    }
}

function dropBackground(e: Entry) {
    const slot = e.background;
    if (!slot) return;
    closeSlot(slot);
    if (slot.model) {
        e.scene.remove(slot.model.root);
        VRMUtils.deepDispose(slot.model.root);
        slot.model = null;
    }
    e.background = null;
    if (e.shownBackground === slot) {
        e.shownBackground = null;
        e.stale = true;
    }
}

function disposeEntry(e: Entry) {
    if (e.raf !== null) cancelAnimationFrame(e.raf);
    e.raf = null;
    e.resizeObserver?.disconnect();
    e.resizeObserver = null;
    e.observedHost = null;
    // forceContextLoss は webglcontextlost を起こすので、先に聞くのをやめる。
    e.canvas.removeEventListener('webglcontextlost', e.onContextLost);
    removeCameraListeners(e);
    e.controls.dispose();
    dropAvatar(e);
    dropBackground(e);
    VRMUtils.deepDispose(e.contactShadow);
    e.renderer.dispose();
    e.renderer.forceContextLoss();
    e.canvas.remove();
}
