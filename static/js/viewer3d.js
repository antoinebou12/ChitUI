/** 3D view of a model standing on the printer's build plate. Units are millimetres, Z is up. */
import * as THREE from 'three';
import { OrbitControls } from '../vendor/three/OrbitControls.js';
import { STLLoader } from '../vendor/three/STLLoader.js';

const STAGE = 0x141924;
const RESIN = 0xc9cfd6;
const SUPPORT = 0x7d8796;
const SHIELD = 0xf08a00;
const EXPOSURE = 0x8f7bff;
const UNCUT = 1e6;
const STEEP = -Math.SQRT1_2; // faces leaning out more than 45 degrees

export class Viewer {
  constructor(box) {
    this.box = box;
    this.renderer = new THREE.WebGLRenderer({ antialias: true }); // throws without WebGL
    this.renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
    this.renderer.localClippingEnabled = true;
    this.renderer.setClearColor(STAGE);
    box.append(this.renderer.domElement);

    this.scene = new THREE.Scene();
    this.scene.add(new THREE.HemisphereLight(0xffffff, 0x3a4354, 1.6));
    this.camera = new THREE.PerspectiveCamera(35, 1, 0.5, 5000);
    this.camera.up.set(0, 0, 1);
    const sun = new THREE.DirectionalLight(0xffffff, 2.2); // fixed to the camera, up and to the left
    sun.position.set(-1, 1.2, 1);
    this.camera.add(sun);
    this.scene.add(this.camera);

    this.controls = new OrbitControls(this.camera, this.renderer.domElement);
    this.controls.maxPolarAngle = Math.PI * 0.95;
    this.controls.addEventListener('change', () => this.draw());

    this.cut = new THREE.Plane(new THREE.Vector3(0, 0, -1), UNCUT);
    this.parts = new THREE.Group();
    this.plate = new THREE.Group();
    this.scene.add(this.parts, this.plate);
    this.light = new THREE.Mesh(new THREE.PlaneGeometry(1, 1),
      new THREE.MeshBasicMaterial({ color: EXPOSURE, transparent: true, opacity: 0.07, side: THREE.DoubleSide, depthWrite: false }));
    const rim = new THREE.EdgesGeometry(this.light.geometry);
    this.light.add(new THREE.LineSegments(rim, new THREE.LineBasicMaterial({ color: EXPOSURE })));
    this.light.visible = false;
    this.scene.add(this.light);

    this.setPlate([218, 123, 260]);
    new ResizeObserver(() => this.resize()).observe(box);
    this.resize();
    this.frame();
  }

  /** Drawn on demand: an idle page costs no GPU time. */
  draw() {
    if (this.queued) return;
    this.queued = true;
    requestAnimationFrame(() => {
      this.queued = false;
      this.renderer.render(this.scene, this.camera);
    });
  }

  resize() {
    const { clientWidth: width, clientHeight: height } = this.box;
    if (!width || !height) return;
    this.renderer.setSize(width, height);
    this.camera.aspect = width / height;
    this.camera.updateProjectionMatrix();
    this.draw();
  }

  setPlate([width, depth, height]) {
    this.size = [width, depth, height];
    discard(this.plate);
    const grid = [];
    for (let x = 0; x <= width / 2; x += 10) for (const s of [x, -x]) grid.push(s, -depth / 2, 0, s, depth / 2, 0);
    for (let y = 0; y <= depth / 2; y += 10) for (const s of [y, -y]) grid.push(-width / 2, s, 0, width / 2, s, 0);
    this.plate.add(lines(grid, 0x3a4456));
    const edges = new THREE.EdgesGeometry(new THREE.BoxGeometry(width, depth, height));
    edges.translate(0, 0, height / 2);
    this.plate.add(new THREE.LineSegments(edges, new THREE.LineBasicMaterial({ color: 0x566072 })));
    this.light.scale.set(width, depth, 1);
    this.draw();
  }

