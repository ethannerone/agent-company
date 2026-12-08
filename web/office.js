// The office floor (Phaser 3). Pure view: everything shown comes from the /api snapshot.
"use strict";

const W = 1200, H = 720;
const STATUS = {
  working: { color: 0x3ddc84, label: "working" },
  waiting_owner: { color: 0xffb020, label: "waiting on you" },
  escalated: { color: 0xff4d4d, label: "escalated" },
  idle: { color: 0x9aa3b5, label: "idle" },
  asleep: { color: 0x5b6b8a, label: "asleep" },
};

function layoutRooms(state) {
  const depts = state.departments.slice().sort((a, b) => (b.active - a.active) || (b.headcount - a.headcount));
  // Width follows headcount; a lead-only room stays narrow so busier rooms keep their desks on one row.
  const room = (d) => ({ key: d.key, name: d.name, kind: "department", active: d.active, dept: d,
                         weight: d.headcount <= 1 ? 1.6 : Math.max(2, Math.min(4, d.headcount)) + 0.6 });
  const row1 = [room(depts[0]), { key: "ceo", name: "CEO Office", kind: "ceo", active: true, weight: 2 }];
  const row2 = depts.slice(1).map(room).concat([{ key: "boardroom", name: "Boardroom", kind: "boardroom", active: true, weight: 2.0 }]);
  const place = (row, y, h) => {
    const total = row.reduce((s, r) => s + r.weight, 0), gap = 16, usable = W - 32 - gap * (row.length - 1);
    let x = 16;
    row.forEach((r) => { r.w = Math.round(usable * r.weight / total); r.x = x; r.y = y; r.h = h; x += r.w + gap; });
  };
  place(row1, 16, 330);
  place(row2, 402, 302);
  return { rooms: row1.concat(row2), hallY: 352, hallH: 44 };
}

function signature(state) {
  return JSON.stringify([state.departments.map((d) => [d.key, d.active, d.headcount]),
                         state.agents.map((a) => [a.id, a.department, a.role])]);
}

class OfficeScene extends Phaser.Scene {
  constructor() { super("office"); this.agentViews = {}; this.seenMoments = null; }

  init(data) { this.state = data.state; }

  create() {
    Sprites.furnitureTextures(this);
    const { rooms, hallY, hallH } = layoutRooms(this.state);
    this.layout = { rooms, hallY, hallH };
    this.add.tileSprite(0, hallY, W, hallH, "floor-hall").setOrigin(0);
    this.add.text(W / 2, hallY + hallH / 2, "— hallway —", { fontFamily: "monospace", fontSize: "13px", color: "#8b93a6" }).setOrigin(0.5);
    this.roomViews = {};
    rooms.forEach((r) => this.drawRoom(r));
    this.applyState(this.state, true);
    if (Office.pending) { const p = Office.pending; Office.pending = null; this.applyState(p); }
  }

