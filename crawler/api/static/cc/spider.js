// The Live Explorer's robotic spider.
//
// Everything here works in the *target page's* CSS pixels (document
// coordinates), the same space the backend measures links in. The view maps
// that space onto the streamed frame with the frame's own scroll offset, so
// the spider stays glued to the page while it scrolls.
//
// Legs are procedural: each foot stays planted until its hip has moved too far
// away, then steps (alternating tetrapod gait: L1 R2 L3 R4 / R1 L2 R3 L4), and
// each leg is drawn with two-bone inverse kinematics. Sizes are expressed in
// screen pixels and multiplied by `k` (page px per screen px) so the spider
// looks the same size however the page is scaled to fit.

const TAU = Math.PI * 2;
const clamp = (v, a, b) => (v < a ? a : v > b ? b : v);
const lerp = (a, b, t) => a + (b - a) * t;
const easeInOut = (t) => (t < 0.5 ? 2 * t * t : 1 - Math.pow(-2 * t + 2, 2) / 2);
const easeOut = (t) => 1 - Math.pow(1 - t, 3);
const angDiff = (a, b) => {
  let d = (b - a) % TAU;
  if (d > Math.PI) d -= TAU;
  if (d < -Math.PI) d += TAU;
  return d;
};

const CYAN = "41, 217, 255";
const GREEN = "40, 223, 160";
const PURPLE = "155, 114, 255";
const AMBER = "255, 181, 71";
const RED = "255, 82, 104";

// hipF/hipL: hip offset along / across the body; ang: rest direction from the
// heading toward the leg's side; reach: rest distance hip->foot (screen px).
const LEG_LAYOUT = [
  { hipF: 3.2, hipL: 3.0, ang: 0.62, reach: 25 },
  { hipF: 1.2, hipL: 3.9, ang: 1.22, reach: 22 },
  { hipF: -0.8, hipL: 3.9, ang: 1.92, reach: 22 },
  { hipF: -2.6, hipL: 3.0, ang: 2.5, reach: 26 },
];

export const WALK_SPEED = 230; // page px / s at 1x (matches the backend's budget)
const SIZE = 1.45; // overall on-screen size multiplier

class Spider {
  constructor() {
    this.x = 0;
    this.y = 0;
    this.heading = -Math.PI / 2;
    this.v = 0;
    this.k = 1;
    this.scale = 1;
    this.alpha = 0;
    this.legFold = 1; // 1 = extended, 0 = tucked
    this.eye = 0.55; // eye glow 0..1
    this.time = 0;
    this.legs = [];
    for (const side of [-1, 1]) {
      LEG_LAYOUT.forEach((l, i) => {
        this.legs.push({ ...l, side, group: (i + (side > 0 ? 1 : 0)) % 2, fx: 0, fy: 0, t: 1, dur: 0.14, from: null, to: null, lift: 0, reachTo: null });
      });
    }
  }

  hip(leg) {
    const k = this.k * this.scale * SIZE;
    const c = Math.cos(this.heading), s = Math.sin(this.heading);
    return [this.x + c * leg.hipF * k - s * leg.side * leg.hipL * k, this.y + s * leg.hipF * k + c * leg.side * leg.hipL * k];
  }

  rest(leg, lead = 0) {
    const [hx, hy] = this.hip(leg);
    const k = this.k * this.scale * SIZE;
    const a = this.heading + leg.side * leg.ang;
    const r = leg.reach * k * 0.92 * (0.35 + 0.65 * this.legFold);
    return [hx + Math.cos(a) * r + Math.cos(this.heading) * lead, hy + Math.sin(a) * r + Math.sin(this.heading) * lead];
  }

  plant() {
    for (const leg of this.legs) {
      [leg.fx, leg.fy] = this.rest(leg);
      leg.t = 1;
      leg.lift = 0;
    }
  }

  shift(dx, dy) {
    this.x += dx;
    this.y += dy;
    for (const leg of this.legs) {
      leg.fx += dx;
      leg.fy += dy;
      if (leg.from) { leg.from[0] += dx; leg.from[1] += dy; leg.to[0] += dx; leg.to[1] += dy; }
    }
  }