  /** Show STL files given as ArrayBuffers. */
  show(model, supports) {
    discard(this.parts);
    this.body = this.add(model, RESIN);
    if (supports) this.add(supports, SUPPORT);
    this.single = [...this.parts.children];
    this.setOverhangs(this.overhangs);
  }

  add(buffer, colour) {
    const geometry = new STLLoader().parse(buffer);
    geometry.computeBoundingBox();
    const clippingPlanes = [this.cut];
    const outside = new THREE.Mesh(geometry, new THREE.MeshStandardMaterial({ color: colour, roughness: 0.62, clippingPlanes }));
    // Seen through the cut, inner faces read as a solid, freshly exposed cross-section.
    const inside = new THREE.Mesh(geometry, new THREE.MeshBasicMaterial({ color: EXPOSURE, side: THREE.BackSide, clippingPlanes }));
    this.parts.add(outside, inside);
    return outside;
  }

  clear() {
    discard(this.parts);
    this.body = null;
    this.setCut(null);
  }

  /** Show the model at every [x, y] in `places`. Copies share their geometry. */
  setCopies(places) {
    if (!this.body) return;
    this.parts.clear();
    for (const [x, y] of places) {
      for (const part of this.single) {
        const copy = this.parts.children.includes(part) ? part.clone() : part;
        copy.position.set(x, y, 0);
        this.parts.add(copy);
      }
    }
    this.draw();
  }

  /** Hide everything above `z`, as if printing had reached that height. Null shows it all. */
  setCut(z) {
    this.cut.constant = z ?? UNCUT;
    this.light.visible = z !== null;
    this.light.position.z = z ?? 0;
    this.draw();
  }

  /** Colour the undersides that need support. */
  setOverhangs(on) {
    this.overhangs = on;
    if (!this.body) return;
    const { geometry, material } = this.body;
    if (on && !geometry.attributes.color) {
      const { position, normal } = geometry.attributes;
      const colours = new Float32Array(position.count * 3);
      const [plain, steep] = [new THREE.Color(RESIN), new THREE.Color(SHIELD)];
      for (let i = 0; i < position.count; i += 3) {
        const middle = (position.getZ(i) + position.getZ(i + 1) + position.getZ(i + 2)) / 3;
        const colour = normal.getZ(i) < STEEP && middle > 0.3 ? steep : plain;
        for (let v = 0; v < 3; v += 1) colour.toArray(colours, (i + v) * 3);
      }
      geometry.setAttribute('color', new THREE.BufferAttribute(colours, 3));
    }
    material.vertexColors = Boolean(on);
    material.color.set(on ? 0xffffff : RESIN);
    material.needsUpdate = true;
    this.draw();
  }

  /** Point the camera at the model, or at the empty plate. */
  frame() {
    const box = new THREE.Box3();
    if (this.parts.children.length) box.setFromObject(this.parts);
    else box.setFromObject(this.plate).max.setZ(this.size[2] * 0.4);
    const sphere = box.getBoundingSphere(new THREE.Sphere());
    const angle = THREE.MathUtils.degToRad(this.camera.fov / 2);
    const distance = (sphere.radius / Math.sin(angle)) * Math.max(1, 1 / this.camera.aspect) * 1.05;
    this.camera.position.copy(sphere.center).add(new THREE.Vector3(-0.45, -1, 0.5).normalize().multiplyScalar(distance));
    this.controls.target.copy(sphere.center);
    this.controls.update();
    this.draw();
  }
}

function lines(points, colour) {
  const geometry = new THREE.BufferGeometry().setAttribute('position', new THREE.Float32BufferAttribute(points, 3));
  return new THREE.LineSegments(geometry, new THREE.LineBasicMaterial({ color: colour }));
}

function discard(group) {
  group.children.forEach((child) => { child.geometry.dispose(); child.material.dispose(); });
  group.clear();
}