  drawRoom(r) {
    const floor = r.kind === "ceo" ? "floor-carpet" : r.kind === "boardroom" ? "floor-board" : "floor-wood";
    this.add.tileSprite(r.x, r.y, r.w, r.h, floor).setOrigin(0);
    const g = this.add.graphics();
    g.lineStyle(8, 0x5a3e2b).strokeRect(r.x + 4, r.y + 4, r.w - 8, r.h - 8);
    g.lineStyle(2, 0x3a281c).strokeRect(r.x + 9, r.y + 9, r.w - 18, r.h - 18);
    g.fillStyle(0x3a3f4b).fillRect(r.x + r.w / 2 - 22, r.kind === "department" && r.y < 300 ? r.y + r.h - 8 : r.y, 44, 8); // door
    const plaque = this.add.text(r.x + 16, r.y + 14, r.name.toUpperCase(),
      { fontFamily: "monospace", fontSize: "14px", fontStyle: "bold", color: "#ffe9a8", backgroundColor: "#3a281c", padding: { x: 6, y: 3 } });
    const badge = this.add.text(r.x + r.w - 16, r.y + 14, "", { fontFamily: "monospace", fontSize: "13px", fontStyle: "bold",
      color: "#111", backgroundColor: "#ffb020", padding: { x: 6, y: 2 } }).setOrigin(1, 0).setVisible(false);
    const sub = this.add.text(r.x + r.w - 16, r.y + 40, "", { fontFamily: "monospace", fontSize: "12px", color: "#2b1a0e",
      backgroundColor: "rgba(255,240,200,0.8)", padding: { x: 4, y: 2 }, align: "right",
      wordWrap: { width: r.w - 40 } }).setOrigin(1, 0).setDepth(850);

    const desks = [];
    if (r.kind === "ceo") {
      this.add.image(r.x + r.w - 40, r.y + 60, "shelf").setOrigin(1, 0);
      this.add.image(r.x + 34, r.y + r.h - 40, "plant").setOrigin(0, 1);
      desks.push({ x: r.x + r.w / 2, y: r.y + r.h / 2 + 20, big: true });
    } else if (r.kind === "boardroom") {
      this.add.image(r.x + r.w / 2, r.y + 54, "whiteboard").setOrigin(0.5, 0);
      this.add.image(r.x + r.w / 2, r.y + r.h / 2 + 30, "table").setOrigin(0.5);
      this.add.image(r.x + r.w - 30, r.y + r.h - 50, "plant").setOrigin(1, 1);
    } else {
      const n = r.dept.headcount, workers = Math.max(0, n - 1);
      const cols = Math.max(1, Math.min(workers, Math.floor((r.w - 40) / 130)));
      const rowsN = Math.max(1, Math.ceil(workers / cols)), top = r.y + 110;
      const gapY = Math.min(118, (r.h - 150) / rowsN);
      desks.push({ x: r.x + r.w / 2, y: top });
      for (let i = 0; i < workers; i++) {
        const row = Math.floor(i / cols), inRow = Math.min(cols, workers - row * cols), col = i % cols;
        desks.push({ x: r.x + r.w * (col + 1) / (inRow + 1), y: top + gapY * (row + 1) });
      }
      if (rowsN <= 1) this.add.image(r.x + 30, r.y + r.h - 46, "plant").setOrigin(0, 1);
    }
    const zone = this.add.zone(r.x, r.y, r.w, r.h).setOrigin(0).setInteractive({ useHandCursor: true });
    const hover = this.add.graphics().setDepth(900);
    zone.on("pointerover", () => hover.lineStyle(3, 0x3b82f6).strokeRect(r.x + 2, r.y + 2, r.w - 4, r.h - 4));
    zone.on("pointerout", () => hover.clear());
    // Only clicks that land on the canvas itself open a room. Without this check, a press on the HTML
    // panel above the canvas also reaches Phaser and swaps the panel out from under the click.
    zone.on("pointerdown", (pointer) => {
      if (pointer.event && pointer.event.target !== this.game.canvas) return;
      if (window.Panels) Panels.openRoom(r.key);
    });
    let dim = null;
    if (!r.active) {
      dim = this.add.rectangle(r.x, r.y, r.w, r.h, 0x0b0d12, 0.45).setOrigin(0).setDepth(800);
    }
    this.roomViews[r.key] = { room: r, desks, badge, sub, dim, plaque };
  }

  agentHome(a) {
    const rv = this.roomViews[a.role === "ceo" ? "ceo" : a.department];
    if (!rv) return null;
    const idx = a.role === "ceo" || a.role === "lead" ? 0 :
      this.state.agents.filter((x) => x.department === a.department && x.role === "worker").findIndex((x) => x.id === a.id) + 1;
    return rv.desks[idx] || rv.desks[rv.desks.length - 1];
  }