  updateLegs(dt) {
    this.time += dt;
    const k = this.k * this.scale * SIZE;
    const lead = clamp(this.v * 0.17, 0, 15 * k);
    const busy = [false, false];
    for (const leg of this.legs) if (leg.t < 1) busy[leg.group] = true;
    for (const leg of this.legs) {
      if (leg.reachTo) {
        // A front leg reaching for something (inspecting a link).
        leg.fx = lerp(leg.fx, leg.reachTo[0], clamp(dt * 9, 0, 1));
        leg.fy = lerp(leg.fy, leg.reachTo[1], clamp(dt * 9, 0, 1));
        leg.lift = 0.35;
        continue;
      }
      if (leg.t < 1) {
        leg.t = Math.min(1, leg.t + dt / leg.dur);
        const e = easeInOut(leg.t);
        leg.fx = lerp(leg.from[0], leg.to[0], e);
        leg.fy = lerp(leg.from[1], leg.to[1], e);
        leg.lift = Math.sin(Math.PI * leg.t);
        continue;
      }
      leg.lift = 0;
      const [rx, ry] = this.rest(leg, lead);
      const d = Math.hypot(leg.fx - rx, leg.fy - ry);
      if (d > leg.reach * k * 1.8) {
        leg.fx = rx; leg.fy = ry; // far off (teleport, resize): re-plant
      } else if (d > leg.reach * k * 0.34 && (!busy[1 - leg.group] || d > leg.reach * k * 0.85)) {
        // Normal alternating step; a foot left far behind may step out of turn.
        leg.from = [leg.fx, leg.fy];
        leg.to = [rx + Math.cos(this.heading) * lead * 0.6, ry + Math.sin(this.heading) * lead * 0.6];
        leg.dur = clamp(0.14 - this.v / (k * 3000), 0.06, 0.14);
        leg.t = 0;
        busy[leg.group] = true;
      }
    }
  }

  draw(ctx) {
    if (this.alpha <= 0.01) return;
    const k = this.k * this.scale * SIZE;
    const c = Math.cos(this.heading), s = Math.sin(this.heading);
    const walking = this.v > 5;
    const bob = walking ? Math.sin(this.time * 26) * 0.35 * k : Math.sin(this.time * 2.2) * 0.25 * k;
    const bx = this.x - s * bob * 0.3, by = this.y + c * bob * 0.3;
    ctx.save();
    ctx.globalAlpha = this.alpha;

    // Contrast halo so the spider reads on white and dark pages alike.
    const halo = ctx.createRadialGradient(bx, by, 2 * k, bx, by, 34 * k);
    halo.addColorStop(0, "rgba(6, 10, 18, 0.20)");
    halo.addColorStop(0.55, "rgba(6, 10, 18, 0.07)");
    halo.addColorStop(1, "rgba(6, 10, 18, 0)");
    ctx.fillStyle = halo;
    ctx.beginPath();
    ctx.arc(bx, by, 34 * k, 0, TAU);
    ctx.fill();

    // Cast shadow: the spider stands slightly above the page.
    ctx.save();
    ctx.translate(2.6 * k, 4.2 * k);
    ctx.fillStyle = "rgba(0, 0, 0, 0.22)";
    ctx.filter = "blur(2px)";
    ctx.beginPath();
    ctx.ellipse(bx - c * 5 * k, by - s * 5 * k, 13 * k, 7.5 * k, this.heading, 0, TAU);
    ctx.fill();
    ctx.filter = "none";
    ctx.strokeStyle = "rgba(0, 0, 0, 0.14)";
    ctx.lineWidth = 1.6 * k;
    ctx.lineCap = "round";
    for (const leg of this.legs) {
      const j = this._joints(leg, k);
      ctx.beginPath(); ctx.moveTo(j.hx, j.hy); ctx.lineTo(j.kx, j.ky); ctx.lineTo(j.fx, j.fy); ctx.stroke();
    }
    ctx.restore();

    // Legs.
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    for (const leg of this.legs) this._drawLeg(ctx, leg, k);

    // Abdomen.
    const ax = bx - c * 9.5 * k, ay = by - s * 9.5 * k;
    ctx.save();
    ctx.translate(ax, ay);
    ctx.rotate(this.heading);
    ctx.shadowColor = `rgba(${CYAN}, 0.35)`;
    ctx.shadowBlur = 10;
    let g = ctx.createRadialGradient(2.5 * k, -3 * k, 1 * k, 0, 0, 10 * k);
    g.addColorStop(0, "#5a6f8a");
    g.addColorStop(0.45, "#202c3d");
    g.addColorStop(1, "#090e16");
    ctx.fillStyle = g;
    ctx.beginPath();
    ctx.ellipse(0, 0, 8.6 * k, 6.6 * k, 0, 0, TAU);
    ctx.fill();
    ctx.shadowBlur = 0;
    ctx.strokeStyle = `rgba(${CYAN}, 0.45)`;
    ctx.lineWidth = 0.55 * k;
    ctx.stroke();
    // Armour plates.
    ctx.strokeStyle = "rgba(150, 185, 220, 0.25)";
    ctx.lineWidth = 0.45 * k;
    for (const px of [-3.4, 0.2, 3.6]) {
      ctx.beginPath();
      ctx.ellipse(px * k, 0, 1.3 * k, 5.6 * k * Math.sqrt(1 - (px / 9) ** 2), 0, -Math.PI / 2, Math.PI / 2);
      ctx.stroke();
    }
    // Spine light.
    const pulse = 0.55 + 0.45 * Math.sin(this.time * 3.1);
    ctx.shadowColor = `rgba(${CYAN}, 0.9)`;
    ctx.shadowBlur = 8;
    ctx.strokeStyle = `rgba(${CYAN}, ${0.5 + 0.4 * pulse})`;
    ctx.lineWidth = 0.9 * k;
    ctx.beginPath();
    ctx.moveTo(-5.4 * k, 0);
    ctx.lineTo(4.6 * k, 0);
    ctx.stroke();
    ctx.restore();

    // Cephalothorax.
    ctx.save();
    ctx.translate(bx + c * 1.2 * k, by + s * 1.2 * k);
    ctx.rotate(this.heading);
    g = ctx.createRadialGradient(1.5 * k, -2 * k, 0.5 * k, 0, 0, 7 * k);
    g.addColorStop(0, "#6d84a3");
    g.addColorStop(0.5, "#253246");
    g.addColorStop(1, "#0b111a");
    ctx.fillStyle = g;
    ctx.beginPath();
    ctx.ellipse(0, 0, 5.8 * k, 4.9 * k, 0, 0, TAU);
    ctx.fill();
    ctx.strokeStyle = `rgba(${CYAN}, 0.4)`;
    ctx.lineWidth = 0.5 * k;
    ctx.stroke();
    // Chelicerae.
    ctx.fillStyle = "#121a26";
    for (const side of [-1, 1]) {
      ctx.beginPath();
      ctx.ellipse(5.6 * k, side * 1.3 * k, 1.5 * k, 0.9 * k, side * 0.25, 0, TAU);
      ctx.fill();
    }
    // Eyes.
    const glow = clamp(this.eye, 0, 1);
    ctx.shadowColor = `rgba(${CYAN}, 1)`;
    ctx.shadowBlur = 6 + 12 * glow;
    ctx.fillStyle = `rgba(${CYAN}, ${0.75 + 0.25 * glow})`;
    for (const side of [-1, 1]) {
      ctx.beginPath();
      ctx.arc(3.3 * k, side * 1.75 * k, 1.05 * k, 0, TAU);
      ctx.fill();
      ctx.beginPath();
      ctx.arc(4.5 * k, side * 0.75 * k, 0.55 * k, 0, TAU);
      ctx.fill();
    }
    ctx.shadowBlur = 0;
    ctx.fillStyle = "rgba(255,255,255,0.85)";
    for (const side of [-1, 1]) {
      ctx.beginPath();
      ctx.arc(3.55 * k, side * 1.55 * k, 0.32 * k, 0, TAU);
      ctx.fill();
    }
    ctx.restore();
    ctx.restore();
  }

