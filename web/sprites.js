// Original pixel art, drawn in code (no third-party assets). See web/assets/LICENSE.md.
// Each sprite is rows of palette letters; '.' is transparent. Drawn at SCALE screen px per pixel.
"use strict";

const SCALE = 3;

const PAL = {
  k: "#141018", s: "#f3c9a0", S: "#d9a77c", e: "#1d1a24", p: "#2f3a56", w: "#ffffff",
  W: "#5a3e2b", D: "#7a5230", d: "#3a281c", T: "#a87a4a", m: "#565f73", M: "#2a2f3a", g: "#3c9a3c",
  G: "#1d4d1d", o: "#b5651d", b: "#3b82f6", r: "#e05050", y: "#f2c14e", l: "#d9d4c7", L: "#8c8576",
};

const HAIR = ["#3b2a1a", "#e0b050", "#8a3b1f", "#222222", "#bdbdbd", "#6b3fa0"];
const SHIRT = ["#e06c4c", "#4c7ae0", "#3fa66b", "#d4a017", "#c2549d", "#2bb3b3", "#8d6e63", "#7e57c2"];

const CHAR_TOP = [
  "...hhhh...",
  "..hhhhhh..",
  "..hssssh..",
  "..seesse..",
  "..ssssss..",
  "...sSSs...",
  "..cccccc..",
  ".cccccccc.",
  ".sccccccs.",
  ".sccccccs.",
  "..cccccc..",
];
const SLEEP_TOP = CHAR_TOP.map((r, i) => (i === 3 ? "..sSSsSS.." : r));
const LEGS = {
  stand: ["..pppppp..", "..pp..pp..", "..pp..pp..", "..pp..pp..", ".kkk..kkk."],
  walkA: ["..pppppp..", ".pp....pp.", ".pp....pp.", "pp......pp", "kk......kk"],
  walkB: ["..pppppp..", "...pppp...", "...pppp...", "...pp.pp..", "...kk.kk.."],
};

const DESK = [
  "..MMMMM...........",
  "..MmmmM...........",
  "..MmmmM...........",
  "...MMM............",
  "TTTTTTTTTTTTTTTTTT",
  "DDDDDDDDDDDDDDDDDD",
  "DdDDDDDDDDDDDDDDdD",
  "DddddddddddddddddD",
];
const BIG_DESK = [
  "..MMMMMM...................",
  "..MmmmmM.........ll.ll.....",
  "..MmmmmM.........lL.lL.....",
  "...MMMM..........ll.ll.....",
  "TTTTTTTTTTTTTTTTTTTTTTTTTTT",
  "DDDDDDDDDDDDDDDDDDDDDDDDDDD",
  "DdDDDDDDDDDDDDDDDDDDDDDDDdD",
  "DdddddddddddddddddddddddddD",
];
const PLANT = [
  "..g..g..",
  ".ggg.gg.",
  "gGggggGg",
  ".gGggGg.",
  "..gGGg..",
  "...gg...",
  "..oooo..",
  "..oooo..",
  "...oo...",
];
const SHELF = [
  "WWWWWWWWWWWWWW",
  "WbbryybrrbgbyW",
  "WbbryybrrbgbyW",
  "WWWWWWWWWWWWWW",
  "WggbbryyybbrrW",
  "WggbbryyybbrrW",
  "WWWWWWWWWWWWWW",
  "WyyrrbbggbbyyW",
  "WyyrrbbggbbyyW",
  "WWWWWWWWWWWWWW",
];
const BOARD_TABLE = [
  ".kk....kk....kk....kk....kk.",
  "TTTTTTTTTTTTTTTTTTTTTTTTTTTT",
  "TllTTTTTTTTllTTTTTTTTTlLTTTT",
  "TTTTTTTTTTTTTTTTTTTTTTTTTTTT",
  "DDDDDDDDDDDDDDDDDDDDDDDDDDDD",
  "Dd........................dD",
  ".kk....kk....kk....kk....kk.",
];
const WHITEBOARD = [
  "LLLLLLLLLLLLLLLLLL",
  "LllllllllllllllllL",
  "LlbbbllrrlllllbllL",
  "LllllllllllyyllllL",
  "LlbblllllllllllllL",
  "LllllgglllllllrllL",
  "LLLLLLLLLLLLLLLLLL",
];

function hashIndex(n, len) {
  let h = (n * 2654435761) >>> 0;
  return h % len;
}

function drawRows(scene, key, rows, extra) {
  if (scene.textures.exists(key)) return key;
  const h = rows.length, w = rows[0].length;
  const tex = scene.textures.createCanvas(key, w * SCALE, h * SCALE);
  const ctx = tex.getContext();
  for (let y = 0; y < h; y++) {
    for (let x = 0; x < w; x++) {
      const ch = rows[y][x];
      if (ch === ".") continue;
      ctx.fillStyle = (extra && extra[ch]) || PAL[ch] || "#ff00ff";
      ctx.fillRect(x * SCALE, y * SCALE, SCALE, SCALE);
    }
  }
  tex.refresh();
  return key;
}

function tileTexture(scene, key, base, line, seam) {
  if (scene.textures.exists(key)) return key;
  const n = 16, tex = scene.textures.createCanvas(key, n * SCALE, n * SCALE), ctx = tex.getContext();
  ctx.fillStyle = base; ctx.fillRect(0, 0, n * SCALE, n * SCALE);
  ctx.fillStyle = line;
  for (let y = 3; y < n; y += 4) ctx.fillRect(0, y * SCALE, n * SCALE, SCALE);
  ctx.fillStyle = seam;
  [[5, 0], [12, 4], [2, 8], [9, 12]].forEach(([x, y]) => ctx.fillRect(x * SCALE, y * SCALE, SCALE, 3 * SCALE));
  tex.refresh();
  return key;
}

// Character textures for one agent: frames stand / sleep / walkA / walkB.
function characterTextures(scene, agent) {
  const extra = {
    h: agent.role === "ceo" ? "#3b2a1a" : HAIR[hashIndex(agent.id + 7, HAIR.length)],
    c: agent.role === "ceo" ? "#8b5cf6" : agent.role === "lead" ? "#3b82f6" : SHIRT[hashIndex(agent.id, SHIRT.length)],
  };
  const keys = {};
  keys.stand = drawRows(scene, `ch-${agent.id}-stand`, CHAR_TOP.concat(LEGS.stand), extra);
  keys.sleep = drawRows(scene, `ch-${agent.id}-sleep`, SLEEP_TOP.concat(LEGS.stand), extra);
  keys.walkA = drawRows(scene, `ch-${agent.id}-walkA`, CHAR_TOP.concat(LEGS.walkA), extra);
  keys.walkB = drawRows(scene, `ch-${agent.id}-walkB`, CHAR_TOP.concat(LEGS.walkB), extra);
  return keys;
}

function furnitureTextures(scene) {
  drawRows(scene, "desk", DESK);
  drawRows(scene, "bigdesk", BIG_DESK);
  drawRows(scene, "plant", PLANT);
  drawRows(scene, "shelf", SHELF);
  drawRows(scene, "table", BOARD_TABLE);
  drawRows(scene, "whiteboard", WHITEBOARD);
  tileTexture(scene, "floor-wood", "#c8a878", "#b8986a", "#a8885c");
  tileTexture(scene, "floor-carpet", "#6e5a86", "#64517a", "#5a4870");
  tileTexture(scene, "floor-board", "#6f7f96", "#66758b", "#5c6a7e");
  tileTexture(scene, "floor-hall", "#3a3f4b", "#343844", "#30343f");
}

window.Sprites = { SCALE, characterTextures, furnitureTextures };