  makeAgent(a) {
    const home = this.agentHome(a);
    if (!home) return null;
    const tex = Sprites.characterTextures(this, a);
    const body = this.add.image(home.x, home.y + 26, tex.stand).setOrigin(0.5, 1).setDepth(home.y);
    const desk = this.add.image(home.x - (home.big ? 18 : 8), home.y + 26, home.big ? "bigdesk" : "desk").setOrigin(0.5, 1).setDepth(home.y + 1);
    const name = this.add.text(home.x, home.y + 30, `${a.name}\n${a.title}`, { fontFamily: "monospace", fontSize: "11px",
      color: "#fff", backgroundColor: "rgba(20,16,24,0.7)", padding: { x: 3, y: 1 }, align: "center" })
      .setOrigin(0.5, 0).setDepth(home.y + 2);
    const dot = this.add.circle(home.x + 18, home.y - 28, 6, 0x9aa3b5).setStrokeStyle(2, 0x141018).setDepth(950);
    const bubble = this.add.text(home.x, home.y - 38, "", { fontFamily: "monospace", fontSize: "12px", color: "#111",
      backgroundColor: "#ffffff", padding: { x: 5, y: 3 }, wordWrap: { width: 170 } }).setOrigin(0.5, 1).setDepth(960).setVisible(false);
    const zzz = this.add.text(home.x + 28, home.y - 42, "z z", { fontFamily: "monospace", fontSize: "13px", fontStyle: "bold",
      color: "#cfd6e4" }).setDepth(955).setVisible(false);
    this.tweens.add({ targets: zzz, y: zzz.y - 8, alpha: 0.3, duration: 1400, yoyo: true, repeat: -1 });
    const v = { a, home, tex, body, desk, name, dot, bubble, zzz, bob: null, walking: false };
    this.agentViews[a.id] = v;
    return v;
  }

  setAgent(v, a) {
    v.a = a;
    const st = STATUS[a.status] || STATUS.idle;
    v.dot.setFillStyle(st.color);
    if (!v.walking) v.body.setTexture(a.status === "asleep" ? v.tex.sleep : v.tex.stand);
    v.zzz.setVisible(a.status === "asleep" && !v.walking);
    const text = a.bubble || "";
    v.bubble.setText(text).setVisible(!!text && !v.walking);
    v.bubble.setBackgroundColor(a.status === "escalated" ? "#ffd6d6" : a.status === "waiting_owner" ? "#fff1c9" : "#ffffff");
    const busy = a.status === "working";
    if (busy && !v.bob && !v.walking) {
      v.bob = this.tweens.add({ targets: v.body, y: v.home.y + 23, duration: 260, yoyo: true, repeat: -1 });
    } else if (!busy && v.bob) {
      v.bob.stop(); v.bob = null; v.body.y = v.home.y + 26;
    }
    if (a.status === "waiting_owner" || a.status === "escalated") {
      if (!v.pulse) v.pulse = this.tweens.add({ targets: v.dot, scale: 1.5, duration: 500, yoyo: true, repeat: -1 });
    } else if (v.pulse) {
      v.pulse.stop(); v.pulse = null; v.dot.setScale(1);
    }
  }

  // Walk from one desk to another via the hallway, pause, and walk back.
  walk(v, target, note) {
    if (!v || !target || v.walking) return;
    v.walking = true;
    if (v.bob) { v.bob.stop(); v.bob = null; }
    v.bubble.setVisible(false); v.zzz.setVisible(false);
    const hall = this.layout.hallY + this.layout.hallH / 2 + 20, start = { x: v.home.x, y: v.home.y + 26 };
    const dest = { x: target.x + 52, y: target.y + 22 };
    let frame = 0;
    const stepper = this.time.addEvent({ delay: 160, loop: true, callback: () => {
      frame ^= 1; v.body.setTexture(frame ? v.tex.walkA : v.tex.walkB);
    } });
    const speed = (a, b) => Math.max(250, Math.abs(a - b) * 4.5);
    const path = [{ x: start.x, y: hall }, { x: dest.x, y: hall }, { x: dest.x, y: dest.y }];
    const back = [{ x: dest.x, y: hall }, { x: start.x, y: hall }, { x: start.x, y: start.y }];
    const legs = (pts, from) => pts.map((p, i) => {
      const prev = i === 0 ? from : pts[i - 1];
      return { x: p.x, y: p.y, duration: speed(prev.x + prev.y, p.x + p.y) };
    });
    v.body.setDepth(970);
    const say = this.add.text(dest.x, dest.y - 56, note || "!", { fontFamily: "monospace", fontSize: "12px", color: "#111",
      backgroundColor: "#ffd6d6", padding: { x: 4, y: 2 } }).setOrigin(0.5, 1).setDepth(980).setVisible(false);
    this.tweens.chain({ targets: v.body, tweens: [
      ...legs(path, start),
      { x: dest.x, duration: 1400, onStart: () => { stepper.paused = true; v.body.setTexture(v.tex.stand); say.setVisible(true); },
        onComplete: () => { say.destroy(); stepper.paused = false; } },
      ...legs(back, dest),
    ], onComplete: () => {
      stepper.remove(); v.walking = false; v.body.setDepth(v.home.y); this.setAgent(v, v.a);
    } });
  }