  _joints(leg, k) {
    const [hx, hy] = this.hip(leg);
    const fold = 0.35 + 0.65 * this.legFold;
    let fx = leg.fx, fy = leg.fy;
    if (fold < 0.999) {
      // Tucked legs (landing / diving): pull feet toward the hip.
      fx = lerp(hx, fx, fold);
      fy = lerp(hy, fy, fold);
    }
    const a = leg.reach * 0.64 * k, b = leg.reach * 0.74 * k;
    const dx = fx - hx, dy = fy - hy;
    let d = Math.hypot(dx, dy);
    const max = (a + b) * 0.995;
    if (d > max) { fx = hx + (dx / d) * max; fy = hy + (dy / d) * max; d = max; }
    d = Math.max(d, 0.001);
    const base = Math.atan2(fy - hy, fx - hx);
    const A = Math.acos(clamp((a * a + d * d - b * b) / (2 * a * d), -1, 1));
    // The knee bends away from the body, and rises a little more mid-step.
    const nx = -Math.sin(this.heading) * leg.side, ny = Math.cos(this.heading) * leg.side;
    let kx = hx + Math.cos(base + A) * a, ky = hy + Math.sin(base + A) * a;
    const k2x = hx + Math.cos(base - A) * a, k2y = hy + Math.sin(base - A) * a;
    if ((k2x - hx) * nx + (k2y - hy) * ny > (kx - hx) * nx + (ky - hy) * ny) { kx = k2x; ky = k2y; }
    const rise = (0.8 + leg.lift * 2.2) * k;
    return { hx, hy, kx: kx + nx * rise, ky: ky + ny * rise, fx, fy };
  }

