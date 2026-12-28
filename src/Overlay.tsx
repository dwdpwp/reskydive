/**
 * Full-screen transparent overlay renderer (`#/overlay`).
 * Draws brain overlay ops (pen/marker/circle/ellipse/label/caption/cursor)
 * on a Canvas 2D surface. Coordinates arrive in physical pixels relative to
 * the primary display origin and are converted to CSS px via devicePixelRatio.
 */
import { useEffect, useRef } from 'react';
import './overlay.css';
import {
  DEFAULT_CONFIG,
  type CursorKind,
  type DisplayInfo,
  type OverlayColor,
  type OverlayOp,
} from './types';

const PALETTE: Record<OverlayColor, string> = {
  coral: '#ff6b5e',
  rose: '#ff7d9c',
  amber: '#ffb454',
  gold: '#ffd166',
  sky: '#6fb5ff',
  mint: '#4fd1a5',
  violet: '#b79cff',
  white: '#f4f7ff',
  ink: '#0f172b',
};

const FONT_STACK = '"Segoe UI Variable", "Microsoft YaHei UI", "PingFang SC", system-ui, sans-serif';
const RIPPLE_MS = 900;
const CURSOR_IDLE_MS = 1600;
const FADE_MS = 420;

interface Stroke {
  kind: 'pen' | 'marker';
  points: Array<[number, number]>;
  color: OverlayColor;
  width: number;
  ttl: number;
  born: number;
}
interface EllipseShape {
  kind: 'circle' | 'ellipse';
  cx: number;
  cy: number;
  rx: number;
  ry: number;
  angle: number;
  color: OverlayColor;
  width: number;
  ttl: number;
  born: number;
}
interface LabelShape {
  kind: 'label';
  x: number;
  y: number;
  text: string;
  color: OverlayColor;
  bg: boolean;
  ttl: number;
  born: number;
}
interface CaptionShape {
  kind: 'caption';
  text: string;
  ttl: number;
  born: number;
}
type Shape = Stroke | EllipseShape | LabelShape | CaptionShape;

interface Ripple {
  x: number;
  y: number;
  born: number;
  kind: CursorKind;
}

interface CursorState {
  x: number;
  y: number;
  kind: CursorKind;
  down: boolean;
  touchedAt: number;
  active: boolean;
  ripples: Ripple[];
}

function isNum(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value);
}