  applyState(state, initial) {
    if (!state || (state === this.lastState && !initial)) return;
    this.lastState = state;
    this.state = state;
    const live = new Set();
    state.agents.forEach((a) => {
      live.add(a.id);
      const v = this.agentViews[a.id] || this.makeAgent(a);
      if (v) this.setAgent(v, a);
    });
    const n = state.decisions.length;
    Object.values(this.roomViews).forEach(({ room, badge, sub }) => {
      let b = "", s = "";
      if (room.kind === "ceo") {
        b = n ? `${n} decision${n > 1 ? "s" : ""}` : "";
        s = state.latest.brief ? `brief ${state.latest.brief.period}` : "no brief yet";
      } else if (room.kind === "boardroom") {
        s = `${n} open decision${n === 1 ? "" : "s"} · reports`;
      } else {
        const d = state.departments.find((x) => x.key === room.key);
        if (d && !d.active) {
          s = "dormant until you approve a plan";
        } else if (d) {
          b = d.open_tasks ? `${d.open_tasks} task${d.open_tasks > 1 ? "s" : ""}` : "";
          s = `${d.open_missions} mission${d.open_missions === 1 ? "" : "s"} · $${d.spent_month_usd.toFixed(2)} this month`;
        }
      }
      badge.setText(b).setVisible(!!b);
      sub.setText(s);
    });
    // Animate hand-offs that happened since the last snapshot (not ones from before the page loaded).
    const keys = new Set(state.moments.map((m) => m.key));
    if (this.seenMoments === null) { this.seenMoments = keys; return; }
    state.moments.forEach((m) => {
      if (this.seenMoments.has(m.key)) return;
      this.seenMoments.add(m.key);
      if (m.kind === "escalation") {
        const lead = state.agents.find((a) => a.department === m.department && a.role === "lead");
        this.walk(this.agentViews[m.agent_id], lead && this.agentViews[lead.id] && this.agentViews[lead.id].home, m.note);
      } else if (m.kind === "question") {
        const lead = state.agents.find((a) => a.department === m.department && a.role === "lead");
        const ceo = state.agents.find((a) => a.role === "ceo");
        this.walk(lead && this.agentViews[lead.id], ceo && this.agentViews[ceo.id] && this.agentViews[ceo.id].home, "question");
      }
    });
  }
}

window.Office = {
  game: null, sig: null,
  render(state) {
    const sig = signature(state);
    if (!this.game) {
      this.sig = sig;
      this.game = new Phaser.Game({
        type: Phaser.AUTO, parent: "office", width: W, height: H, pixelArt: true, backgroundColor: "#23212e",
        // Phaser must not listen on the whole window: that steals clicks and focus from the HTML panels.
        input: { windowEvents: false, keyboard: false },
        scale: { mode: Phaser.Scale.FIT, autoCenter: Phaser.Scale.CENTER_HORIZONTALLY },
        scene: [],
      });
      this.game.scene.add("office", OfficeScene, true, { state });
      return;
    }
    const scene = this.game.scene.getScene("office");
    if (!scene || !scene.sys.isActive()) { this.pending = state; return; }
    if (sig !== this.sig) {           // roster or departments changed: redraw the floor
      this.sig = sig;
      scene.agentViews = {};
      scene.scene.restart({ state });
      return;
    }
    scene.applyState(state);
  },
};