  _drawLeg(ctx, leg, k) {
    const { hx, hy, kx, ky, fx, fy } = this._joints(leg, k);
    const mx = lerp(kx, fx, 0.45), my = lerp(ky, fy, 0.45);
    // Femur: dark armour with a cool highlight along the top edge.
    ctx.strokeStyle = "#101823";
    ctx.lineWidth = 2.5 * k;
    ctx.beginPath(); ctx.moveTo(hx, hy); ctx.lineTo(kx, ky); ctx.stroke();
    ctx.strokeStyle = "rgba(165, 198, 232, 0.6)";
    ctx.lineWidth = 0.75 * k;
    ctx.beginPath(); ctx.moveTo(hx - 0.35 * k, hy - 0.35 * k); ctx.lineTo(kx - 0.35 * k, ky - 0.35 * k); ctx.stroke();
    // Tibia, tapering to a claw.
    ctx.strokeStyle = "#101823";
    ctx.lineWidth = 1.9 * k;
    ctx.beginPath(); ctx.moveTo(kx, ky); ctx.lineTo(mx, my); ctx.stroke();
    ctx.lineWidth = 1.15 * k;
    ctx.beginPath(); ctx.moveTo(mx, my); ctx.lineTo(fx, fy); ctx.stroke();
    ctx.strokeStyle = "rgba(130, 170, 210, 0.5)";
    ctx.lineWidth = 0.5 * k;
    ctx.beginPath(); ctx.moveTo(kx - 0.3 * k, ky - 0.3 * k); ctx.lineTo(mx - 0.3 * k, my - 0.3 * k); ctx.stroke();
    // Joint servos with a faint blue light.
    ctx.fillStyle = "#26364b";
    ctx.beginPath(); ctx.arc(kx, ky, 1.45 * k, 0, TAU); ctx.fill();
    ctx.fillStyle = `rgba(${CYAN}, ${0.45 + 0.45 * leg.lift})`;
    ctx.beginPath(); ctx.arc(kx, ky, 0.55 * k, 0, TAU); ctx.fill();
    ctx.fillStyle = "#1b2636";
    ctx.beginPath(); ctx.arc(mx, my, 0.85 * k, 0, TAU); ctx.fill();
    // Foot tip.
    ctx.fillStyle = leg.lift > 0.05 ? "rgba(160, 195, 230, 0.7)" : "#0a1018";
    ctx.beginPath(); ctx.arc(fx, fy, 0.7 * k, 0, TAU); ctx.fill();
  }
}

// ---------------------------------------------------------------------------
// Controller: turns explorer events into animations, and calls `done()` when
// each one finishes so the backend can take the next real step.
// ---------------------------------------------------------------------------

export class SpiderController {
  constructor() {
    this.spider = new Spider();
    this.view = { vw: 1280, vh: 800, sx: 0, sy: 0 };
    this.k = 1;
    this.speed = 1;
    this.reduced = false;
    this.task = null;
    this.effects = [];
    this.thread = null; // {ax, ay, len (0..1), alpha}
    this.caption = "";
    this.visible = false;
  }

  setScale(k) {
    this.k = k;
    this.spider.k = k;
  }

  /** Finish whatever is running now (its ack is sent) before starting another. */
  _start(task) {
    if (this.task && this.task.done) {
      const prev = this.task;
      this.task = null;
      prev.done();
    }
    task.t = 0;
    this.task = task;
  }

  _finish() {
    const task = this.task;
    this.task = null;
    if (task && task.done) task.done();
  }

  // -- actions -----------------------------------------------------------------
  land(at, done) {
    const sp = this.spider;
    const topY = this.view.sy;
    sp.x = clamp(at.x, 30, this.view.vw - 30);
    sp.y = topY - 40 * this.k;
    sp.heading = Math.PI / 2;
    sp.alpha = 1;
    sp.scale = 1;
    sp.legFold = 0.15;
    sp.v = 0;
    sp.plant();
    this.visible = true;
    this.caption = "Landing";
    const toY = clamp(at.y, topY + 50 * this.k, topY + this.view.vh - 50 * this.k);
    this._start({ type: "land", fromY: sp.y, toY, ax: sp.x, ay: topY, dur: this.reduced ? 0.25 : 0.95 / this.speed, done });
  }

