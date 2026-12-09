// Which of a wall's panels to draw in full, and what stands in for the rest (backlog item wall-detail; D197,
// C203). As games draw a large scene: a panel is drawn in full only where the view needs it, when its slots are
// wide enough on the screen to be seen, nearest first and no more than a budget of triangles; the rest of the
// wall's face is drawn as flat rectangles with the slot pattern painted on, which costs two triangles each
// however much wall they cover. The SKÅDIS pattern repeats every 40 mm, and a wall's seams are open, so the
// pattern runs on across them (D15): one picture of one tile, repeated, stands in for any part of the wall. Its
// closed outer edges have no slots, so the strips along them stand in plain. Where the seams run between the slots
// (D282, D288 a), each panel's open sides lie 10 mm right of or above its grid lines, and its rectangle with them.
//
// No drawing here: given the wall's grid and the camera, it says what to draw, so it can be tested on its own.

/** A rectangle on the wall's face, mm: [left, bottom, right, top]. */
export type Rect = [number, number, number, number];

/** A slot as a wall's panels cut it, mm: the nominal and its clearance, and the chamfer round it (D40, D41). */
export interface Slot {
  widthMm: number;
  heightMm: number;
  chamferMm: number;
  noCornerSlots?: boolean; // the grid moved 20 mm, as the panels cut it (D641 a)
}

/** Where a 40 mm tile's picture has its slots, mm from its corner: one in the middle and a quarter at each corner
 * (D15), or with no slot at the corners, a half on the middle of each side (D641 a). */
export const tileSlots = (slot: Slot): readonly (readonly [number, number])[] =>
  slot.noCornerSlots === true
    ? [
        [20, 0],
        [0, 20],
        [40, 20],
        [20, 40],
      ]
    : [
        [20, 20],
        [0, 0],
        [40, 0],
        [0, 40],
        [40, 40],
      ];

/** A wall's panels as a grid: where each column and row starts and how wide or tall it is, mm, left to right
 * and bottom to top, which kind of panel is at a column and a row, and the slots they cut. */
export interface WallGrid {
  xs: readonly number[];
  widths: readonly number[];
  ys: readonly number[];
  heights: readonly number[];
  kindAt: (column: number, row: number) => number;
  frontMm: number; // how far the panels' front faces stand out from the wall plane
  closed: { left: boolean; right: boolean; bottom: boolean; top: boolean };
  slot: Slot; // its width decides whether it can be seen; it and its chamfer, how far the plain strips reach
  shiftMm?: number; // how far an open side lies right of or above its grid line: 10 between the slots, else 0
}

/** The camera, in the wall's millimetres, and how many pixels a millimetre spans on screen 1 mm away from it:
 * the stage's height over twice the tangent of half the vertical field of view. */
export interface Eye {
  x: number;
  y: number;
  z: number;
  pixelsAtOneMm: number;
}

export interface DetailOptions {
  showSlotPx: number; // a panel is drawn in full once its slots are at least this many pixels wide
  keepSlotPx: number; // and stays so until they are narrower than this, so it does not flicker at the edge
  budget: number; // the most triangles drawn in full
  trianglesOf: (kind: number) => number;
  inView: (rect: Rect) => boolean; // whether a panel's rectangle is in the camera's view at all
  shown: ReadonlySet<string>; // the panels drawn in full last time, as `column,row`
}

export interface Detail {
  full: [number, number][]; // the columns and rows of the panels drawn in full, nearest first
  standIns: Rect[]; // the rest of the face, the slot pattern painted on
  plain: Rect[]; // the strips along closed outer edges, which have no slots
}

export const key = (column: number, row: number) => `${column},${row}`;

/** How many pixels a millimetre spans 1 mm from the camera, for a stage `heightPx` tall seen through a lens of
 * `fovDegrees` top to bottom; at a distance d it spans this over d. */
export function pixelsAtOneMm(heightPx: number, fovDegrees: number): number {
  return heightPx / (2 * Math.tan((fovDegrees * Math.PI) / 360));
}

