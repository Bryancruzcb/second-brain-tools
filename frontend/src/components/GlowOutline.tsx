"use client";

import {
  useEffect,
  useRef,
  useState,
  type CSSProperties,
  type MouseEvent,
  type ReactNode,
} from "react";

type Props = {
  children: ReactNode;
  className?: string;
  /** Temporary animated outline (~1 lap after nav click) */
  glow?: boolean;
  /** Border radius matched to the framed element */
  radius?: number;
  /** Compact variant for nav text links */
  compact?: boolean;
  style?: CSSProperties;
  id?: string;
};

/** Compact click pulse matches --glow-speed on .glow-compact. */
const COMPACT_PULSE_MS = 1100;

/**
 * SVG stroke-dash outline glow.
 * Nav: hover while the pointer is over; one circuit on click.
 * Panels: brief pulse via glow/is-glowing.
 */
export function GlowOutline({
  children,
  className = "",
  glow = false,
  radius = 18,
  compact = false,
  style,
  id,
}: Props) {
  const blurRef = useRef<SVGRectElement>(null);
  const lineRef = useRef<SVGRectElement>(null);
  const [pulse, setPulse] = useState(false);
  const [hovering, setHovering] = useState(false);

  useEffect(() => {
    const rx = String(Math.max(0, radius));
    for (const el of [blurRef.current, lineRef.current]) {
      if (!el) continue;
      el.setAttribute("rx", rx);
      el.setAttribute("ry", rx);
    }
  }, [radius]);

  useEffect(() => {
    if (!pulse) return;
    const timer = window.setTimeout(() => setPulse(false), COMPACT_PULSE_MS);
    return () => window.clearTimeout(timer);
  }, [pulse]);

  const onClickCapture = compact
    ? (e: MouseEvent<HTMLDivElement>) => {
        setPulse(true);
        const t = e.target;
        if (t instanceof HTMLElement) t.blur();
      }
    : undefined;

  const shining = glow || pulse;

  return (
    <div
      id={id}
      className={`glow ${compact ? "glow-compact" : "glow-panel"} ${shining ? "is-glowing" : ""} ${hovering ? "is-hovering" : ""} ${className}`}
      style={style}
      data-glow={shining || undefined}
      onMouseEnter={compact ? () => setHovering(true) : undefined}
      onMouseLeave={compact ? () => setHovering(false) : undefined}
      onClickCapture={onClickCapture}
    >
      {children}
      <svg
        className="glow-container"
        aria-hidden
        preserveAspectRatio="none"
      >
        <rect
          ref={blurRef}
          x="0"
          y="0"
          width="100%"
          height="100%"
          pathLength={100}
          strokeLinecap="round"
          className="glow-blur"
          rx={radius}
          ry={radius}
        />
        <rect
          ref={lineRef}
          x="0"
          y="0"
          width="100%"
          height="100%"
          pathLength={100}
          strokeLinecap="round"
          className="glow-line"
          rx={radius}
          ry={radius}
        />
      </svg>
    </div>
  );
}