  walkTo(box, frameSy, done) {
    const sp = this.spider;
    const k = this.k;
    const by = box.pinned ? box.y + frameSy : box.y;
    const cx = box.x + box.w / 2, cy = by + box.h / 2;
    // Stop just left of the link (or below it when it hugs the left edge), facing it.
    let tx = box.x - 19 * k, ty = cy + 2 * k;
    if (tx < 24 * k) { tx = Math.min(box.x + 16 * k, cx); ty = by + box.h + 21 * k; }
    this.caption = box.text ? `Walking to “${box.text}”` : "Walking to link";
    if (!this.visible) {
      sp.x = tx; sp.y = ty; sp.alpha = 1; sp.legFold = 1; sp.plant(); this.visible = true;
    }
    if (this.reduced) {
      this._start({ type: "fade-move", tx, ty, face: Math.atan2(cy - ty, cx - tx), dur: 0.3, done });
      return;
    }
    const path = makePath(sp.x, sp.y, tx, ty, k);
    this._start({ type: "walk", path, i: 1, face: Math.atan2(cy - ty, cx - tx), facing: false, maxT: 14, done });
    this.effects.push({ type: "target", box: { ...box, y: by, pinned: false }, t: 0, life: 99, color: CYAN, task: this.task });
  }

  inspect(box, frameSy, state, done) {
    const sp = this.spider;
    const by = box.pinned ? box.y + frameSy : box.y;
    const b = { ...box, y: by, pinned: false };
    const color = state === "fetched" ? PURPLE : state === "failed" ? RED : state === "skipped" ? AMBER : GREEN;
    this.caption = box.text ? `Inspecting “${box.text}”` : "Inspecting link";
    this._clearTargets();
    if (!this.reduced) {
      // Front legs reach onto the link.
      const front = this.spider.legs.filter((l) => l.hipF > 3);
      front.forEach((leg) => {
        // Touch the near edge of the link, on the leg's own side.
        const [hx, hy] = sp.hip(leg);
        const tx = clamp(hx, b.x, b.x + b.w), ty = clamp(hy, by, by + b.h);
        const d = Math.hypot(tx - hx, ty - hy) || 1;
        const lim = leg.reach * this.k * SIZE * 1.15;
        leg.reachTo = d > lim ? [hx + ((tx - hx) / d) * lim, hy + ((ty - hy) / d) * lim] : [tx, ty];
      });
      this.thread = { ax: b.x + b.w * 0.15, ay: by + b.h / 2, len: 0, alpha: 1, fromSpider: true };
    }
    this.effects.push({ type: "inspect", box: b, t: 0, life: (this.reduced ? 0.4 : 1.25) / this.speed, color });
    this._start({ type: "inspect", dur: (this.reduced ? 0.4 : 1.25) / this.speed, done });
    sp.eye = 1;
  }

  transition(kind, box, frameSy, done) {
    const sp = this.spider;
    this._releaseLegs();
    this.thread = null;
    if (!this.visible) { done(); return; }
    if (kind === "follow" && box) {
      const by = box.pinned ? box.y + frameSy : box.y;
      this.caption = "Following link";
      this.effects.push({ type: "ripple", x: box.x + box.w / 2, y: by + box.h / 2, t: 0, life: 0.8, color: CYAN });
      this._start({ type: "dive", fx: sp.x, fy: sp.y, tx: box.x + Math.min(box.w / 2, 30), ty: by + box.h / 2, dur: this.reduced ? 0.2 : 0.55 / this.speed, done });
    } else {
      this.caption = kind === "seed" ? "Opening the seed page" : "Jumping to next page";
      this._start({ type: "rappel", fromY: sp.y, dur: this.reduced ? 0.2 : 0.6 / this.speed, done });
    }
  }

  returnUp(done) {
    this._releaseLegs();
    this.caption = "Returning to the linking page";
    if (!this.visible) { done(); return; }
    this._start({ type: "rappel", fromY: this.spider.y, dur: this.reduced ? 0.2 : 0.6 / this.speed, done });
  }

  scan(done) {
    this.caption = "Scanning page structure";
    this.spider.eye = 1;
    if (!this.reduced) this.effects.push({ type: "radar", t: 0, life: 1.15 / this.speed });
    this._start({ type: "scan", dur: (this.reduced ? 0.3 : 1.15) / this.speed, h0: this.spider.heading, done });
  }

  collect(sources, done) {
    this.caption = "Collecting extracted data";
    this.spider.eye = 1;
    if (!this.reduced) {
      sources.slice(0, 16).forEach((p, i) => {
        this.effects.push({ type: "particle", x: p.x, y: p.y, t: -i * 0.04, life: 0.85 / this.speed, color: p.color || GREEN });
      });
    }
    this._start({ type: "collect", dur: (this.reduced ? 0.3 : 1.25) / this.speed, done });
  }

  confused(text) {
    this.caption = text || "Can't open that";
    if (!this.visible) return;
    this.effects.push({ type: "shake", t: 0, life: 0.6 });
  }