export default function Overlay() {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const displayRef = useRef<DisplayInfo>({ originX: 0, originY: 0, width: 1, height: 1, scaleFactor: 1 });
  const shapesRef = useRef<Shape[]>([]);
  const cursorRef = useRef<CursorState>({
    x: 0,
    y: 0,
    kind: 'move',
    down: false,
    touchedAt: 0,
    active: false,
    ripples: [],
  });
  const rafRef = useRef(0);
  const ctxRef = useRef<CanvasRenderingContext2D | null>(null);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const api = window.reskydive;

    const getCtx = (): CanvasRenderingContext2D | null => {
      if (ctxRef.current) return ctxRef.current;
      const ctx = canvas.getContext('2d');
      if (ctx) {
        ctxRef.current = ctx;
        ctx.lineJoin = 'round';
        ctx.lineCap = 'round';
      }
      return ctx;
    };

    const toCss = (px: number, py: number): [number, number] => {
      const d = displayRef.current;
      const dpr = window.devicePixelRatio || 1;
      return [(px - d.originX) / dpr, (py - d.originY) / dpr];
    };

    const ttlOf = (op: { ttl?: number }): number => {
      const fallback = DEFAULT_CONFIG.overlay.ttl;
      return isNum(op.ttl) && op.ttl > 0 ? op.ttl : fallback;
    };

    const resize = (): void => {
      const dpr = window.devicePixelRatio || 1;
      const w = Math.max(1, window.innerWidth);
      const h = Math.max(1, window.innerHeight);
      const nextW = Math.round(w * dpr);
      const nextH = Math.round(h * dpr);
      if (canvas.width !== nextW || canvas.height !== nextH) {
        canvas.width = nextW;
        canvas.height = nextH;
      }
      const ctx = getCtx();
      if (ctx) ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      schedule();
    };

    const truncate = (ctx: CanvasRenderingContext2D, text: string, maxWidth: number): string => {
      if (ctx.measureText(text).width <= maxWidth) return text;
      let out = text;
      while (out.length > 1 && ctx.measureText(`${out}…`).width > maxWidth) out = out.slice(0, -1);
      return `${out}…`;
    };

    const drawRoundedRect = (
      ctx: CanvasRenderingContext2D,
      x: number,
      y: number,
      w: number,
      h: number,
      r: number,
    ): void => {
      const radius = Math.min(r, w / 2, h / 2);
      ctx.beginPath();
      ctx.moveTo(x + radius, y);
      ctx.arcTo(x + w, y, x + w, y + h, radius);
      ctx.arcTo(x + w, y + h, x, y + h, radius);
      ctx.arcTo(x, y + h, x, y, radius);
      ctx.arcTo(x, y, x + w, y, radius);
      ctx.closePath();
    };

    const drawCursorGlyph = (
      ctx: CanvasRenderingContext2D,
      x: number,
      y: number,
      alpha: number,
      down: boolean,
    ): void => {
      if (alpha <= 0.01) return;
      ctx.save();
      ctx.globalAlpha = alpha;
      ctx.translate(x, y);
      const scale = down ? 0.86 : 1;
      ctx.scale(scale, scale);
      ctx.beginPath();
      ctx.moveTo(0, 0);
      ctx.lineTo(0, 17);
      ctx.lineTo(4.4, 13.2);
      ctx.lineTo(7.1, 19.6);
      ctx.lineTo(9.9, 18.4);
      ctx.lineTo(7.2, 12);
      ctx.lineTo(12.6, 12);
      ctx.closePath();
      ctx.fillStyle = down ? '#ffd166' : '#f8faff';
      ctx.strokeStyle = 'rgba(10, 16, 34, 0.9)';
      ctx.lineWidth = 1.4;
      ctx.fill();
      ctx.stroke();
      ctx.restore();
    };

    const draw = (now: number): void => {
      const ctx = getCtx();
      if (!ctx) return;
      ctx.clearRect(0, 0, window.innerWidth, window.innerHeight);

      const shapes = shapesRef.current;
      const alive: Shape[] = [];
      for (const shape of shapes) {
        const age = now - shape.born;
        if (shape.ttl > 0 && age >= shape.ttl) continue;
        alive.push(shape);
        const alpha =
          shape.ttl > 0 ? Math.max(0, Math.min(1, (shape.ttl - age) / FADE_MS)) : 1;
        if (shape.kind === 'pen' || shape.kind === 'marker') {
          const color = PALETTE[shape.color] ?? PALETTE.coral;
          ctx.save();
          ctx.globalAlpha = alpha * (shape.kind === 'marker' ? 0.32 : 0.95);
          ctx.strokeStyle = color;
          ctx.fillStyle = color;
          ctx.lineWidth = shape.width;
          ctx.lineCap = 'round';
          ctx.lineJoin = 'round';
          const pts = shape.points;
          if (pts.length === 1) {
            ctx.beginPath();
            ctx.arc(pts[0][0], pts[0][1], shape.width / 2, 0, Math.PI * 2);
            ctx.fill();
          } else if (pts.length > 1) {
            ctx.beginPath();
            ctx.moveTo(pts[0][0], pts[0][1]);
            for (let i = 1; i < pts.length - 1; i += 1) {
              const [cx, cy] = pts[i];
              const [nx, ny] = pts[i + 1];
              ctx.quadraticCurveTo(cx, cy, (cx + nx) / 2, (cy + ny) / 2);
            }
            const last = pts[pts.length - 1];
            ctx.lineTo(last[0], last[1]);
            ctx.stroke();
          }
          ctx.restore();
        } else if (shape.kind === 'circle' || shape.kind === 'ellipse') {
          const color = PALETTE[shape.color] ?? PALETTE.coral;
          ctx.save();
          ctx.globalAlpha = alpha * 0.95;
          ctx.strokeStyle = color;
          ctx.lineWidth = shape.width;
          ctx.beginPath();
          ctx.ellipse(shape.cx, shape.cy, shape.rx, shape.ry, shape.angle, 0, Math.PI * 2);
          ctx.stroke();
          ctx.restore();
        } else if (shape.kind === 'label') {
          const color = PALETTE[shape.color] ?? PALETTE.white;
          ctx.save();
          ctx.globalAlpha = alpha;
          const fontSize = 15;
          ctx.font = `600 ${fontSize}px ${FONT_STACK}`;
          ctx.textBaseline = 'middle';
          const textW = ctx.measureText(shape.text).width;
          const padX = 10;
          const padY = 6;
          const w = textW + padX * 2;
          const h = fontSize + padY * 2;
          const x = shape.x;
          const y = shape.y;
          if (shape.bg) {
            drawRoundedRect(ctx, x, y, w, h, 8);
            ctx.fillStyle = 'rgba(11, 18, 38, 0.86)';
            ctx.fill();
            ctx.strokeStyle = 'rgba(255, 255, 255, 0.18)';
            ctx.lineWidth = 1;
            ctx.stroke();
          }
          ctx.fillStyle = color;
          ctx.fillText(shape.text, x + padX, y + h / 2 + 0.5);
          ctx.restore();
        } else if (shape.kind === 'caption') {
          ctx.save();
          ctx.globalAlpha = alpha;
          const fontSize = 16;
          ctx.font = `500 ${fontSize}px ${FONT_STACK}`;
          ctx.textBaseline = 'middle';
          const maxW = Math.max(160, window.innerWidth - 80);
          const text = truncate(ctx, shape.text, maxW - 36);
          const textW = ctx.measureText(text).width;
          const w = textW + 36;
          const h = 38;
          const x = Math.round((window.innerWidth - w) / 2);
          const y = Math.round(window.innerHeight - 104);
          drawRoundedRect(ctx, x, y, w, h, 19);
          ctx.fillStyle = 'rgba(9, 15, 32, 0.86)';
          ctx.fill();
          ctx.strokeStyle = 'rgba(255, 255, 255, 0.16)';
          ctx.lineWidth = 1;
          ctx.stroke();
          ctx.fillStyle = '#edf2ff';
          ctx.fillText(text, x + 18, y + h / 2 + 0.5);
          ctx.restore();
        }
      }
      if (alive.length !== shapes.length) shapesRef.current = alive;

      // cursor + ripples
      const cursor = cursorRef.current;
      if (cursor.active) {
        const idle = now - cursor.touchedAt;
        const cursorAlpha = Math.max(0, Math.min(1, (CURSOR_IDLE_MS - idle) / 500));
        if (cursorAlpha > 0) {
          drawCursorGlyph(ctx, cursor.x, cursor.y, cursorAlpha, cursor.down);
        }
      }
      const nowRipples: Ripple[] = [];
      for (const ripple of cursor.ripples) {
        const t = (now - ripple.born) / RIPPLE_MS;
        if (t >= 1) continue;
        nowRipples.push(ripple);
        const color =
          ripple.kind === 'right' ? PALETTE.violet : ripple.kind === 'drag' ? PALETTE.sky : PALETTE.coral;
        const radius = 6 + t * 30;
        ctx.save();
        ctx.globalAlpha = (1 - t) * 0.9;
        ctx.strokeStyle = color;
        ctx.lineWidth = 2.4 - t * 1.4;
        ctx.beginPath();
        ctx.arc(ripple.x, ripple.y, radius, 0, Math.PI * 2);
        ctx.stroke();
        ctx.restore();
      }
      if (nowRipples.length !== cursor.ripples.length) cursor.ripples = nowRipples;
    };

    const needsMoreFrames = (now: number): boolean => {
      const shapes = shapesRef.current;
      if (shapes.length > 0) {
        if (shapes.some((s) => s.ttl > 0 && now - s.born >= s.ttl)) return true; // need a redraw to prune
        if (shapes.some((s) => s.ttl > 0 && now - s.born >= s.ttl - FADE_MS - 60)) return true;
      }
      const cursor = cursorRef.current;
      if (cursor.active && now - cursor.touchedAt < CURSOR_IDLE_MS + 200) return true;
      if (cursor.ripples.some((r) => now - r.born < RIPPLE_MS + 100)) return true;
      return false;
    };

    const loop = (): void => {
      rafRef.current = 0;
      const now = performance.now();
      draw(now);
      if (needsMoreFrames(now)) rafRef.current = requestAnimationFrame(loop);
    };

    const schedule = (): void => {
      if (rafRef.current === 0) rafRef.current = requestAnimationFrame(loop);
    };

    const applyOp = (raw: unknown): void => {
      if (!raw || typeof raw !== 'object') return;
      const op = raw as Record<string, unknown>;
      const kind = op.op;
      const now = performance.now();
      const ttl = ttlOf(op as { ttl?: number });

      if (kind === 'clear') {
        shapesRef.current = [];
        cursorRef.current.ripples = [];
        schedule();
        return;
      }
      if (kind === 'pen' || kind === 'marker') {
        const rawPoints = Array.isArray(op.points) ? op.points : [];
        const points: Array<[number, number]> = [];
        for (const p of rawPoints) {
          if (Array.isArray(p) && isNum(p[0]) && isNum(p[1])) points.push(toCss(p[0], p[1]));
        }
        if (points.length === 0) return;
        shapesRef.current.push({
          kind,
          points,
          color: (typeof op.color === 'string' && op.color in PALETTE ? op.color : 'coral') as OverlayColor,
          width: isNum(op.width) && op.width > 0 ? op.width : kind === 'marker' ? 20 : 4.5,
          ttl,
          born: now,
        });
        schedule();
        return;
      }
      if (kind === 'circle' || kind === 'ellipse') {
        if (!isNum(op.cx) || !isNum(op.cy)) return;
        const [cx, cy] = toCss(op.cx, op.cy);
        const dpr = window.devicePixelRatio || 1;
        const color = (typeof op.color === 'string' && op.color in PALETTE ? op.color : 'coral') as OverlayColor;
        const width = isNum(op.width) && op.width > 0 ? op.width : 4.5;
        if (kind === 'circle') {
          if (!isNum(op.r) || op.r <= 0) return;
          const r = op.r / dpr;
          shapesRef.current.push({ kind: 'circle', cx, cy, rx: r, ry: r, angle: 0, color, width, ttl, born: now });
        } else {
          if (!isNum(op.rx) || !isNum(op.ry) || op.rx <= 0 || op.ry <= 0) return;
          shapesRef.current.push({
            kind: 'ellipse',
            cx,
            cy,
            rx: op.rx / dpr,
            ry: op.ry / dpr,
            angle: isNum(op.angle) ? (op.angle * Math.PI) / 180 : 0,
            color,
            width,
            ttl,
            born: now,
          });
        }
        schedule();
        return;
      }
      if (kind === 'label') {
        if (!isNum(op.x) || !isNum(op.y) || typeof op.text !== 'string' || !op.text.trim()) return;
        const [x, y] = toCss(op.x, op.y);
        shapesRef.current.push({
          kind: 'label',
          x,
          y,
          text: op.text.slice(0, 200),
          color: (typeof op.color === 'string' && op.color in PALETTE ? op.color : 'white') as OverlayColor,
          bg: op.bg !== false,
          ttl,
          born: now,
        });
        schedule();
        return;
      }
      if (kind === 'caption') {
        if (typeof op.text !== 'string' || !op.text.trim()) return;
        // only keep the newest caption
        shapesRef.current = shapesRef.current.filter((s) => s.kind !== 'caption');
        shapesRef.current.push({ kind: 'caption', text: op.text.slice(0, 300), ttl, born: now });
        schedule();
        return;
      }
      if (kind === 'cursor') {
        if (!isNum(op.x) || !isNum(op.y)) return;
        const [x, y] = toCss(op.x, op.y);
        const cursor = cursorRef.current;
        const cursorKind: CursorKind =
          op.kind === 'click' || op.kind === 'double' || op.kind === 'right' || op.kind === 'drag'
            ? op.kind
            : 'move';
        cursor.x = x;
        cursor.y = y;
        cursor.kind = cursorKind;
        cursor.down = op.down === true || cursorKind === 'click' || cursorKind === 'double' || cursorKind === 'right';
        cursor.active = true;
        cursor.touchedAt = now;
        if (cursorKind !== 'move' && cursorKind !== 'drag') {
          cursor.ripples.push({ x, y, born: now, kind: cursorKind });
        } else if (cursorKind === 'drag') {
          cursor.ripples.push({ x, y, born: now, kind: 'drag' });
        }
        schedule();
      }
    };

    const unsubOp = api.onOverlay((op) => applyOp(op));
    const unsubSync = api.onOverlaySync((ops) => {
      shapesRef.current = [];
      cursorRef.current.ripples = [];
      for (const op of ops as OverlayOp[]) applyOp(op);
      schedule();
    });
    const unsubDisplay = api.onDisplay((display) => {
      displayRef.current = display;
      schedule();
    });

    window.addEventListener('resize', resize);
    resize();

    void api
      .bootstrap()
      .then((info) => {
        if (info.display) displayRef.current = info.display;
        resize();
        api.overlayReady();
      })
      .catch(() => {
        api.overlayReady();
      });

    return () => {
      unsubOp();
      unsubSync();
      unsubDisplay();
      window.removeEventListener('resize', resize);
      if (rafRef.current) cancelAnimationFrame(rafRef.current);
      rafRef.current = 0;
    };
  }, []);

  return (
    <div className="ov-root" aria-hidden="true">
      <canvas ref={canvasRef} className="ov-canvas" />
    </div>
  );
}
