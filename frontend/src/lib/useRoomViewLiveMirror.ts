"use client";

import { useEffect, useRef, useState } from "react";
import { getVoiceLevel } from "./voiceLevelMeter";

export interface RoomViewLiveMirrorOptions {
    /** 既存のアクティブクライアントタブ判定 (useActiveClientTab)。 */
    isActiveTab: boolean;
    /** 部屋切替直後の未ロード状態など、一時的に state 送信を待つときは false。 */
    ready?: boolean;
    tabId: string;
    buildingId: string | null;
    personaId: string | undefined;
    personaName: string | undefined;
    /** 表示中アセット (内装画像・VRM URL/版・外見/アイコン画像) の変化検知キー。 */
    assetKey?: string;
    speaking: boolean;
    voiced: boolean;
}

const MOUTH_INTERVAL_MS = 50;
const RECONNECT_DELAYS_MS = [2000, 4000, 8000, 15000];
const TERMINAL_ERROR_CODES = new Set([
    "unauthorized",
    "bad_origin",
    "invalid_role",
    "loopback_only",
]);

function buildRoomViewLiveWsUrl(): string {
    const configured = process.env.NEXT_PUBLIC_SAIVERSE_BACKEND_WS_HOST;
    const host =
        configured && configured.trim()
            ? configured.trim()
            : `${window.location.hostname}:8000`;
    const scheme = window.location.protocol === "https:" ? "wss" : "ws";
    return `${scheme}://${host}/api/room-view/live?role=publisher`;
}

/**
 * チャット画面のルームビュー状態を本体の汎用ブリッジ (/api/room-view/live) へ送る。
 *
 * - 外部ビューア (viewer) が 1 件以上繋がっていて、かつ自タブがアクティブクライアント
 *   (useActiveClientTab) のときだけ state / mouth フレームを送る。
 * - viewer が 0 件の間は何も送らない。
 * - ブラウザ側のルームビュー表示や 3D 描画には一切触れない。
 */