  sparkle(box, frameSy, color = GREEN) {
    const by = box.pinned ? box.y + frameSy : box.y;
    this.effects.push({ type: "spark", box: { ...box, y: by }, t: 0, life: 1.4, color });
  }

  idle(text) {
    this._releaseLegs();
    this.caption = text || "";
  }

  _releaseLegs() {
    for (const leg of this.spider.legs) leg.reachTo = null;
  }

  _clearTargets() {
    this.effects = this.effects.filter((e) => e.type !== "target");
  }

  // -- frame update ------------------------------------------------------------
  update(dt) {
    const sp = this.spider;
    const task = this.task;
    sp.eye = lerp(sp.eye, 0.55, clamp(dt * 1.5, 0, 1));
    if (task) {
      task.t += dt;
      const p = task.dur ? clamp(task.t / task.dur, 0, 1) : 0;
      switch (task.type) {
        case "land": {
          const e = easeOut(p);
          sp.y = lerp(task.fromY, task.toY, e);
          sp.legFold = clamp((p - 0.45) / 0.55, 0.15, 1);
          this.thread = { ax: task.ax, ay: task.ay, len: 1, alpha: 1 - clamp((p - 0.8) / 0.2, 0, 1) };
          sp.heading += angDiff(sp.heading, Math.PI / 2 - 0.9) * clamp(dt * 3 * p, 0, 1);
          if (p >= 1) { this.thread = null; sp.plant(); this._finish(); }
          break;
        }
        case "walk":
          this._walk(task, dt);
          break;
        case "fade-move": {
          sp.alpha = p < 0.5 ? 1 - p * 2 : (p - 0.5) * 2;
          if (p >= 0.5 && !task.moved) { sp.x = task.tx; sp.y = task.ty; sp.heading = task.face; sp.plant(); task.moved = true; }
          if (p >= 1) { sp.alpha = 1; this._finish(); }
          break;
        }
        case "inspect": {
          if (this.thread) this.thread.len = clamp(task.t / (0.25 / this.speed), 0, 1);
          if (p > 0.8 && this.thread) this.thread.alpha = 1 - (p - 0.8) / 0.2;
          if (p >= 1) { this.thread = null; this._releaseLegs(); this._finish(); }
          break;
        }
        case "dive": {
          const e = easeInOut(p);
          sp.x = lerp(task.fx, task.tx, e);
          sp.y = lerp(task.fy, task.ty, e);
          sp.scale = lerp(1, 0.25, e);
          sp.alpha = 1 - clamp((p - 0.55) / 0.45, 0, 1);
          sp.legFold = 1 - e * 0.8;
          if (p >= 1) { this.visible = false; sp.alpha = 0; sp.scale = 1; this._finish(); }
          break;
        }
        case "rappel": {
          const e = easeInOut(p);
          const top = this.view.sy - 50 * this.k;
          sp.y = lerp(task.fromY, top, e);
          sp.legFold = 1 - 0.8 * e;
          this.thread = { ax: sp.x, ay: this.view.sy, len: 1, alpha: 1 };
          if (p >= 1) { this.thread = null; this.visible = false; sp.alpha = 0; this._finish(); }
          break;
        }
        case "scan": {
          sp.heading = task.h0 + Math.sin(p * Math.PI * 2) * 0.28 * (1 - p);
          if (p >= 1) this._finish();
          break;
        }
        case "collect":
          if (p >= 1) this._finish();
          break;
      }
    } else {
      sp.v = Math.max(0, sp.v - 900 * dt);
    }
    this._keepInView();
    sp.updateLegs(dt);
    for (const e of this.effects) e.t += dt;
    this.effects = this.effects.filter((e) => e.t < e.life && (e.type !== "target" || e.task === this.task));
  }

  _walk(task, dt) {
    const sp = this.spider;
    const k = this.k;
    const last = task.path.length - 1;
    let [wx, wy] = task.path[task.i];
    let dist = Math.hypot(wx - sp.x, wy - sp.y);
    while (dist < 6 * k && task.i < last) {
      task.i++;
      [wx, wy] = task.path[task.i];
      dist = Math.hypot(wx - sp.x, wy - sp.y);
    }
    const remaining = dist + task.path.remaining[task.i];
    if (task.facing || (task.i === last && dist < 2.5 * k) || task.t > task.maxT) {
      if (!task.facing) { sp.x = task.path[last][0]; sp.y = task.path[last][1]; task.facing = true; sp.v = 0; }
      const d = angDiff(sp.heading, task.face);
      sp.heading += clamp(d, -7 * dt, 7 * dt);
      if (Math.abs(d) < 0.05) this._finish();
      return;
    }
    const desired = Math.atan2(wy - sp.y, wx - sp.x);
    const turn = angDiff(sp.heading, desired);
    sp.heading += clamp(turn, -6.5 * dt, 6.5 * dt);
    const vmax = WALK_SPEED * this.speed;
    const target = vmax * clamp(remaining / (80 * k), 0.12, 1) * (Math.abs(turn) > 1.1 ? 0.3 : 1);
    sp.v += clamp(target - sp.v, -900 * dt, 520 * dt);
    const step = Math.min(sp.v * dt, remaining);
    sp.x += Math.cos(sp.heading) * step;
    sp.y += Math.sin(sp.heading) * step;
  }

