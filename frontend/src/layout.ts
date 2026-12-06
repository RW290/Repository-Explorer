import type { GraphNode } from "./types";

export interface Point {
  x: number;
  y: number;
}

// The part of the screen a grid has to itself.
export interface Area {
  w: number;
  h: number;
}

// Folder cards are 196px wide and about 135px tall. The spacing leaves a
// gap of roughly 40px between them: wider gaps only shrink the cards, since
// the whole grid is scaled to fit the screen.
const FOLDER_SPACING_X = 236;
const FOLDER_SPACING_Y = 172;
const CHILD_SPACING = 220;

// How many columns make a grid of `count` cards the same shape as the area
// it is shown in: wide screens get more columns and fewer rows, so the grid
// fills the width instead of running tall and narrow down the middle.
export function gridColumns(count: number, area: Area, spacingX: number, spacingY: number): number {
  if (count <= 1) return 1;
  const shape = (area.w / Math.max(area.h, 1)) * (spacingY / spacingX);
  return Math.min(count, Math.max(1, Math.round(Math.sqrt(count * shape))));
}

export function computeLayout(nodes: GraphNode[], repoArea: Area, folderArea: Area): Record<string, Point> {
  const positions: Record<string, Point> = {};

  const topFolders = nodes.filter((n) => n.parent === null);
  const cols = gridColumns(topFolders.length, repoArea, FOLDER_SPACING_X, FOLDER_SPACING_Y);
  topFolders.forEach((folder, i) => {
    const col = i % cols;
    const row = Math.floor(i / cols);
    // Center each row horizontally so a partly-filled last row doesn't hang
    // off to one side.
    const rowCount = Math.min(cols, topFolders.length - row * cols);
    const offset = (cols - rowCount) / 2;
    positions[folder.id] = { x: (col + offset) * FOLDER_SPACING_X, y: row * FOLDER_SPACING_Y };
  });

  const byParent: Record<string, GraphNode[]> = {};
  nodes.forEach((n) => {
    if (n.parent) {
      (byParent[n.parent] ??= []).push(n);
    }
  });

  Object.entries(byParent).forEach(([parentId, children]) => {
    const base = positions[parentId];
    if (!base) return;
    const childCols = gridColumns(children.length, folderArea, CHILD_SPACING, CHILD_SPACING);
    const rows = Math.ceil(children.length / childCols);
    children.forEach((child, i) => {
      const col = i % childCols;
      const row = Math.floor(i / childCols);
      positions[child.id] = {
        x: base.x + (col - (childCols - 1) / 2) * CHILD_SPACING,
        y: base.y + (row - (rows - 1) / 2) * CHILD_SPACING,
      };
    });
  });

  return positions;
}

const NODE_W = 196;
const NODE_H = 150;

export function repoViewCenter(folders: Point[]): Point {
  if (folders.length === 0) return { x: 0, y: 0 };
  const xs = folders.map((p) => p.x);
  const ys = folders.map((p) => p.y);
  return {
    x: (Math.min(...xs) + Math.max(...xs)) / 2,
    y: (Math.min(...ys) + Math.max(...ys)) / 2,
  };
}

export function fitScale(
  points: Point[],
  canvasW: number,
  canvasH: number,
  min: number,
  max: number,
  // Proportional by default, not a flat 100: on a short or narrow canvas a
  // fixed 100px gutter on each side would eat most of the room.
  margin = Math.min(100, canvasH * 0.1, canvasW * 0.1),
): number {
  if (points.length === 0) return min;
  const xs = points.map((p) => p.x);
  const ys = points.map((p) => p.y);
  const width = Math.max(...xs) - Math.min(...xs) + NODE_W;
  const height = Math.max(...ys) - Math.min(...ys) + NODE_H;
  const scaleX = (canvasW - margin * 2) / Math.max(width, 1);
  const scaleY = (canvasH - margin * 2) / Math.max(height, 1);
  return Math.min(max, Math.max(min, Math.min(scaleX, scaleY)));
}

