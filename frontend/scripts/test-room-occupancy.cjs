// 3D 背景の家具がペルソナの体を隠しているかを、画面に描かれる位置で調べていること
// (lib/roomOccupancy.ts)。GLB を画面と同じ GLTFLoader で読む。ブラウザ・サーバー・ペルソナには触らない。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');

function load(name, deps) {
    const source = fs.readFileSync(path.join(__dirname, '../src/lib', name), 'utf8');
    const code = ts.transpileModule(source, {
        compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
    }).outputText;
    const mod = { exports: {} };
    new Function('require', 'module', 'exports', code)(id => deps[id], mod, mod.exports);
    return mod.exports;
}

/** 幅 0.6m、高さ 1.2m の板。x が 0 の面にある。 */
const PANEL = [0, 0, -0.3, 0, 0, 0.3, 0, 1.2, 0.3, 0, 0, -0.3, 0, 1.2, 0.3, 0, 1.2, -0.3];

function glb(json, arrays) {
    const parts = arrays.map(a => Buffer.from(a.buffer, a.byteOffset, a.byteLength));
    const pad = (b, fill) => Buffer.concat([b, Buffer.alloc((4 - b.length % 4) % 4, fill)]);
    let offset = 0;
    json.bufferViews = parts.map(p => {
        const view = { buffer: 0, byteOffset: offset, byteLength: p.length };
        offset += pad(p, 0).length;
        return view;
    });
    json.buffers = [{ byteLength: offset }];
    const text = pad(Buffer.from(JSON.stringify(json)), 0x20);
    const bin = Buffer.concat(parts.map(p => pad(p, 0)));
    const head = Buffer.alloc(12), a = Buffer.alloc(8), b = Buffer.alloc(8);
    head.write('glTF', 0); head.writeUInt32LE(2, 4); head.writeUInt32LE(28 + text.length + bin.length, 8);
    a.writeUInt32LE(text.length, 0); a.write('JSON', 4);
    b.writeUInt32LE(bin.length, 0); b.write('BIN\0', 4);
    const all = Buffer.concat([head, a, text, b, bin]);
    return all.buffer.slice(all.byteOffset, all.byteOffset + all.length);
}

(async () => {
    const THREE = await import('three');
    const { GLTFLoader } = await import('three/examples/jsm/loaders/GLTFLoader.js');
    const math = load('vrmAvatarMath.ts', {});
    const { occupiedCells } = load('roomOccupancy.ts', { three: THREE, './vrmAvatarMath': math });
    const mark = { [math.HIDE_WHEN_BLOCKING_PERSONA]: true };
    const body = { x: 0, z: 0, top: 1.6, halfWidth: 0.2 };
    const fromRight = cells => math.blocksBody(cells, { x: 3.7, y: 1, z: 0 }, body);
    const fromLeft = cells => math.blocksBody(cells, { x: -3.7, y: 1, z: 0 }, body);

    const accessor = (bufferView, count, type) => ({ bufferView, componentType: 5126, count, type });
    const panel = { ...accessor(0, 6, 'VEC3'), min: [0, 0, -0.3], max: [0, 1.2, 0.3] };
    const read = async (json, arrays = []) => {
        const gltf = await new GLTFLoader().parseAsync(glb({
            asset: { version: '2.0' }, scene: 0, scenes: [{ nodes: [0] }],
            meshes: [{ primitives: [{ attributes: { POSITION: 0 } }] }],
            accessors: [panel],
            ...json,
        }, [new Float32Array(PANEL), ...arrays]), '');
        gltf.scene.updateMatrixWorld(true);
        let marked = null;
        gltf.scene.traverse(o => { if (o.userData[math.HIDE_WHEN_BLOCKING_PERSONA] === true) marked = o; });
        assert.ok(marked, 'the mark reaches the object that is drawn');
        return occupiedCells(marked);
    };

    // node の位置で動かした物
    let cells = await read({ nodes: [{ mesh: 0, extras: mark, translation: [1.5, 0, 0] }] });
    assert.equal(fromRight(cells), true);
    assert.equal(fromLeft(cells), false);

    // 同じ形を二つ並べた物: 右 1.5m と、ずっと奥。node の位置 (左 1.5m) には何も描かれない
    cells = await read({
        extensionsUsed: ['EXT_mesh_gpu_instancing'],
        accessors: [panel, accessor(1, 2, 'VEC3')],
        nodes: [{
            mesh: 0, extras: mark, translation: [-1.5, 0, 0],
            extensions: { EXT_mesh_gpu_instancing: { attributes: { TRANSLATION: 1 } } },
        }],
    }, [new Float32Array([0, 0, -9, 3, 0, 0])]);
    assert.equal(fromRight(cells), true, 'an instance in front of the body hides it');
    assert.equal(fromLeft(cells), false, 'nothing is drawn where the instanced node itself stands');

    // 形の変わる分で、左 1.5m から右 1.5m へ動いている物
    cells = await read({
        meshes: [{ primitives: [{ attributes: { POSITION: 0 }, targets: [{ POSITION: 1 }] }], weights: [1] }],
        accessors: [panel, { ...accessor(1, 6, 'VEC3'), min: [3, 0, 0], max: [3, 0, 0] }],
        nodes: [{ mesh: 0, extras: mark, translation: [-1.5, 0, 0] }],
    }, [new Float32Array(PANEL.map((_, i) => (i % 3 === 0 ? 3 : 0)))]);
    assert.equal(fromRight(cells), true, 'morph targets move the shape');
    assert.equal(fromLeft(cells), false);

    // 骨で右 1.5m へ動いている物
    cells = await read({
        scenes: [{ nodes: [0, 1] }],
        nodes: [{ mesh: 0, skin: 0, extras: mark }, { translation: [1.5, 0, 0] }],
        skins: [{ joints: [1], inverseBindMatrices: 3 }],
        meshes: [{ primitives: [{ attributes: { POSITION: 0, JOINTS_0: 1, WEIGHTS_0: 2 } }] }],
        accessors: [
            panel, { bufferView: 1, componentType: 5121, count: 6, type: 'VEC4' },
            accessor(2, 6, 'VEC4'), accessor(3, 1, 'MAT4'),
        ],
    }, [
        new Uint8Array(24),
        new Float32Array(24).map((_, i) => (i % 4 === 0 ? 1 : 0)),
        new Float32Array([1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]),
    ]);
    assert.equal(fromRight(cells), true, 'bones move the shape');
    assert.equal(fromLeft(cells), false);

    console.log('Room furniture is checked where it is drawn (placed, instanced, morphed and skinned shapes) passed.');
})().catch(err => { console.error(err); process.exit(1); });
