// Tests for frontend/src/lib/saiverseUri.ts (saiverse:// image URI -> API URL resolver).
// Pure offline Node test — no browser/backend required.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');

const srcPath = path.join(__dirname, '../src/lib/saiverseUri.ts');
const compiled = ts.transpileModule(fs.readFileSync(srcPath, 'utf8'), {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
}).outputText;
const mod = { exports: {} };
new Function('require', 'module', 'exports', compiled)(require, mod, mod.exports);

const { resolveSaiverseImageSrc } = mod.exports;

// 1. Item image / content URIs
{
    assert.equal(resolveSaiverseImageSrc('saiverse://item/641/content'), '/api/info/item/641');
    assert.equal(resolveSaiverseImageSrc('saiverse://item/641/image'), '/api/info/item/641');
    assert.equal(resolveSaiverseImageSrc('saiverse://item/641'), '/api/info/item/641');
    assert.equal(resolveSaiverseImageSrc('saiverse://item/..'), 'saiverse://item/..');
    assert.equal(
        resolveSaiverseImageSrc('saiverse://item/..%2Fsecret/content'),
        'saiverse://item/..%2Fsecret/content',
    );
}

// 2. Direct saiverse://image/<filename> URIs
{
    assert.equal(
        resolveSaiverseImageSrc('saiverse://image/20261213_room.jpg'),
        '/api/static/uploads/20261213_room.jpg',
    );
    assert.equal(
        resolveSaiverseImageSrc('saiverse://image/sub/dir/pic.png?v=1#top'),
        '/api/static/uploads/pic.png',
    );
    assert.equal(
        resolveSaiverseImageSrc('saiverse://image/my%20photo.png'),
        '/api/static/uploads/my%20photo.png',
    );
    // Traversal / encoded separators / whitespace / NUL must be rejected unchanged
    for (const bad of [
        'saiverse://image/..',
        'saiverse://image/../../secret.txt',
        'saiverse://image/..%2f..%2fsecret.txt',
        'saiverse://image/foo%5c..%5csecret.txt',
        'saiverse://image/%20',
        'saiverse://image/%00.png',
        'saiverse://image/',
    ]) {
        assert.equal(resolveSaiverseImageSrc(bad), bad, `Expected rejection for ${bad}`);
    }
    // Malformed percent-encoding falls back to safe raw encoding without throwing
    assert.equal(
        resolveSaiverseImageSrc('saiverse://image/%E0%A4%A.png'),
        '/api/static/uploads/%25E0%25A4%25A.png',
    );
}

// 3. Building interior image URIs
{
    assert.equal(
        resolveSaiverseImageSrc('saiverse://building/persona_9_city_a_room/image'),
        '/api/info/building/persona_9_city_a_room/image',
    );
    assert.equal(
        resolveSaiverseImageSrc('saiverse://building/persona_9_city_a_room/image?v=2'),
        '/api/info/building/persona_9_city_a_room/image',
    );
    // Bare building link or non-image subpaths must NOT be rewritten
    assert.equal(
        resolveSaiverseImageSrc('saiverse://building/persona_9_city_a_room'),
        'saiverse://building/persona_9_city_a_room',
    );
    assert.equal(
        resolveSaiverseImageSrc('saiverse://building/persona_9_city_a_room/items'),
        'saiverse://building/persona_9_city_a_room/items',
    );
    // Context-dependent "current"
    assert.equal(
        resolveSaiverseImageSrc('saiverse://building/current/image', { buildingId: 'cafe_city_a' }),
        '/api/info/building/cafe_city_a/image',
    );
    assert.equal(
        resolveSaiverseImageSrc('saiverse://building/current/image'),
        'saiverse://building/current/image',
    );
    // Unsafe IDs (both inline and via context) must be rejected unchanged
    for (const bad of [
        'saiverse://building/../image',
        'saiverse://building/..%2F..%2Fadmin/image',
        'saiverse://building/%20/image',
        'saiverse://building/%00/image',
    ]) {
        assert.equal(resolveSaiverseImageSrc(bad), bad, `Expected rejection for ${bad}`);
    }
    assert.equal(
        resolveSaiverseImageSrc('saiverse://building/current/image', { buildingId: '../evil' }),
        'saiverse://building/current/image',
    );
}

// 4. Persona appearance / avatar image URIs
{
    assert.equal(
        resolveSaiverseImageSrc('saiverse://persona/persona_9_city_a/image'),
        '/api/info/persona/persona_9_city_a/image',
    );
    assert.equal(
        resolveSaiverseImageSrc('saiverse://persona/self/image', { personaId: 'persona_9_city_a' }),
        '/api/info/persona/persona_9_city_a/image',
    );
    assert.equal(
        resolveSaiverseImageSrc('saiverse://persona/self/image'),
        'saiverse://persona/self/image',
    );
    assert.equal(
        resolveSaiverseImageSrc('saiverse://persona/persona_9_city_a'),
        'saiverse://persona/persona_9_city_a',
    );
    for (const bad of [
        'saiverse://persona/../image',
        'saiverse://persona/a%2Fb/image',
        'saiverse://persona/%00/image',
        'saiverse://persona/%20/image',
    ]) {
        assert.equal(resolveSaiverseImageSrc(bad), bad, `Expected rejection for ${bad}`);
    }
    assert.equal(
        resolveSaiverseImageSrc('saiverse://persona/self/image', { personaId: 'a/b' }),
        'saiverse://persona/self/image',
    );
}

// 5. Pass-through for standard URLs and empty strings
{
    assert.equal(resolveSaiverseImageSrc('https://example.com/a.png'), 'https://example.com/a.png');
    assert.equal(resolveSaiverseImageSrc('/api/media/images/a.png'), '/api/media/images/a.png');
    assert.equal(resolveSaiverseImageSrc(''), '');
}

console.log('test-saiverse-image-uri: all assertions passed');