/** The first index whose run reaches past `from`, by halving: the runs are in order and touch. */
function firstReaching(starts: readonly number[], sizes: readonly number[], from: number): number {
  let [low, high] = [0, starts.length];
  while (low < high) {
    const mid = (low + high) >> 1;
    if ((starts[mid] ?? 0) + (sizes[mid] ?? 0) <= from) low = mid + 1;
    else high = mid;
  }
  return low;
}

/** Where the last of a run of columns or rows ends, mm. */
const runEnd = (starts: readonly number[], sizes: readonly number[]) => (starts.at(-1) ?? 0) + (sizes.at(-1) ?? 0);

/** Where the k-th edge of a run of columns or rows lies, mm, the first its start and the last its end: on the grid
 * line, or an open one `shift` right of or above it (D288 a); the wall's outer edges are open unless closed. */
function edgeOf(
  starts: readonly number[],
  sizes: readonly number[],
  k: number,
  shift: number,
  closed: [boolean, boolean],
): number {
  if (k === 0) return (starts[0] ?? 0) + (closed[0] ? 0 : shift);
  if (k >= starts.length) return runEnd(starts, sizes) + (closed[1] ? 0 : shift);
  return (starts[k] ?? 0) + shift;
}
const edgeX = (grid: WallGrid, k: number) =>
  edgeOf(grid.xs, grid.widths, k, grid.shiftMm ?? 0, [grid.closed.left, grid.closed.right]);
const edgeY = (grid: WallGrid, k: number) =>
  edgeOf(grid.ys, grid.heights, k, grid.shiftMm ?? 0, [grid.closed.bottom, grid.closed.top]);

/** The wall's face, mm, from its left and bottom edges to its right and top ones. */
export function wallRect(grid: WallGrid): Rect {
  return [edgeX(grid, 0), edgeY(grid, 0), edgeX(grid, grid.xs.length), edgeY(grid, grid.ys.length)];
}

/** The wall's width and height, mm. */
export function wallSize(grid: WallGrid): [number, number] {
  const [x0, y0, x1, y1] = wallRect(grid);
  return [x1 - x0, y1 - y0];
}

type Candidate = { column: number; row: number; distance: number };

/** The panels within `reach` of the eye whose slots are wide enough on screen and in view, in grid order. */
function nearbyPanels(grid: WallGrid, eye: Eye, options: DetailOptions, reach: number, depth: number): Candidate[] {
  const candidates: Candidate[] = [];
  if (depth >= reach) return candidates;
  const across = Math.sqrt(reach * reach - depth * depth);
  const [c0, r0] = [
    firstReaching(grid.xs, grid.widths, eye.x - across),
    firstReaching(grid.ys, grid.heights, eye.y - across),
  ];
  for (let column = c0; column < grid.xs.length && (grid.xs[column] ?? 0) < eye.x + across; column++) {
    for (let row = r0; row < grid.ys.length && (grid.ys[row] ?? 0) < eye.y + across; row++) {
      const rect = panelRect(grid, column, row);
      const dx = Math.max(rect[0] - eye.x, 0, eye.x - rect[2]);
      const dy = Math.max(rect[1] - eye.y, 0, eye.y - rect[3]);
      const distance = Math.hypot(dx, dy, depth);
      const slotPx = (grid.slot.widthMm * eye.pixelsAtOneMm) / Math.max(distance, 1e-6);
      const needed = options.shown.has(key(column, row)) ? options.keepSlotPx : options.showSlotPx;
      if (slotPx >= needed && options.inView(rect)) candidates.push({ column, row, distance });
    }
  }
  return candidates;
}

