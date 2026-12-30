/* ==========================================================================
   Synapse PKM — Interactive Force-Directed Knowledge Graph (HTML5 Canvas)
   Zero-dependency physics layout with pan, zoom, drag, hover focus, and
   double-click navigation. Works for both full Global Graph & compact Local Graph.
   ========================================================================== */

window.PKMGraph = (function () {
  "use strict";

  class KnowledgeGraph {
    constructor(canvas, options = {}) {
      this.canvas = canvas;
      this.ctx = canvas.getContext("2d");
      this.options = Object.assign(
        {
          compact: false,
          centerId: null,
          highlightQuery: "",
          onSelect: null,
          onOpen: null,
        },
        options
      );

      this.nodes = [];
      this.edges = [];
      this.nodeMap = new Map();
      this.adj = new Map();

      // Viewport transform
      this.scale = 1;
      this.offsetX = 0;
      this.offsetY = 0;
      this.width = 600;
      this.height = 400;

      // Interaction state
      this.hovered = null;
      this.selected = null;
      this.draggingNode = null;
      this.panning = false;
      this.lastMouse = { x: 0, y: 0 };
      this.dragMoved = false;
      this.rafId = null;
      this.ticks = 0;

      this._bindEvents();
      this.resize();
      this._resizeObserver = new ResizeObserver(() => this.resize());
      this._resizeObserver.observe(this.canvas.parentElement || this.canvas);
    }

    destroy() {
      if (this.rafId) cancelAnimationFrame(this.rafId);
      if (this._resizeObserver) this._resizeObserver.disconnect();
    }

    resize() {
      const parent = this.canvas.parentElement;
      const rect = parent ? parent.getBoundingClientRect() : { width: 600, height: 400 };
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      this.width = Math.max(120, rect.width);
      this.height = Math.max(120, rect.height);
      this.canvas.width = Math.floor(this.width * dpr);
      this.canvas.height = Math.floor(this.height * dpr);
      this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      this.draw();
    }

    setData(data) {
      const oldPos = new Map();
      for (const n of this.nodes) {
        oldPos.set(n.id, { x: n.x, y: n.y });
      }

      const rawNodes = data.nodes || [];
      const count = Math.max(rawNodes.length, 1);
      const radius = this.options.compact ? 58 : Math.min(260, 75 + Math.sqrt(count) * 44);

      this.nodes = rawNodes.map((n, idx) => {
        const prev = oldPos.get(n.id);
        const angle = (idx / count) * Math.PI * 2;
        const isCenter = this.options.centerId != null && String(n.id) === String(this.options.centerId);
        return {
          ...n,
          x: prev ? prev.x : isCenter ? 0 : Math.cos(angle) * radius * (0.7 + (idx % 3) * 0.16),
          y: prev ? prev.y : isCenter ? 0 : Math.sin(angle) * radius * (0.7 + (idx % 3) * 0.16),
          vx: 0,
          vy: 0,
          r: this.options.compact
            ? isCenter ? 9 : 6
            : Math.max(6, Math.min(18, 6.5 + (n.degree || 0) * 1.35)),
          pinned: isCenter,
        };
      });

      this.nodeMap = new Map(this.nodes.map((n) => [String(n.id), n]));
      this.adj = new Map();
      this.edges = (data.edges || [])
        .map((e) => {
          const s = this.nodeMap.get(String(e.source));
          const t = this.nodeMap.get(String(e.target));
          if (!s || !t) return null;
          if (!this.adj.has(String(s.id))) this.adj.set(String(s.id), new Set());
          if (!this.adj.has(String(t.id))) this.adj.set(String(t.id), new Set());
          this.adj.get(String(s.id)).add(String(t.id));
          this.adj.get(String(t.id)).add(String(s.id));
          return { source: s, target: t, resolved: e.resolved !== false };
        })
        .filter(Boolean);

      this.offsetX = this.width / 2;
      this.offsetY = this.height / 2;
      this.scale = this.options.compact ? 1 : 0.95;
      this.ticks = 0;
      this._startLoop();
    }

    setHighlightQuery(q) {
      this.options.highlightQuery = String(q || "").trim().toLowerCase();
      this.draw();
    }

    zoomBy(factor) {
      const next = Math.max(0.28, Math.min(3.5, this.scale * factor));
      const cx = this.width / 2;
      const cy = this.height / 2;
      this.offsetX = cx - (cx - this.offsetX) * (next / this.scale);
      this.offsetY = cy - (cy - this.offsetY) * (next / this.scale);
      this.scale = next;
      this.draw();
    }

    resetView() {
      this.scale = 1;
      this.offsetX = this.width / 2;
      this.offsetY = this.height / 2;
      this.draw();
    }

    reheat() {
      this.ticks = 0;
      this._startLoop();
    }

    _toWorld(mx, my) {
      return {
        x: (mx - this.offsetX) / this.scale,
        y: (my - this.offsetY) / this.scale,
      };
    }

    _hitTest(mx, my) {
      const p = this._toWorld(mx, my);
      let best = null;
      let bestDist = Infinity;
      for (const n of this.nodes) {
        const dx = p.x - n.x;
        const dy = p.y - n.y;
        const d = Math.hypot(dx, dy);
        const hitR = n.r + (this.options.compact ? 8 : 6);
        if (d <= hitR && d < bestDist) {
          best = n;
          bestDist = d;
        }
      }
      return best;
    }

    _bindEvents() {
      const getPos = (ev) => {
        const rect = this.canvas.getBoundingClientRect();
        return { x: ev.clientX - rect.left, y: ev.clientY - rect.top };
      };

      this.canvas.addEventListener("pointerdown", (ev) => {
        const p = getPos(ev);
        this.lastMouse = p;
        this.dragMoved = false;
        const hit = this._hitTest(p.x, p.y);
        if (hit) {
          this.draggingNode = hit;
          this.selected = hit;
          if (this.options.onSelect) this.options.onSelect(hit);
          this.ticks = Math.min(this.ticks, 120);
          this._startLoop();
        } else {
          this.panning = true;
        }
        this.canvas.setPointerCapture(ev.pointerId);
      });

      this.canvas.addEventListener("pointermove", (ev) => {
        const p = getPos(ev);
        if (this.draggingNode) {
          const w = this._toWorld(p.x, p.y);
          this.draggingNode.x = w.x;
          this.draggingNode.y = w.y;
          this.draggingNode.vx = 0;
          this.draggingNode.vy = 0;
          this.dragMoved = true;
          this.draw();
          return;
        }
        if (this.panning) {
          this.offsetX += p.x - this.lastMouse.x;
          this.offsetY += p.y - this.lastMouse.y;
          this.lastMouse = p;
          this.dragMoved = true;
          this.draw();
          return;
        }
        const hit = this._hitTest(p.x, p.y);
        if (hit !== this.hovered) {
          this.hovered = hit;
          this.canvas.style.cursor = hit ? "pointer" : "grab";
          this.draw();
        }
      });

      const release = () => {
        if (this.draggingNode && !this.dragMoved && this.options.compact && this.options.onOpen) {
          this.options.onOpen(this.draggingNode);
        }
        this.draggingNode = null;
        this.panning = false;
      };
      this.canvas.addEventListener("pointerup", release);
      this.canvas.addEventListener("pointercancel", release);

      this.canvas.addEventListener("dblclick", (ev) => {
        const p = getPos(ev);
        const hit = this._hitTest(p.x, p.y);
        if (hit && this.options.onOpen) this.options.onOpen(hit);
      });

      this.canvas.addEventListener(
        "wheel",
        (ev) => {
          ev.preventDefault();
          const p = getPos(ev);
          const factor = ev.deltaY < 0 ? 1.12 : 0.89;
          const next = Math.max(0.28, Math.min(3.5, this.scale * factor));
          this.offsetX = p.x - (p.x - this.offsetX) * (next / this.scale);
          this.offsetY = p.y - (p.y - this.offsetY) * (next / this.scale);
          this.scale = next;
          this.draw();
        },
        { passive: false }
      );
    }

    _startLoop() {
      if (this.rafId) return;
      const step = () => {
        this.rafId = null;
        const maxTicks = this.options.compact ? 140 : 240;
        if (this.ticks < maxTicks || this.draggingNode) {
          this._simulate();
          this.draw();
          this.ticks++;
          this.rafId = requestAnimationFrame(step);
        } else {
          this.draw();
        }
      };
      this.rafId = requestAnimationFrame(step);
    }

    _simulate() {
      const nodes = this.nodes;
      const edges = this.edges;
      const repulsion = this.options.compact ? 950 : 3200;
      const springLen = this.options.compact ? 58 : 115;
      const springK = 0.045;
      const gravity = this.options.compact ? 0.05 : 0.018;
      const damping = 0.82;

      // Pairwise repulsion
      for (let i = 0; i < nodes.length; i++) {
        for (let j = i + 1; j < nodes.length; j++) {
          const a = nodes[i];
          const b = nodes[j];
          let dx = b.x - a.x;
          let dy = b.y - a.y;
          let d2 = dx * dx + dy * dy + 1;
          const d = Math.sqrt(d2);
          const f = repulsion / d2;
          const fx = (dx / d) * f;
          const fy = (dy / d) * f;
          if (a !== this.draggingNode && !a.pinned) { a.vx -= fx; a.vy -= fy; }
          if (b !== this.draggingNode && !b.pinned) { b.vx += fx; b.vy += fy; }
        }
      }

      // Edge springs
      for (const e of edges) {
        const a = e.source;
        const b = e.target;
        const dx = b.x - a.x;
        const dy = b.y - a.y;
        const d = Math.hypot(dx, dy) || 1;
        const f = (d - springLen) * springK;
        const fx = (dx / d) * f;
        const fy = (dy / d) * f;
        if (a !== this.draggingNode && !a.pinned) { a.vx += fx; a.vy += fy; }
        if (b !== this.draggingNode && !b.pinned) { b.vx -= fx; b.vy -= fy; }
      }

      // Gravity + integration
      for (const n of nodes) {
        if (n === this.draggingNode || n.pinned) continue;
        n.vx -= n.x * gravity;
        n.vy -= n.y * gravity;
        n.vx *= damping;
        n.vy *= damping;
        const speed = Math.hypot(n.vx, n.vy);
        if (speed > 24) {
          n.vx = (n.vx / speed) * 24;
          n.vy = (n.vy / speed) * 24;
        }
        n.x += n.vx;
        n.y += n.vy;
      }
    }

    draw() {
      const ctx = this.ctx;
      const styles = getComputedStyle(document.documentElement);
      const isDark = document.documentElement.getAttribute("data-theme") === "dark";
      const textCol = styles.getPropertyValue("--text").trim() || (isDark ? "#eef1f7" : "#141923");
      const accentCol = styles.getPropertyValue("--accent").trim() || "#5b5ce6";
      const edgeBase = isDark ? "rgba(148,163,184,0.28)" : "rgba(100,116,139,0.26)";
      const edgeDim = isDark ? "rgba(148,163,184,0.06)" : "rgba(100,116,139,0.07)";

      ctx.clearRect(0, 0, this.width, this.height);

      // Subtle dot grid in full graph view
      if (!this.options.compact) {
        const grid = 28 * this.scale;
        if (grid >= 12) {
          ctx.fillStyle = isDark ? "rgba(255,255,255,0.035)" : "rgba(15,23,42,0.045)";
          const sx = ((this.offsetX % grid) + grid) % grid;
          const sy = ((this.offsetY % grid) + grid) % grid;
          for (let x = sx; x < this.width; x += grid) {
            for (let y = sy; y < this.height; y += grid) {
              ctx.fillRect(x, y, 1.5, 1.5);
            }
          }
        }
      }

      const focus = this.hovered || (this.options.compact ? null : this.selected);
      const focusId = focus ? String(focus.id) : null;
      const neighbors = focusId ? (this.adj.get(focusId) || new Set()) : null;
      const q = this.options.highlightQuery;

      ctx.save();
      ctx.translate(this.offsetX, this.offsetY);
      ctx.scale(this.scale, this.scale);

      // Edges
      for (const e of this.edges) {
        const sid = String(e.source.id);
        const tid = String(e.target.id);
        const connected = focusId && (sid === focusId || tid === focusId);
        ctx.beginPath();
        ctx.moveTo(e.source.x, e.source.y);
        ctx.lineTo(e.target.x, e.target.y);
        if (!e.resolved) {
          ctx.setLineDash([4, 4]);
        } else {
          ctx.setLineDash([]);
        }
        if (connected) {
          ctx.strokeStyle = accentCol;
          ctx.lineWidth = 1.9 / Math.sqrt(this.scale);
        } else if (focusId) {
          ctx.strokeStyle = edgeDim;
          ctx.lineWidth = 1 / Math.sqrt(this.scale);
        } else {
          ctx.strokeStyle = edgeBase;
          ctx.lineWidth = 1.25 / Math.sqrt(this.scale);
        }
        ctx.stroke();
      }
      ctx.setLineDash([]);

      // Nodes
      for (const n of this.nodes) {
        const nid = String(n.id);
        const isFocus = focusId === nid;
        const isNeighbor = neighbors && neighbors.has(nid);
        const matchesQ = q && n.label.toLowerCase().includes(q);
        const dimmed = (focusId && !isFocus && !isNeighbor) || (q && !matchesQ && !focusId);
        const isCenter = this.options.centerId != null && nid === String(this.options.centerId);

        ctx.globalAlpha = dimmed ? 0.22 : 1;

        if (isFocus || matchesQ || isCenter) {
          ctx.beginPath();
          ctx.arc(n.x, n.y, n.r + 4.5, 0, Math.PI * 2);
          ctx.fillStyle = isDark ? "rgba(116,118,255,0.28)" : "rgba(91,92,230,0.18)";
          ctx.fill();
        }

        ctx.beginPath();
        ctx.arc(n.x, n.y, n.r, 0, Math.PI * 2);
        ctx.fillStyle = n.resolved === false ? (isDark ? "#1e222e" : "#ffffff") : (n.color || accentCol);
        ctx.fill();

        if (n.resolved === false) {
          ctx.setLineDash([2.5, 2.5]);
          ctx.strokeStyle = "#f59e0b";
          ctx.lineWidth = 1.6;
          ctx.stroke();
          ctx.setLineDash([]);
        } else if (isFocus || isCenter) {
          ctx.strokeStyle = accentCol;
          ctx.lineWidth = 2;
          ctx.stroke();
        } else {
          ctx.strokeStyle = isDark ? "rgba(15,17,23,0.75)" : "rgba(255,255,255,0.88)";
          ctx.lineWidth = 1.3;
          ctx.stroke();
        }

        // Labels
        const showLabel = this.options.compact
          ? (this.nodes.length <= 12 || isFocus || isCenter || isNeighbor)
          : (this.scale >= 0.65 || isFocus || isNeighbor || matchesQ || (n.degree || 0) >= 3);
        if (showLabel) {
          const fs = this.options.compact ? 10 : Math.max(9.5, 11.5 / Math.pow(this.scale, 0.35));
          ctx.font = `${isFocus || isCenter ? "600" : "500"} ${fs}px Inter, -apple-system, Segoe UI, sans-serif`;
          ctx.textAlign = "center";
          ctx.textBaseline = "top";
          const label = n.label.length > 24 ? n.label.slice(0, 23) + "…" : n.label;
          ctx.fillStyle = textCol;
          ctx.fillText(label, n.x, n.y + n.r + 4);
        }
      }

      ctx.globalAlpha = 1;
      ctx.restore();
    }
  }

  return { KnowledgeGraph };
})();
