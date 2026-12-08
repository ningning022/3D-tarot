const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

let geomCount = 0;
let geomDisposeCount = 0;
let matCount = 0;
let matDisposeCount = 0;
let texCount = 0;
let colorAllocCount = 0;
let vec3AllocCount = 0;
let innerHtmlWrites = 0;
let layoutReads = 0;
let leftTopWrites = 0;
let transformWrites = 0;

class Vector3 {
    constructor(x = 0, y = 0, z = 0) { vec3AllocCount++; this.x = x; this.y = y; this.z = z; }
    set(x, y, z) { this.x = x; this.y = y; this.z = z; return this; }
    setScalar(s) { this.x = s; this.y = s; this.z = s; return this; }
    copy(v) { this.x = v.x; this.y = v.y; this.z = v.z; return this; }
    lerp(v, a) { this.x += (v.x - this.x) * a; this.y += (v.y - this.y) * a; this.z += (v.z - this.z) * a; return this; }
    addScaledVector(v, s) { this.x += v.x * s; this.y += v.y * s; this.z += v.z * s; return this; }
    project() { return this; }
}
class Quaternion {}
class Color {
    constructor(c = 0) { colorAllocCount++; this.c = c; }
    setHex(c) { this.c = c; return this; }
    lerp() { return this; }
}
class BoxGeometry {
    constructor() { geomCount++; this.userData = {}; }
    dispose() { geomDisposeCount++; }
}
class BufferGeometry {
    constructor() { this.attributes = {}; this.userData = {}; }
    setAttribute(k, v) { this.attributes[k] = v; }
    dispose() { geomDisposeCount++; }
}
class BufferAttribute {
    constructor(arr, itemSize) { this.array = arr; this.itemSize = itemSize; this.count = arr.length / itemSize; }
}
class MeshStandardMaterial {
    constructor(opts = {}) {
        matCount++;
        this.userData = {};
        this.color = new Color(opts.color || 0xffffff);
        this.emissive = new Color(opts.emissive || 0x000000);
        this.map = opts.map || null;
    }
    dispose() { matDisposeCount++; }
}
class PointsMaterial {
    constructor() { matCount++; this.userData = {}; this.opacity = 1; }
    dispose() { matDisposeCount++; }
}
class Group {
    constructor() { this.position = new Vector3(); this.children = []; }
    add(o) { this.children.push(o); }
}
class Mesh {
    constructor(geo, mat) {
        this.geometry = geo;
        this.material = mat;
        this.position = new Vector3();
        this.rotation = { x: 0, y: 0, z: 0 };
        this.scale = new Vector3(1, 1, 1);
        this.userData = {};
        this.visible = true;
        this.uuid = 'u-' + Math.random().toString(36).slice(2);
    }
    getWorldPosition(t) { t.copy(this.position); return t; }
    traverse(fn) { fn(this); }
}
class Points {
    constructor(geo, mat) { this.geometry = geo; this.material = mat; this.userData = {}; }
    traverse(fn) { fn(this); }
}

function makeFakeElement() {
    let _html = '';
    const styleTarget = { left: '', top: '', opacity: '', display: '', transform: '' };
    const style = new Proxy(styleTarget, {
        set(obj, prop, val) {
            if (prop === 'left' || prop === 'top') leftTopWrites++;
            if (prop === 'transform') transformWrites++;
            obj[prop] = val;
            return true;
        }
    });
    return {
        style,
        dataset: {},
        className: '',
        get innerHTML() { return _html; },
        set innerHTML(v) { innerHtmlWrites++; _html = v; },
        get offsetWidth() { layoutReads++; return 180; },
        get offsetHeight() { layoutReads++; return 72; },
        parentNode: { removeChild() {} },
    };
}

