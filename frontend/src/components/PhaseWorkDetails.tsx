"use client";

import React, { useEffect, useRef, useState } from "react";
import { t as uiText } from "@/i18n/core";
import type { OutputPhaseEntry } from "@/lib/messagePhases";
import styles from "@/app/page.module.css";

export interface PhaseActivityEntry {
    action?: string;
    name: string;
    playbook?: string;
    status?: string;
}

interface PhaseWorkDetailsProps {
    isLive: boolean;
    commentaryEntries: OutputPhaseEntry[];
    reasoning?: string;
    activities?: PhaseActivityEntry[];
    renderMarkdown: (content: string) => React.ReactNode;
}

/**
 * Codex-style 3-level nested collapsible work trace:
 *   - Level 1 (outer `<details>`): open while `commentary` streams live;
 *     auto-collapses once on the `isLive: true -> false` transition edge when
 *     visible `final_answer` arrives (never fights later user toggles).
 *   - Level 2 (inside Level 1): `activity_trace` toggle, `thinking` toggle,
 *     and `commentary` prose rendered directly (not further collapsed; any
 *     `<details class="spellResult">` inside commentary acts as Level 3).
 *   - Level 3 (inner `<details>`): individual activity / thinking / spell
 *     results expand or collapse independently.
 */
export default function PhaseWorkDetails({
    isLive,
    commentaryEntries,
    reasoning,
    activities,
    renderMarkdown,
}: PhaseWorkDetailsProps) {
    const [isOpen, setIsOpen] = useState<boolean>(isLive);
    const [activityOpen, setActivityOpen] = useState<boolean>(false);
    const [thinkingOpen, setThinkingOpen] = useState<boolean>(false);
    const prevLiveRef = useRef<boolean>(isLive);

    useEffect(() => {
        if (prevLiveRef.current && !isLive) {
            setIsOpen(false);
            setActivityOpen(false);
            setThinkingOpen(false);
        }
        prevLiveRef.current = isLive;
    }, [isLive]);

    const activityList = activities && activities.length > 0 ? activities : [];
    const hasReasoning = !!(reasoning && reasoning.trim());

    const detailParts: string[] = [];
    if (hasReasoning) {
        detailParts.push(uiText("app.page.phaseWorkThinking"));
    }
    if (activityList.length > 0) {
        detailParts.push(
            uiText("app.page.phaseWorkSteps", { count: activityList.length }),
        );
    }
    if (commentaryEntries.length > 1) {
        detailParts.push(
            uiText("app.page.phaseWorkNotes", { count: commentaryEntries.length }),
        );
    }

    const summaryLabel = isLive
        ? uiText("app.page.phaseWorking")
        : detailParts.length > 0
            ? uiText("app.page.phaseWorkSummaryWithMeta", {
                detail: detailParts.join(" · "),
            })
            : uiText("app.page.phaseWorkSummary");

    return (
        <details
            className={styles.phaseWorkBlock}
            open={isOpen}
            onToggle={(e) => {
                if (e.target !== e.currentTarget) return;
                setIsOpen(e.currentTarget.open);
            }}
        >
            <summary className={styles.phaseWorkSummary}>
                <span className={styles.phaseWorkIcon} aria-hidden="true">
                    {isLive ? (
                        <span className={styles.phaseWorkSpinner} />
                    ) : (
                        <svg
                            width="13"
                            height="13"
                            viewBox="0 0 24 24"
                            fill="none"
                            stroke="currentColor"
                            strokeWidth="2"
                            strokeLinecap="round"
                            strokeLinejoin="round"
                        >
                            <polyline points="9 18 15 12 9 6" />
                        </svg>
                    )}
                </span>
                <span className={styles.phaseWorkSummaryText}>{summaryLabel}</span>
            </summary>

            <div className={styles.phaseWorkBody}>
                {activityList.length > 0 && (
                    <details
                        className={styles.activityBlock}
                        open={activityOpen}
                        onToggle={(e) => {
                            if (e.target !== e.currentTarget) return;
                            setActivityOpen(e.currentTarget.open);
                        }}
                    >
                        <summary className={styles.activitySummary}>
                            <span className={styles.activityIcon}>
                                {isLive ? (
                                    <span className={styles.activitySpinner} />
                                ) : (
                                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                                        <path d="M22 11.08V12a10 10 0 1 1-5.93-9.14" />
                                        <polyline points="22 4 12 14.01 9 11.01" />
                                    </svg>
                                )}
                            </span>
                            <span>
                                {isLive
                                    ? uiText("app.page.phaseWorking")
                                    : uiText("app.page.phaseWorkSteps", {
                                        count: activityList.length,
                                    })}
                            </span>
                        </summary>
                        <div className={styles.activityContent}>
                            {activityList.map((a, i) => (
                                <div key={i} className={styles.activityItem}>
                                    <span className={styles.activityItemStatus}>
                                        {a.status === "started" ? (
                                            <span className={styles.activitySpinner} />
                                        ) : (
                                            <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5">
                                                <polyline points="20 6 9 17 4 12" />
                                            </svg>
                                        )}
                                    </span>
                                    <span className={styles.activityItemLabel}>
                                        {a.name}
                                        {a.playbook && (
                                            <span className={styles.activityItemPlaybook}>
                                                {" "}({a.playbook})
                                            </span>
                                        )}
                                    </span>
                                </div>
                            ))}
                        </div>
                    </details>
                )}

                {hasReasoning && (
                    <details
                        className={styles.thinkingBlock}
                        open={thinkingOpen}
                        onToggle={(e) => {
                            if (e.target !== e.currentTarget) return;
                            setThinkingOpen(e.currentTarget.open);
                        }}
                    >
                        <summary className={styles.thinkingSummary}>
                            <span className={styles.thinkingIcon}>
                                {isLive ? (
                                    <span className={styles.thinkingSpinner} />
                                ) : (
                                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                                        <circle cx="12" cy="12" r="10" />
                                        <path d="M12 6v6l4 2" />
                                    </svg>
                                )}
                            </span>
                            <span>
                                {isLive
                                    ? uiText("app.page.phaseThinkingLive")
                                    : uiText("app.page.phaseThoughtProcess")}
                            </span>
                        </summary>
                        <div className={styles.thinkingContent}>{reasoning}</div>
                    </details>
                )}

                {commentaryEntries.map((entry, entryIdx) => (
                    <div key={entryIdx} className={styles.phaseCommentaryEntry}>
                        {renderMarkdown(entry.text)}
                    </div>
                ))}
            </div>
        </details>
    );
}
