// The centered #result-display banner has been retired in favor of the
// per-card label (#idle-card-label). showUI/hideUI remain as no-ops so
// any legacy caller stays harmless.
function showUI() {}

function hideUI() {}

let _idleLabelEl = null;
let _idleLabelVisible = false;

function _getIdleLabelEl() {
    if (!_idleLabelEl && typeof document !== 'undefined') {
        _idleLabelEl = document.getElementById('idle-card-label');
    }
    return _idleLabelEl;
}

function _cardLabelKey(data) {
    return `${data.zh}|${data.en}|${data.isReversed ? 1 : 0}`;
}

function _renderLabelHtml(data) {
    const orient = data.isReversed
        ? '<span class="idle-label-orient reversed">逆位 / REVERSED</span>'
        : '<span class="idle-label-orient upright">正位 / UPRIGHT</span>';
    return `<span class="idle-label-zh">${zhWithRoman(data.zh)}</span>`
        + `<span class="idle-label-en">${data.en}</span>`
        + orient;
}

/**
 * Update a floating label element without per-frame DOM thrashing:
 *   - Only rewrites innerHTML when card identity/orientation changes
 *   - Caches measured width/height so offsetWidth/offsetHeight never reflow per frame
 *   - Positions via GPU-composited translate3d() and skips no-op style writes
 */
function _applyFloatingLabel(el, data, screenX, screenY) {
    const key = _cardLabelKey(data);
    let needsMeasure = false;
    if (el.dataset.cardKey !== key) {
        el.innerHTML = _renderLabelHtml(data);
        el.dataset.cardKey = key;
        needsMeasure = true;
    }
    if (!el._visible) {
        el.style.display = 'block';
        el.style.opacity = '1';
        el._visible = true;
        if (!el._cachedW || !el._cachedH) needsMeasure = true;
    }
    if (needsMeasure) {
        el._cachedW = el.offsetWidth || 200;
        el._cachedH = el.offsetHeight || 90;
    }
    const elW = el._cachedW || 200;
    const elH = el._cachedH || 90;
    const winW = window.innerWidth;
    const winH = window.innerHeight;
    const clampedX = Math.round(Math.max(elW / 2, Math.min(winW - elW / 2, screenX)) * 2) / 2;
    const clampedY = Math.round(Math.max(0, Math.min(winH - elH - 8, screenY)) * 2) / 2;
    if (el._lastX !== clampedX || el._lastY !== clampedY) {
        el._lastX = clampedX;
        el._lastY = clampedY;
        el.style.transform = `translate3d(${clampedX}px, ${clampedY}px, 0) translateX(-50%)`;
    }
}

/**
 * 在待机状态显示随轮盘牌移动的标签 / Show label following the carousel card
 * @param {Object} data  - card userData { zh, en }
 * @param {number} screenX - CSS pixel X
 * @param {number} screenY - CSS pixel Y (bottom of card)
 */
function showIdleLabel(data, screenX, screenY) {
    const el = _getIdleLabelEl();
    if (!el) return;
    _applyFloatingLabel(el, data, screenX, screenY);
    _idleLabelVisible = true;
}

function hideIdleLabel() {
    if (!_idleLabelVisible) return;
    const el = _getIdleLabelEl();
    if (el) {
        el.style.opacity = '0';
        el.style.display = 'none';
        el._visible = false;
    }
    _idleLabelVisible = false;
}

const _labelBottomPt = new THREE.Vector3();

/**
 * 将持牌底边投影到屏幕，显示跟随标签
 * @param {THREE.Mesh} mesh       - 正在被持有的牌
 * @param {number}     geoHeight  - 该牌 BoxGeometry 的原始高度（未缩放）
 */
function _showLabelForCard(mesh, geoHeight) {
    mesh.getWorldPosition(_labelBottomPt);
    // 底边中点 = 世界坐标Y - 半高 * 缩放
    _labelBottomPt.y -= (geoHeight / 2) * mesh.scale.y;
    _labelBottomPt.project(camera);
    const screenX = (_labelBottomPt.x * 0.5 + 0.5) * window.innerWidth;
    const screenY = (-_labelBottomPt.y * 0.5 + 0.5) * window.innerHeight + 12;
    showIdleLabel(mesh.userData, screenX, screenY);
}

// ── Per-card label pool ─────────────────────────────────────
// Each face-up active card gets its own DOM label that follows it,
// so multiple flipped cards all show their names at the same time.
const _cardLabelPool = new Map(); // uuid -> HTMLElement
let _hasVisibleCardLabels = false;

function _ensureCardLabel(uuid) {
    let el = _cardLabelPool.get(uuid);
    if (el) return el;
    el = document.createElement('div');
    el.className = 'card-label-floating';
    el.dataset.cardUuid = uuid;
    document.body.appendChild(el);
    _cardLabelPool.set(uuid, el);
    return el;
}

function showLabelForActiveCard(mesh, geoHeight) {
    if (!mesh || !mesh.uuid) return;
    mesh.getWorldPosition(_labelBottomPt);
    _labelBottomPt.y -= (geoHeight / 2) * mesh.scale.y;
    _labelBottomPt.project(camera);
    const screenX = (_labelBottomPt.x * 0.5 + 0.5) * window.innerWidth;
    const screenY = (-_labelBottomPt.y * 0.5 + 0.5) * window.innerHeight + 12;
    const el = _ensureCardLabel(mesh.uuid);
    _applyFloatingLabel(el, mesh.userData, screenX, screenY);
    el._frame = _labelFrame;
    _hasVisibleCardLabels = true;
}

let _labelFrame = 0;

function syncCardLabels(visibleMeshes, geoHeight) {
    _labelFrame++;
    const count = visibleMeshes.length;
    for (let i = 0; i < count; i++) {
        showLabelForActiveCard(visibleMeshes[i], geoHeight);
    }
    if (!_hasVisibleCardLabels && count === 0) return;
    let anyVisible = false;
    _cardLabelPool.forEach(el => {
        if (el._frame !== _labelFrame) {
            if (el._visible) {
                el.style.opacity = '0';
                el.style.display = 'none';
                el._visible = false;
            }
        } else {
            anyVisible = true;
        }
    });
    _hasVisibleCardLabels = anyVisible;
}

function clearAllCardLabels() {
    if (!_hasVisibleCardLabels) return;
    _cardLabelPool.forEach(el => {
        if (el._visible) {
            el.style.opacity = '0';
            el.style.display = 'none';
            el._visible = false;
        }
    });
    _hasVisibleCardLabels = false;
}

function disposeCardLabel(uuid) {
    const el = _cardLabelPool.get(uuid);
    if (el && el.parentNode) el.parentNode.removeChild(el);
    _cardLabelPool.delete(uuid);
}
