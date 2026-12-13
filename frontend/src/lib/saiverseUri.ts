/**
 * Shared resolver for converting `saiverse://` image URIs into browser-fetchable
 * API URLs for `<img src>` across chat bubbles and modal Markdown viewers.
 */

export interface SaiverseImageContext {
    personaId?: string;
    buildingId?: string;
}

function decodeSafe(segment: string): string {
    try {
        return decodeURIComponent(segment);
    } catch {
        return segment;
    }
}

function isSafeSegment(value: string): boolean {
    return (
        value.trim().length > 0 &&
        value !== '.' &&
        value !== '..' &&
        !/[/\\\x00]/.test(value)
    );
}

/**
 * Convert a `saiverse://` URI to an actual API URL for `<img src>`.
 *
 * Supported forms:
 * - `saiverse://item/<id>[/content|/image|...]` → `/api/info/item/<id>`
 * - `saiverse://image/<filename>`               → `/api/static/uploads/<filename>`
 * - `saiverse://building/<id>/image`            → `/api/info/building/<id>/image`
 *   (`current` resolves via `context.buildingId` when available)
 * - `saiverse://persona/<id>/image`             → `/api/info/persona/<id>/image`
 *   (`self` resolves via `context.personaId` when available)
 * - other (`https://`, `/api/...`, unsupported `saiverse://`) → returned as-is
 */
export function resolveSaiverseImageSrc(
    src: string,
    context?: SaiverseImageContext,
): string {
    if (!src || !src.startsWith('saiverse://')) return src;

    const itemMatch = src.match(/^saiverse:\/\/item\/([^/?#]+)/);
    if (itemMatch) {
        const itemId = decodeSafe(itemMatch[1]);
        if (!isSafeSegment(itemId)) return src;
        return `/api/info/item/${encodeURIComponent(itemId)}`;
    }

    if (src.startsWith('saiverse://image/')) {
        const clean = src.slice('saiverse://image/'.length).split('#')[0].split('?')[0];
        const rawParts = clean.split(/[/\\]/).filter(Boolean);
        if (rawParts.length === 0) return src;
        const decodedParts = rawParts.map(decodeSafe);
        if (decodedParts.some((part) => !isSafeSegment(part))) return src;
        const filename = decodedParts[decodedParts.length - 1];
        return `/api/static/uploads/${encodeURIComponent(filename)}`;
    }

    const buildingImageMatch = src.match(/^saiverse:\/\/building\/([^/?#]+)\/image\/?(?:[?#].*)?$/);
    if (buildingImageMatch) {
        let buildingId = decodeSafe(buildingImageMatch[1]);
        if (buildingId === 'current') {
            if (!context?.buildingId) return src;
            buildingId = context.buildingId;
        }
        if (!isSafeSegment(buildingId)) return src;
        return `/api/info/building/${encodeURIComponent(buildingId)}/image`;
    }

    const personaImageMatch = src.match(/^saiverse:\/\/persona\/([^/?#]+)\/image\/?(?:[?#].*)?$/);
    if (personaImageMatch) {
        let personaId = decodeSafe(personaImageMatch[1]);
        if (personaId === 'self') {
            if (!context?.personaId) return src;
            personaId = context.personaId;
        }
        if (!isSafeSegment(personaId)) return src;
        return `/api/info/persona/${encodeURIComponent(personaId)}/image`;
    }

    return src;
}