export function useRoomViewLiveMirror(options: RoomViewLiveMirrorOptions): {
    hasViewers: boolean;
} {
    const {
        isActiveTab,
        ready = true,
        tabId,
        buildingId,
        personaId,
        personaName,
        assetKey = "",
        speaking,
        voiced,
    } = options;

    const [subscriberCount, setSubscriberCount] = useState(0);
    const wsRef = useRef<WebSocket | null>(null);
    const latestRef = useRef({
        isActiveTab,
        ready,
        tabId,
        buildingId,
        personaId,
        personaName,
        assetKey,
        speaking,
        voiced,
        subscriberCount: 0,
    });
    const lastSentStateKeyRef = useRef<string | null>(null);
    const wasMouthActiveRef = useRef(false);

    latestRef.current = {
        isActiveTab,
        ready,
        tabId,
        buildingId,
        personaId,
        personaName,
        assetKey,
        speaking,
        voiced,
        subscriberCount,
    };

    const sendStateIfActive = (force = false) => {
        const ws = wsRef.current;
        const cur = latestRef.current;
        if (
            !ws ||
            ws.readyState !== WebSocket.OPEN ||
            cur.subscriberCount <= 0 ||
            !cur.isActiveTab ||
            !cur.ready
        ) {
            return;
        }
        const key = JSON.stringify([
            cur.tabId,
            cur.buildingId ?? null,
            cur.personaId ?? null,
            cur.personaName ?? null,
            cur.assetKey,
            cur.speaking,
            cur.voiced,
        ]);
        if (!force && lastSentStateKeyRef.current === key) {
            return;
        }
        lastSentStateKeyRef.current = key;
        try {
            ws.send(
                JSON.stringify({
                    type: "state",
                    tab_id: cur.tabId,
                    building_id: cur.buildingId ?? null,
                    persona_id: cur.personaId ?? null,
                    persona_name: cur.personaName ?? null,
                    speaking: cur.speaking,
                    voiced: cur.voiced,
                }),
            );
        } catch {
            // 切断直前の送信失敗は無視し、再接続時に送り直す。
        }
    };

    // WebSocket 接続の維持 (切断時は指数バックオフで静かに再接続)。
    useEffect(() => {
        if (typeof window === "undefined" || typeof WebSocket === "undefined") {
            return;
        }
        let closed = false;
        let attempt = 0;
        let retryTimer: ReturnType<typeof setTimeout> | null = null;

        const connect = () => {
            if (closed) return;
            let ws: WebSocket;
            try {
                ws = new WebSocket(buildRoomViewLiveWsUrl());
            } catch {
                scheduleReconnect();
                return;
            }
            wsRef.current = ws;

            let refused = false;
            ws.onopen = () => {
                lastSentStateKeyRef.current = null;
            };

            ws.onmessage = (event) => {
                try {
                    const data = JSON.parse(String(event.data));
                    if (!data || typeof data !== "object") {
                        return;
                    }
                    if (data.type === "error") {
                        const code = String(data.code || "");
                        if (TERMINAL_ERROR_CODES.has(code)) {
                            refused = true;
                        }
                        return;
                    }
                    if (data.type === "subscribers") {
                        attempt = 0;
                        const count = Number(data.count) || 0;
                        const prev = latestRef.current.subscriberCount;
                        latestRef.current.subscriberCount = count;
                        setSubscriberCount(count);
                        if (count > 0 && prev === 0) {
                            sendStateIfActive(true);
                        }
                    }
                } catch {
                    // 不正フレームは無視
                }
            };

            ws.onclose = (event) => {
                if (wsRef.current === ws) {
                    wsRef.current = null;
                }
                latestRef.current.subscriberCount = 0;
                setSubscriberCount(0);
                if (!closed && !refused && event.code !== 1008) {
                    scheduleReconnect();
                }
            };

            ws.onerror = () => {
                // onclose 側で再接続する
            };
        };

        const scheduleReconnect = () => {
            if (closed || retryTimer !== null) return;
            const delay =
                RECONNECT_DELAYS_MS[
                    Math.min(attempt, RECONNECT_DELAYS_MS.length - 1)
                ];
            attempt += 1;
            retryTimer = setTimeout(() => {
                retryTimer = null;
                connect();
            }, delay);
        };

        connect();

        return () => {
            closed = true;
            if (retryTimer !== null) {
                clearTimeout(retryTimer);
                retryTimer = null;
            }
            const ws = wsRef.current;
            wsRef.current = null;
            if (ws) {
                try {
                    ws.close();
                } catch {
                    // ignore
                }
            }
        };
    }, []);

    // 状態変化・アクティブタブ復帰・viewer 増加時に state を送る。
    useEffect(() => {
        if (subscriberCount <= 0 || !isActiveTab || !ready) {
            return;
        }
        sendStateIfActive(false);
    }, [
        subscriberCount,
        isActiveTab,
        ready,
        tabId,
        buildingId,
        personaId,
        personaName,
        assetKey,
        speaking,
        voiced,
    ]);

    // アクティブタブになった瞬間は、他タブが送っていた状態を上書きするため強制送信。
    useEffect(() => {
        if (isActiveTab && latestRef.current.subscriberCount > 0 && latestRef.current.ready) {
            sendStateIfActive(true);
        }
    }, [isActiveTab]);

    // 発話・音声再生中だけ口パク音量を約 20fps で送る。
    useEffect(() => {
        const active =
            subscriberCount > 0 &&
            isActiveTab &&
            ready &&
            !!personaId &&
            (speaking || voiced);

        if (!active) {
            if (wasMouthActiveRef.current) {
                wasMouthActiveRef.current = false;
                const ws = wsRef.current;
                if (
                    ws &&
                    ws.readyState === WebSocket.OPEN &&
                    subscriberCount > 0 &&
                    personaId
                ) {
                    try {
                        ws.send(
                            JSON.stringify({
                                type: "mouth",
                                tab_id: tabId,
                                persona_id: personaId,
                                level: 0,
                                speaking: false,
                                voiced: false,
                            }),
                        );
                    } catch {
                        // ignore
                    }
                }
            }
            return;
        }

        wasMouthActiveRef.current = true;
        const sendTick = () => {
            const ws = wsRef.current;
            const cur = latestRef.current;
            if (
                !ws ||
                ws.readyState !== WebSocket.OPEN ||
                cur.subscriberCount <= 0 ||
                !cur.isActiveTab ||
                !cur.personaId
            ) {
                return;
            }
            const level = cur.voiced ? getVoiceLevel() ?? 0 : 0;
            try {
                ws.send(
                    JSON.stringify({
                        type: "mouth",
                        tab_id: cur.tabId,
                        persona_id: cur.personaId,
                        level,
                        speaking: cur.speaking,
                        voiced: cur.voiced,
                    }),
                );
            } catch {
                // ignore
            }
        };

        sendTick();
        const timer = setInterval(sendTick, MOUTH_INTERVAL_MS);
        return () => clearInterval(timer);
    }, [subscriberCount, isActiveTab, tabId, personaId, speaking, voiced]);

    return { hasViewers: subscriberCount > 0 };
}