/** What to draw in full and what stands in for the rest, seen from `eye`. */
export function chooseDetail(grid: WallGrid, eye: Eye, options: DetailOptions): Detail {
  // Only panels within this distance can have slots wide enough, so only they are looked at: the columns and
  // rows the distance reaches, found by halving, however large the wall.
  const reach = (grid.slot.widthMm * eye.pixelsAtOneMm) / Math.min(options.showSlotPx, options.keepSlotPx);
  const depth = Math.abs(eye.z - grid.frontMm);
  const candidates = nearbyPanels(grid, eye, options, reach, depth);
  candidates.sort((a, b) => a.distance - b.distance);
  const full: [number, number][] = [];
  let spent = 0;
  for (const { column, row } of candidates) {
    const cost = options.trianglesOf(grid.kindAt(column, row));
    if (spent + cost > options.budget) break;
    spent += cost;
    full.push([column, row]);
  }
  const { standIns, plain } = coverRest(grid, full);
  return { full, standIns, plain };
}

/** A panel's rectangle on the wall's face, where its edges lie. */
export function panelRect(grid: WallGrid, column: number, row: number): Rect {
  return [edgeX(grid, column), edgeY(grid, row), edgeX(grid, column + 1), edgeY(grid, row + 1)];
}

/** What lies outside `middle` within `r`: below and above it across the whole rectangle, then left and right of it. */
function outsideMiddle(r: Rect, middle: Rect): Rect[] {
  const parts: Rect[] = [
    [r[0], r[1], r[2], middle[1]],
    [r[0], middle[3], r[2], r[3]],
    [r[0], middle[1], middle[0], middle[3]],
    [middle[2], middle[1], r[2], middle[3]],
  ];
  return parts.filter((p) => p[0] < p[2] && p[1] < p[3]);
}

/**
 * The wall's face less the panels drawn in full, as rectangles: whole bands of rows with no panel drawn in full,
 * and in a row with some, the runs of columns between them; each then split into its part inside the closed
 * edges' strips, which stands in with the pattern, and its parts in them, which stand in plain.
 */
function coverRest(grid: WallGrid, full: readonly [number, number][]): { standIns: Rect[]; plain: Rect[] } {
  const [left, bottom, right, top] = wallRect(grid);
  const byRow = new Map<number, number[]>();
  for (const [column, row] of full) byRow.set(row, [...(byRow.get(row) ?? []), column]);
  const rest: Rect[] = [];
  let bandFrom: number | null = null;
  const closeBand = (to: number) => {
    if (bandFrom !== null && to > bandFrom) rest.push([left, bandFrom, right, to]);
    bandFrom = null;
  };
  for (let row = 0; row < grid.ys.length; row++) {
    const [y0, y1] = [edgeY(grid, row), edgeY(grid, row + 1)];
    const columns = byRow.get(row);
    if (columns === undefined) {
      bandFrom ??= y0;
      continue;
    }
    closeBand(y0);
    let x = left;
    for (const column of [...columns].sort((a, b) => a - b)) {
      const [x0, x1] = [edgeX(grid, column), edgeX(grid, column + 1)];
      if (x0 > x) rest.push([x, y0, x0, y1]);
      x = x1;
    }
    if (x < right) rest.push([x, y0, right, y1]);
  }
  closeBand(top);

  // how far in from a closed outer edge the slots it leaves out would have reached: half a slot and its chamfer,
  // across a side and along the top or bottom
  const { widthMm, heightMm, chamferMm } = grid.slot;
  const [side, end] = [widthMm / 2 + chamferMm, heightMm / 2 + chamferMm];
  const inner: Rect = [
    left + (grid.closed.left ? side : 0),
    bottom + (grid.closed.bottom ? end : 0),
    right - (grid.closed.right ? side : 0),
    top - (grid.closed.top ? end : 0),
  ];
  const standIns: Rect[] = [];
  const plain: Rect[] = [];
  for (const r of rest) {
    const middle: Rect = [
      Math.max(r[0], inner[0]),
      Math.max(r[1], inner[1]),
      Math.min(r[2], inner[2]),
      Math.min(r[3], inner[3]),
    ];
    if (middle[0] < middle[2] && middle[1] < middle[3]) {
      standIns.push(middle);
      plain.push(...outsideMiddle(r, middle));
    } else {
      plain.push(r);
    }
  }
  return { standIns, plain };
}
