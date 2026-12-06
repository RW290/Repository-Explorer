import { lazy, Suspense, useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import type { AnalysisProgress as Progress, Architecture, Graph, GraphNode } from "./types";
import { AnalysisProgress } from "./AnalysisProgress";
import { ArchitectureAsk, type AskFocus } from "./ArchitectureAsk";
import { computeLayout, fitScale, repoViewCenter, type Area } from "./layout";
import { buildArchitecture, parseRepoUrl, prioritizeFile } from "./api";
import { DetailPanel, type ComponentSelection } from "./DetailPanel";
import { labelOf, languageOf, legendFor, toneOf } from "./languages";
import { ProjectOverview } from "./ProjectOverview";
import { MapSkeleton, SkeletonLines, SourceViewerSkeleton } from "./Skeleton";
import { Spinner } from "./Spinner";
import { ThemeToggle, type Theme } from "./ThemeToggle";
import "./Viewer.css";

// Lazy: this chunk carries highlight.js (see SourceViewer's default export),
// which would otherwise more than double the initial bundle for a panel most
// visitors never open.
const SourceViewer = lazy(() => import("./SourceViewer"));
// Likewise Mermaid (~1MB) rides with the map view, not the landing page.
const ArchitectureView = lazy(() => import("./ArchitectureView").then((m) => ({ default: m.ArchitectureView })));

type Level = "repo" | "folder" | "file";
// What the repo level shows: the semantic architecture map (Mermaid, groups
// like Frontend / API / LLM) or the literal folder grid. Both drill into the
// same folder → file levels below.
type Mode = "map" | "folders";

const PANEL_WIDTH = 360;
// The left dock holds the project overview (and, on the map, the Ask panel):
// a 420px column 20px from the edge, with the graph starting 12px after it.
// Keep in step with .viewer__dock in Viewer.css and .arch-frame--ask-open.
const DOCK_INSET = 452;
// Narrower than this and a docked panel would leave the graph no room, so it
// lies over the graph as a sheet instead.
const DOCK_MIN_VIEWPORT = 900;
// Height of the strip the breadcrumbs and the Map / Folders switch sit in.
const TOPBAR_HEIGHT = 72;
// Gutter around the folder grid at repo level. Clears the legend below it.
const REPO_MARGIN = 44;

function useViewport(): Area {
  const [size, setSize] = useState<Area>(() => ({ w: window.innerWidth, h: window.innerHeight }));
  useEffect(() => {
    const onResize = () => setSize({ w: window.innerWidth, h: window.innerHeight });
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);
  return size;
}

function truncate(text: string, max: number): string {
  const firstSentence = text.split(/(?<=[.!?])\s/)[0] ?? text;
  const base = firstSentence.length <= max ? firstSentence : text;
  return base.length > max ? `${base.slice(0, max - 1).trimEnd()}…` : base;
}

interface Props {
  graph: Graph;
  onBack: () => void;
  theme: Theme;
  onToggleTheme: () => void;
  /** Non-null while the analysis that produced `graph` is still running:
   * `graph` is then partial (structure first, summaries and the map still to
   * come) and is replaced by a fuller one on every poll. */
  live?: Progress | null;
  /** The running analysis, so opening a file can ask for its summary next. */
  jobId?: string | null;
}

export function Viewer({ graph, onBack, theme, onToggleTheme, live = null, jobId = null }: Props) {
  const byId = useMemo(() => {
    const map = new Map<string, GraphNode>();
    graph.nodes.forEach((n) => map.set(n.id, n));
    return map;
  }, [graph.nodes]);

  const repo = useMemo(() => parseRepoUrl(graph.repo_url), [graph.repo_url]);
  const hasOverviewCard = Boolean(repo && graph.overview);

  // The map can exist (shipped with the graph), be buildable (a real repo
  // analyzed before the map stage existed — ask the backend once), or be
  // impossible (fixture without one). Only the last forces the folder grid.
  const [architecture, setArchitecture] = useState<Architecture | null>(graph.architecture);
  // "pending": an analysis is still running and hasn't built the map yet (it
  // follows the core files), so there's nothing to ask the backend for.
  const [mapStatus, setMapStatus] = useState<"idle" | "loading" | "pending" | "error" | "unavailable">(
    graph.architecture ? "idle" : live ? "pending" : repo ? "loading" : "unavailable",
  );
  const [mapError, setMapError] = useState<string | null>(null);
  // A live analysis opens on the folder grid: that's the part that exists.
  const [mode, setMode] = useState<Mode>(graph.architecture ? "map" : live ? "folders" : repo ? "map" : "folders");

  // The graph prop is replaced on every poll of a live analysis. When the map
  // finally arrives, adopt it — and move to it if the reader is still sitting
  // at the top level, since it's the view they'd have landed on.
  useEffect(() => {
    if (!graph.architecture || graph.architecture === architecture) return;
    // Every poll carries a new copy of the same map. Keeping the one already
    // on screen spares it a redraw.
    if (architecture && JSON.stringify(graph.architecture) === JSON.stringify(architecture)) return;
    setArchitecture(graph.architecture);
    setMapStatus("idle");
    if (mapStatus === "pending" && level === "repo" && !selectedNodeId) setMode("map");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [graph.architecture]);
  // Analysis finished without producing a map: fall back to asking for one.
  useEffect(() => {
    if (!live && mapStatus === "pending") setMapStatus(repo ? "loading" : "unavailable");
  }, [live, mapStatus, repo]);

  useEffect(() => {
    if (architecture || !repo || mapStatus !== "loading") return;
    let cancelled = false;
    buildArchitecture(repo.owner, repo.name)
      .then((result) => {
        if (cancelled) return;
        if (result) {
          setArchitecture(result);
          setMapStatus("idle");
        } else {
          setMapError("The model couldn't produce a usable map for this repository.");
          setMapStatus("error");
        }
      })
      .catch((e: unknown) => {
        if (cancelled) return;
        setMapError(String((e as { message?: string })?.message ?? e));
        setMapStatus("error");
      });
    return () => {
      cancelled = true;
    };
  }, [architecture, repo, mapStatus]);

  const [level, setLevel] = useState<Level>("repo");
  const [activeFolderId, setActiveFolderId] = useState<string | null>(null);
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [selectedComponentId, setSelectedComponentId] = useState<string | null>(null);
  const [viewingSource, setViewingSource] = useState(false);
  // The project overview is a panel docked on the left, open on first load.
  // It collapses to the "◎ overview" button in the breadcrumbs.
  const [overviewOpen, setOverviewOpen] = useState(() => window.innerWidth >= DOCK_MIN_VIEWPORT);
  // The architecture Ask panel, and the map section (group box) it may be
  // focused on. A selected node takes precedence over a selected group.
  const [askOpen, setAskOpen] = useState(false);
  const [selectedGroupId, setSelectedGroupId] = useState<string | null>(null);

  const viewport = useViewport();
  const viewportW = viewport.w;
  const viewportH = viewport.h;
  const overviewPending = Boolean(live && repo && !graph.overview);
  const hasOverview = hasOverviewCard || overviewPending;
  // Docked, the overview takes its column and the graph gets the rest of the
  // width. On a narrow screen it lies over the graph instead.
  const leftInset = overviewOpen && hasOverview && viewportW >= DOCK_MIN_VIEWPORT ? DOCK_INSET : 0;
  // The detail panel opens as soon as we leave repo level (folder/file clicks both select),
  // so frame against the panel-open canvas width for both zoomed levels.
  const canvasW = level === "repo" ? viewportW : viewportW - PANEL_WIDTH;
  // What each grid has to itself: the folder grid at repo level, and a
  // folder's files once the detail panel is open beside them. The grids take
  // their shape from these, so they are laid out again when the window is
  // resized or the overview is opened or collapsed.
  const repoArea = useMemo<Area>(
    () => ({ w: Math.max(320, viewportW - leftInset), h: Math.max(240, viewportH - TOPBAR_HEIGHT) }),
    [viewportW, viewportH, leftInset],
  );
  const folderArea = useMemo<Area>(
    () => ({ w: Math.max(320, viewportW - PANEL_WIDTH), h: Math.max(240, viewportH - TOPBAR_HEIGHT) }),
    [viewportW, viewportH],
  );
  const positions = useMemo(() => computeLayout(graph.nodes, repoArea, folderArea), [graph.nodes, repoArea, folderArea]);

  const topFolderPositions = useMemo(
    () => graph.nodes.filter((n) => n.parent === null).map((n) => positions[n.id]),
    [graph.nodes, positions],
  );
  const repoCenter = useMemo(() => repoViewCenter(topFolderPositions), [topFolderPositions]);
  // The floor is only there to stop absurd shrinkage, not to hold cards at
  // full size. Roomy screens land near the 1.35 ceiling on their own.
  const repoScale = useMemo(
    () => fitScale(topFolderPositions, repoArea.w, repoArea.h, 0.45, 1.35, REPO_MARGIN),
    [topFolderPositions, repoArea],
  );

  const childrenByParent = useMemo(() => {
    const map = new Map<string, GraphNode[]>();
    graph.nodes.forEach((n) => {
      if (!n.parent) return;
      const siblings = map.get(n.parent) ?? [];
      siblings.push(n);
      map.set(n.parent, siblings);
    });
    return map;
  }, [graph.nodes]);

  const siblingPositions = useMemo(
    () =>
      activeFolderId
        ? graph.nodes.filter((n) => n.parent === activeFolderId).map((n) => positions[n.id])
        : [],
    [graph.nodes, activeFolderId, positions],
  );
  const folderScale = useMemo(
    // No floor above ~repo scale: a folder with many children legitimately needs more screen
    // room than one with few, and forcing a higher minimum just clips content off-screen
    // (card size and spacing both scale together, so shrinking here never causes overlap).
    () => fitScale(siblingPositions, canvasW, folderArea.h, 0.5, 6),
    [siblingPositions, canvasW, folderArea],
  );
  // Never zoom out below the folder view, but always guarantee the single selected card
  // fits the canvas — a flat multiplier on folderScale could compound past on-screen size
  // when the folder was already sparse enough to hit folderScale's own max.
  const fileScale = useMemo(
    () =>
      selectedNodeId ? fitScale([positions[selectedNodeId]], canvasW, viewportH, folderScale, 8) : folderScale,
    [selectedNodeId, positions, canvasW, viewportH, folderScale],
  );

  // Falls back rather than indexing blindly: a level/selection combination
  // that leaves no position to aim at would otherwise dereference undefined
  // and take the whole app down, which is far too harsh a failure for a
  // camera that can simply stay where it is.
  const target =
    (level === "repo"
      ? repoCenter
      : level === "folder"
        ? positions[activeFolderId ?? ""]
        : positions[selectedNodeId ?? ""]) ?? repoCenter;
  const scale = level === "repo" ? repoScale : level === "folder" ? folderScale : fileScale;

  // The camera centers a grid in the space it has to itself: at repo level
  // what the top bar and the docked overview leave free, and in a folder
  // what the top bar and the detail panel leave free.
  const focusX = level === "repo" ? leftInset + repoArea.w / 2 : canvasW / 2;
  const focusY =
    level === "repo"
      ? TOPBAR_HEIGHT + repoArea.h / 2
      : level === "folder"
        ? TOPBAR_HEIGHT + folderArea.h / 2
        : viewportH / 2;
  const tx = focusX - target.x * scale;
  const ty = focusY - target.y * scale;

  // --- Free camera over the folder view -----------------------------------
  // (tx, ty, scale) above is where navigation *aims* the camera, and it gets
  // there by CSS transition. On top of that the reader can zoom with the
  // wheel or a pinch and move by dragging, same as on the map: `free` holds
  // their view while it differs from the aim, and any navigation clears it,
  // so the camera animates to the new target as usual.
  const [free, setFree] = useState<{ tx: number; ty: number; scale: number } | null>(null);
  const viewerRef = useRef<HTMLDivElement>(null);
  const camera = useRef({ tx, ty, scale });
  camera.current = free ?? { tx, ty, scale };
  const draggedRef = useRef(false);
  const pendingFrame = useRef<number | null>(null);

  useEffect(() => setFree(null), [level, activeFolderId, mode, selectedNodeId]);

  useEffect(() => {
    const viewer = viewerRef.current;
    if (!viewer) return;
    const onCanvas = (target: EventTarget | null) =>
      target instanceof Element && (target === viewer || Boolean(target.closest(".world")));

    const commit = (next: { tx: number; ty: number; scale: number }) => {
      camera.current = next;
      if (pendingFrame.current !== null) return;
      pendingFrame.current = requestAnimationFrame(() => {
        pendingFrame.current = null;
        setFree(camera.current);
      });
    };
    const zoomAt = (clientX: number, clientY: number, factor: number) => {
      const rect = viewer.getBoundingClientRect();
      const px = clientX - rect.left;
      const py = clientY - rect.top;
      const current = camera.current;
      const nextScale = Math.min(12, Math.max(0.15, current.scale * factor));
      const ratio = nextScale / current.scale;
      commit({ tx: px - (px - current.tx) * ratio, ty: py - (py - current.ty) * ratio, scale: nextScale });
    };

    const onWheel = (e: WheelEvent) => {
      if (!onCanvas(e.target)) return;
      e.preventDefault();
      const delta = e.deltaMode === WheelEvent.DOM_DELTA_LINE ? e.deltaY * 16 : e.deltaY;
      // A trackpad pinch is a wheel event with ctrlKey set, at a finer scale.
      zoomAt(e.clientX, e.clientY, Math.exp(-delta * (e.ctrlKey || e.metaKey ? 0.01 : 0.0015)));
    };

    const pointers = new Map<number, { x: number; y: number }>();
    let pinchDistance: number | null = null;
    const onPointerDown = (e: PointerEvent) => {
      if (!onCanvas(e.target) || (e.pointerType === "mouse" && e.button !== 0)) return;
      pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (pointers.size === 1) draggedRef.current = false;
    };
    const onPointerMove = (e: PointerEvent) => {
      const previous = pointers.get(e.pointerId);
      if (!previous) return;
      pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (pointers.size === 2) {
        const [a, b] = [...pointers.values()];
        const distance = Math.hypot(a.x - b.x, a.y - b.y);
        if (pinchDistance) zoomAt((a.x + b.x) / 2, (a.y + b.y) / 2, distance / pinchDistance);
        pinchDistance = distance;
        draggedRef.current = true;
        return;
      }
      const dx = e.clientX - previous.x;
      const dy = e.clientY - previous.y;
      if (!draggedRef.current && Math.hypot(dx, dy) < 4) {
        pointers.set(e.pointerId, previous); // keep measuring from the press
        return;
      }
      draggedRef.current = true;
      viewer.classList.add("viewer--dragging");
      commit({ ...camera.current, tx: camera.current.tx + dx, ty: camera.current.ty + dy });
    };
    const onPointerUp = (e: PointerEvent) => {
      pointers.delete(e.pointerId);
      if (pointers.size < 2) pinchDistance = null;
      if (pointers.size === 0) viewer.classList.remove("viewer--dragging");
    };

    viewer.addEventListener("wheel", onWheel, { passive: false });
    viewer.addEventListener("pointerdown", onPointerDown);
    // On window, not the viewer: a drag keeps tracking outside it, without
    // pointer capture — capture would retarget the click that follows a
    // press-and-release, and the cards rely on that click.
    window.addEventListener("pointermove", onPointerMove);
    window.addEventListener("pointerup", onPointerUp);
    window.addEventListener("pointercancel", onPointerUp);
    return () => {
      viewer.removeEventListener("wheel", onWheel);
      viewer.removeEventListener("pointerdown", onPointerDown);
      window.removeEventListener("pointermove", onPointerMove);
      window.removeEventListener("pointerup", onPointerUp);
      window.removeEventListener("pointercancel", onPointerUp);
      if (pendingFrame.current !== null) cancelAnimationFrame(pendingFrame.current);
      pendingFrame.current = null;
    };
  }, []);

  const showMap = mode === "map" && level === "repo";

  // A file opened before its summary is written goes to the front of the
  // analysis queue. Keyed on the selection, not the graph, which is replaced
  // on every poll.
  useEffect(() => {
    const node = selectedNodeId ? byId.get(selectedNodeId) : undefined;
    if (jobId && node?.type === "file" && !node.summary) void prioritizeFile(jobId, node.id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [jobId, selectedNodeId]);

  function isVisible(node: GraphNode): boolean {
    if (showMap) return false;
    if (level === "repo") return node.parent === null;
    return node.parent === activeFolderId;
  }

  function handleNodeClick(node: GraphNode) {
    // The release at the end of a drag lands as a click on whatever card is
    // under the pointer; that was a pan, not a choice.
    if (draggedRef.current) return;
    if (level === "repo" && node.type === "folder") {
      setActiveFolderId(node.id);
      setLevel("folder");
      setSelectedNodeId(node.id);
    } else if (node.parent === activeFolderId) {
      setSelectedNodeId(node.id);
      // A file's source is the destination, not a step beyond a details
      // panel: open it straight away, with everything about the file in its
      // side bar. Only the fixture demo (no repository to fetch source from)
      // falls back to zooming in on the card with the panel beside it.
      if (node.type === "file" && repo) setViewingSource(true);
      else setLevel("file");
    }
  }

  function goToRepo() {
    setLevel("repo");
    setActiveFolderId(null);
    setSelectedNodeId(null);
    setSelectedComponentId(null);
    setSelectedGroupId(null);
    setViewingSource(false);
  }

  function goToFolder() {
    setLevel("folder");
    setSelectedNodeId(activeFolderId);
    setViewingSource(false);
  }

  function goBackOneStep() {
    if (viewingSource) {
      setViewingSource(false);
    } else if (level === "file" && activeFolderId) {
      goToFolder();
    } else {
      goToRepo();
    }
  }

  function selectComponent(id: string) {
    const isExternal = id.startsWith("ext:");
    if (!isExternal && !byId.has(id)) return;
    setSelectedGroupId(null);
    setSelectedComponentId(id);
    setSelectedNodeId(isExternal ? null : id);
    // Files open straight into their source; folders and external systems
    // have none, so they get the details panel.
    setViewingSource(Boolean(repo) && !isExternal && byId.get(id)?.type === "file");
  }

  function selectGroup(groupId: string) {
    setSelectedGroupId(groupId);
    setSelectedComponentId(null);
    setSelectedNodeId(null);
    setViewingSource(false);
    setOverviewOpen(false);
    setAskOpen(true);
  }

  function clearMapSelection() {
    setSelectedGroupId(null);
    setSelectedComponentId(null);
    setSelectedNodeId(null);
  }

  function goToMap() {
    if (mapStatus === "pending") return;
    const memberIds = new Set((architecture?.nodes ?? []).map((n) => n.id));
    const current = selectedNodeId ? byId.get(selectedNodeId) : undefined;
    const onMap = current
      ? memberIds.has(current.id)
        ? current.id
        : current.parent && memberIds.has(current.parent)
          ? current.parent
          : null
      : null;
    setMode("map");
    setLevel("repo");
    setActiveFolderId(null);
    setViewingSource(false);
    setSelectedComponentId(onMap);
    setSelectedNodeId(onMap);
  }

  function goToFolders() {
    setMode("folders");
    if (!showMap) return;
    const current = selectedNodeId ? byId.get(selectedNodeId) : undefined;
    if (current) {
      openInExplorer(current);
    } else {
      setSelectedComponentId(null);
      setSelectedNodeId(null);
    }
  }

  function openInExplorer(node: GraphNode) {
    setSelectedComponentId(null);
    setViewingSource(false);
    if (node.type === "folder") {
      setActiveFolderId(node.id);
      setSelectedNodeId(node.id);
      setLevel("folder");
    } else {
      setActiveFolderId(node.parent);
      setSelectedNodeId(node.id);
      // Land in the file's folder with its card highlighted. Its source is a
      // click away, and is not reopened here: arriving from the map usually
      // means the reader has just closed it.
      setLevel(repo ? "folder" : "file");
    }
  }

  const selectedNode = selectedNodeId ? byId.get(selectedNodeId) ?? null : null;
  const selectedAnnotations = selectedNode
    ? graph.annotations.filter((a) => selectedNode.annotations.includes(a.id))
    : [];

  const selection = useMemo<ComponentSelection | undefined>(() => {
    if (!architecture || !selectedComponentId) return undefined;
    const member = architecture.nodes.find((n) => n.id === selectedComponentId);
    if (!member) return undefined;
    const otherFor = (id: string): GraphNode | undefined => {
      const real = byId.get(id);
      if (real) return real;
      const ext = architecture.nodes.find((n) => n.id === id && n.external);
      return ext
        ? { id: ext.label ?? id.replace(/^ext:/, ""), type: "file", parent: null, summary: ext.description ?? "", dependencies: [], annotations: [] }
        : undefined;
    };
    const resolve = (edges: Architecture["edges"], pick: (e: Architecture["edges"][number]) => string) =>
      edges.flatMap((edge) => {
        const other = otherFor(pick(edge));
        return other ? [{ edge, other, otherId: pick(edge) }] : [];
      });
    return {
      external: member.external ? { label: member.label ?? member.id.replace(/^ext:/, ""), description: member.description ?? null } : undefined,
      group: architecture.groups.find((g) => g.id === member.group) ?? null,
      inbound: resolve(architecture.edges.filter((e) => e.target === member.id), (e) => e.source),
      outbound: resolve(architecture.edges.filter((e) => e.source === member.id), (e) => e.target),
    };
  }, [architecture, selectedComponentId, byId]);

  // The details panel is for what has no source view of its own: folders,
  // external systems, and every node of the fixture demo. A repository file
  // shows all of this in the source viewer's side bar instead.
  const fileHasSourceView = Boolean(repo && selectedNode?.type === "file");
  const panelOpen = Boolean((selectedNode && !fileHasSourceView) || selection?.external);
  const dependents = useMemo(
    () => (selectedNodeId ? graph.nodes.filter((n) => n.dependencies.includes(selectedNodeId)).map((n) => n.id) : []),
    [graph.nodes, selectedNodeId],
  );

  function navigateTo(id: string) {
    const target = byId.get(id);
    if (!target) {
      if (id.startsWith("ext:")) selectComponent(id);
      return;
    }
    if (showMap) {
      const onMap = architecture?.nodes.some((n) => n.id === id);
      setSelectedComponentId(onMap ? id : null);
    } else if (target.parent && target.parent !== activeFolderId) {
      setActiveFolderId(target.parent);
      setLevel("folder");
    }
    setSelectedNodeId(id);
    setViewingSource(target.type === "file");
  }

  // What "this" means in an architecture question: the selected node, else
  // the selected section, else nothing (the whole map).
  const askFocus = useMemo<AskFocus | null>(() => {
    if (!architecture) return null;
    if (selectedComponentId) {
      const member = architecture.nodes.find((n) => n.id === selectedComponentId);
      if (member) return { kind: "node", id: member.id, label: member.external ? member.label ?? member.id : member.id };
    }
    if (selectedGroupId) {
      const group = architecture.groups.find((g) => g.id === selectedGroupId);
      if (group) return { kind: "group", id: group.id, label: group.label };
    }
    return null;
  }, [architecture, selectedComponentId, selectedGroupId]);

  function nodeCategory(node: GraphNode): "folder" | "code" | "other" {
    if (node.type === "folder") return "folder";
    return languageOf(node.id) ? "code" : "other";
  }

  function toneVars(node: GraphNode): CSSProperties {
    const tone = node.type === "file" ? toneOf(node.id, theme) : null;
    if (!tone) return {};
    return {
      "--tone-fill": tone.fill,
      "--tone-stroke": tone.stroke,
      "--tone-text": tone.text,
      "--tone-accent": tone.accent,
    } as CSSProperties;
  }

  // The legend names the kinds actually on screen, not a fixed list: at repo
  // level that's the whole repo, inside a folder just that folder's files.
  const legendPaths = graph.nodes
    .filter((n) => n.type === "file" && (level === "repo" || n.parent === activeFolderId))
    .map((n) => n.id);
  const legend = legendFor(legendPaths, theme);

  const canShowMap = mapStatus !== "unavailable";
  const overviewShown = level === "repo" && overviewOpen && hasOverview;
  // Once the core files and the map are in, the progress HUD gives way to a
  // pill in the top bar that shows the background files filling in.
  const coreReady = live?.phase === "core_ready" || live?.phase === "done";

  // "M" flips between the two views from anywhere, unless the reader is
  // typing a question or reading source.
  useEffect(() => {
    if (!canShowMap) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key.toLowerCase() !== "m" || e.metaKey || e.ctrlKey || e.altKey) return;
      const target = e.target as HTMLElement | null;
      if (target && (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName))) return;
      if (viewingSource) return;
      e.preventDefault();
      if (showMap) goToFolders();
      else goToMap();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });

  return (
    <div className={`viewer ${showMap ? "" : "viewer--pannable"} ${live ? "viewer--live" : ""}`} ref={viewerRef}>
      <div className={`viewer__topbar ${panelOpen ? "viewer__topbar--panel-open" : ""}`}>
      <div className="breadcrumbs">
        <button onClick={onBack} title="Back to repo picker">
          ←
        </button>
        <span className="breadcrumbs__sep">/</span>
        <button onClick={goToRepo} className={level === "repo" ? "active" : ""}>
          repo
        </button>
        {activeFolderId && (
          <>
            <span className="breadcrumbs__sep">/</span>
            <button onClick={goToFolder} className={level === "folder" ? "active" : ""}>
              {activeFolderId}
            </button>
          </>
        )}
        {level === "file" && selectedNode && (
          <>
            <span className="breadcrumbs__sep">/</span>
            <button className="active">{selectedNode.id.split("/").pop()}</button>
          </>
        )}
        {(level !== "repo" || viewingSource) && (
          <>
            <span className="breadcrumbs__sep">/</span>
            <button className="breadcrumbs__back" onClick={goBackOneStep} title="Back one step">
              ↰ back
            </button>
          </>
        )}
        {showMap && repo && architecture && (
          <button
            className={`breadcrumbs__ask ${askOpen ? "active" : ""}`}
            onClick={() => {
              setAskOpen((v) => !v);
              setOverviewOpen(false);
            }}
            title="Ask a question about this architecture"
          >
            ✦ ask
          </button>
        )}
        {level === "repo" && hasOverview && (
          <button
            className={`breadcrumbs__overview ${overviewOpen ? "active" : ""}`}
            onClick={() => {
              setOverviewOpen((v) => !v);
              setAskOpen(false);
            }}
            title={overviewOpen ? "Collapse the project overview" : "Show the project overview"}
            aria-expanded={overviewOpen}
          >
            ◎ overview
          </button>
        )}
      </div>
      {canShowMap && (
        <div
          className="view-switch"
          role="tablist"
          aria-label="Switch between the architecture map and the folder explorer"
        >
          <button
            role="tab"
            aria-selected={showMap}
            className={showMap ? "active" : ""}
            disabled={mapStatus === "pending"}
            onClick={goToMap}
            title={
              mapStatus === "pending"
                ? "The map is built from the core files. It unlocks as soon as they are summarized"
                : "Architecture map: files grouped into semantic layers, with the flows between them (M)"
            }
          >
            <span className="view-switch__icon" aria-hidden="true">◈</span>
            Map{mapStatus === "pending" ? " …" : ""}
          </button>
          <button
            role="tab"
            aria-selected={!showMap}
            className={!showMap ? "active" : ""}
            onClick={goToFolders}
            title="Folder explorer: every folder and file, zoom in level by level (M)"
          >
            <span className="view-switch__icon" aria-hidden="true">▦</span>
            Folders
          </button>
          <kbd className="view-switch__key" aria-hidden="true">M</kbd>
        </div>
      )}
      {live && coreReady && <AnalysisProgress progress={live} variant="pill" />}
      </div>
      <div className={`viewer__tools ${panelOpen ? "viewer__tools--panel-open" : ""}`}>
        <ThemeToggle theme={theme} onToggle={onToggleTheme} />
      </div>
      {!showMap && free && (
        <button className="viewer__recenter" onClick={() => setFree(null)} title="Return the camera to where navigation put it">
          ⤢ recenter
        </button>
      )}
      {!showMap && (
        <div className="viewer__legend" aria-label="Node color legend">
          <span><i className="viewer__legend-swatch viewer__legend-swatch--folder" />Folders</span>
          {legend.map((entry) => (
            <span key={entry.label}><i className="viewer__legend-swatch" style={{ background: entry.color }} />{entry.label}</span>
          ))}
          <span><i className="viewer__legend-swatch viewer__legend-swatch--other" />Other</span>
        </div>
      )}

      {showMap && architecture && (
        <Suspense fallback={<MapSkeleton />}>
          <div
            className={`arch-frame ${panelOpen ? "arch-frame--panel-open" : ""} ${
              (askOpen && repo) || overviewShown ? "arch-frame--ask-open" : ""
            }`}
          >
            <ArchitectureView
              architecture={architecture}
              nodes={graph.nodes}
              theme={theme}
              selectedId={selectedComponentId}
              onSelect={selectComponent}
              selectedGroupId={selectedGroupId}
              onSelectGroup={repo ? selectGroup : undefined}
            />
          </div>
        </Suspense>
      )}
      {showMap && !architecture && mapStatus === "loading" && <MapSkeleton />}
      {showMap && !architecture && (
        <div className="arch-placeholder">
          {mapStatus === "loading" ? (
            <>
              <Spinner size="lg" label="Mapping the architecture…" />
              <p>
                One-time step for this repository: the model is grouping its files into components and
                layers. This can take a minute or two.
              </p>
              <button className="arch-placeholder__link" onClick={() => setMode("folders")}>
                Browse folders in the meantime
              </button>
            </>
          ) : (
            <>
              <p className="arch-placeholder__error">{mapError ?? "No architecture map is available."}</p>
              <div className="arch-placeholder__actions">
                {repo && (
                  <button className="detail-panel__view-source" onClick={() => setMapStatus("loading")}>
                    Try again
                  </button>
                )}
                <button className="arch-placeholder__link" onClick={() => setMode("folders")}>
                  Browse folders instead
                </button>
              </div>
            </>
          )}
        </div>
      )}

      <div
        className={`world ${free ? "world--free" : ""}`}
        style={{
          transform: `translate(${(free ?? { tx }).tx}px, ${(free ?? { ty }).ty}px) scale(${(free ?? { scale }).scale})`,
          visibility: showMap ? "hidden" : "visible",
        }}
      >
        {graph.nodes.map((node) => {
          const pos = positions[node.id];
          if (!pos) return null;
          const visible = isVisible(node);
          const isSelected = node.id === selectedNodeId;
          const preview = level === "repo" && node.type === "folder" ? childrenByParent.get(node.id) ?? [] : null;
          // No summary yet: the analysis is still getting to this file, or it
          // stopped part way and picks the file up on the next open.
          const pending = node.type === "file" && !node.summary && (Boolean(live) || graph.complete === false);
          return (
            <div
              key={node.id}
              className={`node node--${nodeCategory(node)} ${isSelected ? "node--selected" : ""} ${pending ? "node--pending" : ""}`}
              data-lang={node.type === "file" ? labelOf(node.id) ?? undefined : undefined}
              style={{
                ...toneVars(node),
                left: pos.x,
                top: pos.y,
                opacity: visible ? 1 : 0,
                pointerEvents: visible ? "auto" : "none",
              }}
              onClick={() => handleNodeClick(node)}
            >
              <div className="node__name">{node.id.split("/").pop()}</div>
              {level !== "repo" && node.type === "file" && node.summary && (
                <div className="node__summary">{truncate(node.summary, 70)}</div>
              )}
              {visible && level !== "repo" && pending && (
                <div className="node__summary node__summary--pending" aria-label="Summary not written yet">
                  <span /><span />
                </div>
              )}
              {preview && preview.length > 0 && (
                <div className="node__preview" aria-hidden="true">
                  {preview.slice(0, 4).map((child) => (
                    <span key={child.id} className="node__preview-chip">
                      {child.id.split("/").pop()}
                    </span>
                  ))}
                  {preview.length > 4 && (
                    <span className="node__preview-chip node__preview-chip--more">+{preview.length - 4} more</span>
                  )}
                </div>
              )}
            </div>
          );
        })}
      </div>

      {panelOpen && (
        <DetailPanel
          analyzing={Boolean(live)}
          node={selectedNode}
          annotations={selectedAnnotations}
          selection={selection}
          onSelectComponent={selectComponent}
          onOpenInExplorer={selectedNode && selection ? () => openInExplorer(selectedNode) : undefined}
          onAskAbout={
            showMap && repo && selection
              ? () => {
                  setOverviewOpen(false);
                  setAskOpen(true);
                }
              : undefined
          }
          // Dismissing the panel has to step the camera out too: at file
          // level it's aimed at the very node being deselected, so leaving
          // the level alone would point it at nothing.
          onClose={() => {
            setViewingSource(false);
            if (level === "file" && activeFolderId) goToFolder();
            else goToRepo();
          }}
          onViewSource={
            repo && selectedNode?.type === "file" ? () => setViewingSource(true) : undefined
          }
          fileRationale={
            repo && selectedNode?.type === "file"
              ? { owner: repo.owner, name: repo.name, path: selectedNode.id }
              : undefined
          }
        />
      )}

      {viewingSource && repo && selectedNode && (
        <Suspense
          fallback={<SourceViewerSkeleton />}
        >
          <SourceViewer
            owner={repo.owner}
            name={repo.name}
            node={selectedNode}
            annotations={selectedAnnotations}
            dependents={dependents}
            selection={showMap ? selection : undefined}
            onNavigate={navigateTo}
            onAskAbout={
              showMap && selection
                ? () => {
                    setViewingSource(false);
                    setOverviewOpen(false);
                    setAskOpen(true);
                  }
                : undefined
            }
            onClose={() => setViewingSource(false)}
          />
        </Suspense>
      )}

      {showMap && askOpen && repo && architecture && (
        <ArchitectureAsk
          owner={repo.owner}
          name={repo.name}
          focus={askFocus}
          onClearFocus={clearMapSelection}
          onShowFocus={(kind, id) => (kind === "group" ? selectGroup(id) : selectComponent(id))}
          onClose={() => setAskOpen(false)}
        />
      )}

      <div className="viewer__dock">
        {overviewShown && (
          <aside className="overview-panel" aria-label="Project overview">
            <button
              className="overview-panel__close"
              onClick={() => setOverviewOpen(false)}
              aria-label="Collapse the overview"
              title="Collapse (the ◎ overview button brings it back)"
            >
              ×
            </button>
            {hasOverviewCard ? (
              <ProjectOverview owner={repo!.owner} name={repo!.name} overview={graph.overview} />
            ) : (
              <div className="overview-card" aria-label="Project overview is being written">
                <div className="overview-card__kind">Project overview</div>
                <h2 className="overview-card__title">{repo!.name}</h2>
                <SkeletonLines lines={5} />
              </div>
            )}
          </aside>
        )}
        {live && !coreReady && !viewingSource && (
          <AnalysisProgress progress={live} variant="hud" compact={level !== "repo"} />
        )}
      </div>
    </div>
  );
}
