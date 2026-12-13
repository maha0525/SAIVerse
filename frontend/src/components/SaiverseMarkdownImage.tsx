'use client';

import React from 'react';
import { resolveSaiverseImageSrc, type SaiverseImageContext } from '@/lib/saiverseUri';

interface SaiverseMarkdownImageProps {
    src?: string | Blob;
    alt?: string;
    className?: string;
    context?: SaiverseImageContext;
}

/**
 * Shared `<img>` renderer for ReactMarkdown across chat bubbles and modals.
 * Resolves `saiverse://` image URIs to backend API endpoints, omits empty `src`,
 * and opens resolved images in a safe new tab on click.
 */
export default function SaiverseMarkdownImage({
    src,
    alt,
    className,
    context,
}: SaiverseMarkdownImageProps) {
    if (typeof src !== 'string') return null;
    const resolved = resolveSaiverseImageSrc(src, context);
    if (!resolved) return null;
    const canOpen = !resolved.startsWith('saiverse://');
    return (
        // eslint-disable-next-line @next/next/no-img-element
        <img
            src={resolved}
            alt={alt || ''}
            className={className}
            onClick={
                canOpen
                    ? () => window.open(resolved, '_blank', 'noopener,noreferrer')
                    : undefined
            }
        />
    );
}
