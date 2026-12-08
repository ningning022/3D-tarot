/** 粒子效果：上飘湍流 / Particle ash effect (TypedArray, zero Vector3 allocations) */
function createAshEffect(pos) {
    const count = 600;
    const geo = new THREE.BufferGeometry();
    const positions = new Float32Array(count * 3);
    const vels = new Float32Array(count * 3);
    const px = pos.x, py = pos.y, pz = pos.z;
    for (let i = 0; i < count; i++) {
        const k = i * 3;
        positions[k] = px;
        positions[k + 1] = py;
        positions[k + 2] = pz;
        vels[k] = (Math.random() - 0.5) * 0.15;
        vels[k + 1] = Math.random() * 0.15;
        vels[k + 2] = (Math.random() - 0.5) * 0.15;
    }
    geo.setAttribute('position', new THREE.BufferAttribute(positions, 3));
    const mat = new THREE.PointsMaterial({ size: 0.05, color: 0xd4af37, transparent: true, blending: THREE.AdditiveBlending });
    const p = new THREE.Points(geo, mat);
    p.userData = { vels, life: 1.0 };
    scene.add(p);
    particles.push(p);
}

function updateParticles() {
    const len = particles.length;
    if (len === 0) return;
    const driftY = Math.sin(Date.now() * 0.01) * 0.005;
    for (let i = len - 1; i >= 0; i--) {
        const p = particles[i];
        p.userData.life -= 0.015;
        p.material.opacity = p.userData.life;
        const attr = p.geometry.attributes.position;
        const arr = attr.array;
        const vels = p.userData.vels;
        const total = arr.length;
        for (let k = 0; k < total; k += 3) {
            arr[k] += vels[k];
            arr[k + 1] += vels[k + 1] + driftY;
            arr[k + 2] += vels[k + 2];
        }
        attr.needsUpdate = true;
        if (p.userData.life <= 0) {
            disposeObject(p);
            scene.remove(p);
            particles.splice(i, 1);
        }
    }
}