  _keepInView() {
    if (!this.visible || (this.task && (this.task.type === "land" || this.task.type === "rappel"))) return;
    const sp = this.spider, k = this.k, v = this.view;
    const top = v.sy + 26 * k, bottom = v.sy + v.vh - 26 * k;
    const left = v.sx + 24 * k, right = v.sx + v.vw - 24 * k;
    const dx = sp.x < left ? left - sp.x : sp.x > right ? right - sp.x : 0;
    const dy = sp.y < top ? top - sp.y : sp.y > bottom ? bottom - sp.y : 0;
    if (dx || dy) sp.shift(dx, dy);
  }

  get screenAnchor() {
    return this.visible ? { x: this.spider.x, y: this.spider.y } : null;
  }

  get busy() {
    return !!this.task || this.effects.length > 0 || this.spider.v > 0;
  }

  // -- drawing -----------------------------------------------------------------
  draw(ctx, frameSy) {
    const k = this.k;
    for (const e of this.effects) this._drawEffect(ctx, e, k, frameSy);
    if (this.thread && this.visible) {
      const sp = this.spider;
      const c = Math.cos(sp.heading), s = Math.sin(sp.heading);
      const fromX = this.thread.fromSpider ? sp.x + c * 6 * k : sp.x - c * 17 * k;
      const fromY = this.thread.fromSpider ? sp.y + s * 6 * k : sp.y - s * 17 * k;
      const t = this.thread.len;
      const ex = lerp(fromX, this.thread.ax, t), ey = lerp(fromY, this.thread.ay, t);
      ctx.save();
      ctx.globalAlpha = this.thread.alpha;
      ctx.strokeStyle = "rgba(225, 245, 255, 0.95)";
      ctx.shadowColor = `rgba(${CYAN}, 0.9)`;
      ctx.shadowBlur = 6;
      ctx.lineWidth = 0.8 * k;
      ctx.beginPath();
      ctx.moveTo(fromX, fromY);
      const mx = (fromX + ex) / 2, my = (fromY + ey) / 2 + Math.hypot(ex - fromX, ey - fromY) * 0.06;
      ctx.quadraticCurveTo(mx, my, ex, ey);
      ctx.stroke();
      ctx.restore();
    }
    const shake = this.effects.find((e) => e.type === "shake");
    if (shake) {
      const off = Math.sin(shake.t * 60) * 2.2 * k * (1 - shake.t / shake.life);
      this.spider.x += off;
      this.spider.draw(ctx);
      this.spider.x -= off;
    } else {
      this.spider.draw(ctx);
    }
  }

