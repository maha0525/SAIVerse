import * as THREE from 'three';
import { addTriangleCells } from './vrmAvatarMath';

/** node とその子の、形のある所の升目 (addTriangleCells)。matrixWorld が決まった後に呼ぶ。
 *
 * 画面に描かれる位置で調べる。頂点の元の座標は、描かれる位置と同じとは限らない:
 * - InstancedMesh (EXT_mesh_gpu_instancing) は、同じ形を、一つずつ別の行列で動かして描く。
 * - 骨の付いた形と、形の変わる分 (morph target) のある形は、頂点が動く (getVertexPosition が返す)。 */
export function occupiedCells(node: THREE.Object3D): Set<number> {
    const cells = new Set<number>();
    const vertices = [new THREE.Vector3(), new THREE.Vector3(), new THREE.Vector3()];
    const corners = [new THREE.Vector3(), new THREE.Vector3(), new THREE.Vector3()];
    node.traverse(obj => {
        const mesh = obj as THREE.Mesh;
        const position = mesh.isMesh ? mesh.geometry.getAttribute('position') : null;
        if (!position) return;
        const placements = drawnMatrices(mesh);
        const index = mesh.geometry.getIndex();
        const count = index ? index.count : position.count;
        for (let i = 0; i + 2 < count; i += 3) {
            vertices.forEach((vertex, k) => mesh.getVertexPosition(index ? index.getX(i + k) : i + k, vertex));
            for (const matrix of placements) {
                corners.forEach((corner, k) => corner.copy(vertices[k]).applyMatrix4(matrix));
                addTriangleCells(cells, corners[0], corners[1], corners[2]);
            }
        }
    });
    return cells;
}

/** mesh が描かれる位置の行列。InstancedMesh なら、並べた数だけある。 */
function drawnMatrices(mesh: THREE.Mesh): THREE.Matrix4[] {
    const instanced = mesh as THREE.InstancedMesh;
    if (!instanced.isInstancedMesh) return [mesh.matrixWorld];
    return Array.from({ length: instanced.count }, (_, i) => {
        const matrix = new THREE.Matrix4();
        instanced.getMatrixAt(i, matrix);
        return matrix.premultiply(mesh.matrixWorld);
    });
}