const idleLabelEl = makeFakeElement();
const sandbox = {
    THREE: {
        Vector3, Quaternion, Color, BoxGeometry, BufferGeometry, BufferAttribute,
        MeshStandardMaterial, PointsMaterial, Group, Mesh, Points,
        AdditiveBlending: 2,
        MathUtils: { lerp: (a, b, t) => a + (b - a) * t },
    },
    window: { innerWidth: 1440, innerHeight: 900 },
    document: {
        documentElement: { dataset: { theme: 'dark' } },
        body: { appendChild() {} },
        getElementById(id) { return id === 'idle-card-label' ? idleLabelEl : null; },
        createElement() { return makeFakeElement(); },
    },
    scene: { add() {}, remove() {} },
    camera: {},
    idleCards: [],
    activeCards: [],
    particles: [],
    spreadState: 'IDLE',
    isIdleRotating: true,
    fanAngle: 0,
    carouselVelocity: -0.0035,
    idleHeldCard: null,
    idlePointedCard: null,
    handScreenPos: { x: 0, y: 0 },
    Date, Math, Map, Set, Array, Object, String, Number, Float32Array, console,
    setTimeout: () => {},
};
sandbox.globalThis = sandbox;
const ctx = vm.createContext(sandbox);

const root = path.resolve(__dirname, '..');
for (const file of ['js/deck.js', 'js/deck_order.js', 'js/utils.js', 'js/carousel.js', 'js/ui.js', 'js/particles.js']) {
    const code = fs.readFileSync(path.join(root, file), 'utf8');
    vm.runInContext(code, ctx, { filename: file });
}
// Override makeRoundedTexture in sandbox to track calls without real Canvas
sandbox.makeRoundedTexture = function (src) {
    texCount++;
    return { src, userData: { keepCached: true }, dispose() {} };
};

// 1. Shared GPU resources across all 78 idle cards
geomCount = 0; matCount = 0; texCount = 0;
vm.runInContext('createIdleFan();', ctx);
assert.strictEqual(sandbox.idleCards.length, 78, 'expected 78 idle cards');
assert.strictEqual(geomCount, 1, '78 idle cards must share 1 BoxGeometry');
assert.strictEqual(matCount, 4, '78 idle cards must share 4 base materials');
assert.strictEqual(texCount, 1, 'card back texture must be created once');

// 2. disposeObject must preserve shared geometry & materials
geomDisposeCount = 0; matDisposeCount = 0;
vm.runInContext('disposeObject(idleCards[0].mesh);', ctx);
assert.strictEqual(geomDisposeCount, 0, 'shared geometry must not be disposed');
assert.strictEqual(matDisposeCount, 0, 'shared materials must not be disposed');

// 3. Zero per-frame THREE.Color allocations in updateIdleFan
sandbox.idleCards[0].mesh.userData.isPinched = true;
colorAllocCount = 0; vec3AllocCount = 0;
vm.runInContext('for (let i = 0; i < 120; i++) updateIdleFan();', ctx);
assert.strictEqual(colorAllocCount, 0, 'updateIdleFan must allocate 0 THREE.Color per frame');
assert.strictEqual(vec3AllocCount, 0, 'updateIdleFan must allocate 0 THREE.Vector3 per frame');

// 4. Zero-reflow floating labels using cached HTML, cached dimensions, and GPU translate3d
const faceUp = sandbox.idleCards.slice(0, 3).map((c, idx) => {
    c.mesh.position.set(idx - 1, 0, 0);
    c.mesh.userData.isReversed = idx === 1;
    return c.mesh;
});
sandbox.__faceUp = faceUp;
innerHtmlWrites = 0; layoutReads = 0; leftTopWrites = 0; transformWrites = 0;
vm.runInContext('for (let i = 0; i < 200; i++) syncCardLabels(__faceUp, 3.5);', ctx);
assert.strictEqual(innerHtmlWrites, 3, 'innerHTML should only write once per card');
assert.strictEqual(layoutReads, 6, 'offsetWidth/offsetHeight should only measure once per card');
assert.strictEqual(leftTopWrites, 0, 'labels must not write layout-triggering left/top styles');
assert.strictEqual(transformWrites, 3, 'stationary labels should only write transform once');

// 5. Particle bursts use flat Float32Array velocities with zero per-particle Vector3 allocations
vec3AllocCount = 0;
vm.runInContext(`
    createAshEffect({ x: 0, y: 0, z: 0 });
    for (let i = 0; i < 10; i++) updateParticles();
`, ctx);
assert.strictEqual(vec3AllocCount, 0, 'particles must not allocate Vector3 per particle');
assert.ok(sandbox.particles[0].userData.vels instanceof Float32Array, 'particle velocities must be Float32Array');

console.log('test_performance_guards.js passed');