  _drawEffect(ctx, e, k, frameSy) {
    const p = clamp(e.t / e.life, 0, 1);
    if (e.t < 0) return;
    ctx.save();
    switch (e.type) {
      case "target": {
        const b = e.box;
        const pulse = 0.5 + 0.5 * Math.sin(e.t * 6);
        ctx.strokeStyle = `rgba(${e.color}, ${0.45 + 0.35 * pulse})`;
        ctx.shadowColor = `rgba(${e.color}, 0.8)`;
        ctx.shadowBlur = 10;
        ctx.lineWidth = 1.4 * k;
        ctx.setLineDash([4 * k, 3 * k]);
        ctx.lineDashOffset = -e.t * 20 * k;
        roundRect(ctx, b.x - 3 * k, b.y - 2 * k, b.w + 6 * k, b.h + 4 * k, 3 * k);
        ctx.stroke();
        break;
      }
      case "inspect": {
        const b = e.box;
        const fade = p > 0.85 ? 1 - (p - 0.85) / 0.15 : 1;
        ctx.globalAlpha = fade;
        ctx.fillStyle = `rgba(${e.color}, 0.12)`;
        ctx.strokeStyle = `rgba(${e.color}, 0.95)`;
        ctx.shadowColor = `rgba(${e.color}, 0.9)`;
        ctx.shadowBlur = 14;
        ctx.lineWidth = 1.6 * k;
        roundRect(ctx, b.x - 3 * k, b.y - 2 * k, b.w + 6 * k, b.h + 4 * k, 3 * k);
        ctx.fill();
        ctx.stroke();
        // Scanning sweep across the link.
        const sx = b.x - 3 * k + (b.w + 6 * k) * clamp((p - 0.15) / 0.6, 0, 1);
        ctx.shadowBlur = 8;
        ctx.strokeStyle = `rgba(${e.color}, 0.9)`;
        ctx.lineWidth = 1.2 * k;
        ctx.beginPath();
        ctx.moveTo(sx, b.y - 5 * k);
        ctx.lineTo(sx, b.y + b.h + 5 * k);
        ctx.stroke();
        break;
      }
      case "spark": {
        const b = e.box;
        ctx.globalAlpha = 1 - p;
        ctx.strokeStyle = `rgba(${e.color}, 0.9)`;
        ctx.lineWidth = 1.2 * k;
        const grow = p * 5 * k;
        roundRect(ctx, b.x - 2 * k - grow, b.y - 2 * k - grow, b.w + 4 * k + grow * 2, b.h + 4 * k + grow * 2, 3 * k);
        ctx.stroke();
        break;
      }
      case "ripple": {
        ctx.globalAlpha = 1 - p;
        ctx.strokeStyle = `rgba(${e.color}, 0.9)`;
        ctx.lineWidth = 1.5 * k;
        for (const off of [0, 0.25]) {
          const q = clamp(p - off, 0, 1);
          ctx.beginPath();
          ctx.arc(e.x, e.y, q * 46 * k, 0, TAU);
          ctx.stroke();
        }
        break;
      }
      case "radar": {
        const sp = this.spider;
        for (const off of [0, 0.22, 0.44]) {
          const q = clamp((p - off) / 0.56, 0, 1);
          if (q <= 0 || q >= 1) continue;
          ctx.globalAlpha = (1 - q) * 0.8;
          ctx.strokeStyle = `rgba(${CYAN}, 0.85)`;
          ctx.lineWidth = 1.2 * k;
          ctx.beginPath();
          ctx.arc(sp.x, sp.y, 8 * k + q * 150 * k, 0, TAU);
          ctx.stroke();
        }
        break;
      }
      case "particle": {
        const sp = this.spider;
        const e2 = easeInOut(p);
        const x = lerp(e.x, sp.x, e2), y = lerp(e.y, sp.y, e2) - Math.sin(p * Math.PI) * 30 * k;
        ctx.globalAlpha = p < 0.85 ? 1 : (1 - p) / 0.15;
        ctx.fillStyle = `rgba(${e.color}, 1)`;
        ctx.shadowColor = `rgba(${e.color}, 1)`;
        ctx.shadowBlur = 8;
        ctx.beginPath();
        ctx.arc(x, y, 1.8 * k, 0, TAU);
        ctx.fill();
        break;
      }
    }
    ctx.restore();
  }
}

export const LINK_COLORS = {
  queued: GREEN, fetching: CYAN, fetched: PURPLE, failed: RED, skipped: AMBER, in: CYAN,
};

/** Rounded rect path (works where ctx.roundRect is missing). */
export function roundRect(ctx, x, y, w, h, r) {
  r = Math.min(r, w / 2, h / 2);
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.arcTo(x + w, y, x + w, y + h, r);
  ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r);
  ctx.arcTo(x, y, x + w, y, r);
  ctx.closePath();
}

/** A gently curved path with evenly spaced waypoints (no teleporting). */
function makePath(x0, y0, x1, y1, k) {
  const dx = x1 - x0, dy = y1 - y0;
  const len = Math.hypot(dx, dy);
  const bend = (len > 120 * k ? 0.16 : 0.08) * len * (Math.random() < 0.5 ? -1 : 1);
  const cx = (x0 + x1) / 2 - (dy / (len || 1)) * bend;
  const cy = (y0 + y1) / 2 + (dx / (len || 1)) * bend;
  const n = Math.max(2, Math.ceil(len / (36 * k)));
  const pts = [];
  for (let i = 0; i <= n; i++) {
    const t = i / n;
    pts.push([
      (1 - t) * (1 - t) * x0 + 2 * (1 - t) * t * cx + t * t * x1,
      (1 - t) * (1 - t) * y0 + 2 * (1 - t) * t * cy + t * t * y1,
    ]);
  }
  const remaining = new Array(pts.length).fill(0);
  for (let i = pts.length - 2; i >= 0; i--) {
    remaining[i] = remaining[i + 1] + Math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]);
  }
  pts.remaining = remaining;
  return pts;
}
