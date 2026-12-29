/**
 * @fileoverview Clean-room inline SVG icon glyphs matching `lucidia_manim_kit`'s
 * `SUPPORTED_LUCIDE_ICONS` set with zero external network fetches.
 */

import React from "react";

/** Allowed icon names synchronized with Python `SUPPORTED_LUCIDE_ICONS`. */
export type LucideIconName =
  | "alert"
  | "arrow_right"
  | "check"
  | "clock"
  | "code"
  | "cpu"
  | "database"
  | "layers";

/** Props accepted by `LucideGlyph`. */
export interface LucideGlyphProps {
  readonly name: LucideIconName;
  readonly color?: string;
  readonly size?: number;
  readonly strokeWidth?: number;
}

/**
 * Render an inline MIT-style Lucide vector glyph without external requests.
 */
export const LucideGlyph: React.FC<LucideGlyphProps> = ({
  name,
  color = "#38BDF8",
  size = 28,
  strokeWidth = 2.2,
}) => {
  // Fail loudly with an actionable diagnostic if a caller passes a JSX element instead of a string.
  if (typeof name !== "string") {
    throw new TypeError(
      `LucideGlyph prop "name" must be a LucideIconName string (e.g. "cpu"), ` +
        `received ${typeof name}; pass icon="cpu" instead of icon={<LucideGlyph ... />}.`,
    );
  }
  // Normalize kebab-case inputs to canonical snake_case glyph keys.
  const normalized = (typeof name === "string" ? name : "layers").trim().toLowerCase().replace(/-/g, "_");
  // Share uniform crisp round-cap stroke properties across all glyphs.
  const common = {
    stroke: color,
    strokeWidth,
    strokeLinecap: "round" as const,
    strokeLinejoin: "round" as const,
    fill: "none",
  };

  // Render strictly inline SVG primitives (zero image/font URLs).
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      role="img"
      aria-label={normalized}
      style={{ display: "block", flexShrink: 0 }}
    >
      {/* Warning triangle with exclamation mark */}
      {normalized === "alert" && (
        <>
          <polygon points="12,3 21,20 3,20" {...common} />
          <line x1="12" y1="9" x2="12" y2="14" {...common} />
          <circle cx="12" cy="17.2" r="0.8" fill={color} stroke="none" />
        </>
      )}
      {/* Directional arrow mirrored by FlowDiagram in RTL mode */}
      {normalized === "arrow_right" && (
        <>
          <line x1="4" y1="12" x2="20" y2="12" {...common} />
          <polyline points="13,6 20,12 13,18" {...common} />
        </>
      )}
      {normalized === "check" && (
        <polyline points="4,12.5 9.5,18 20,6.5" {...common} />
      )}
      {normalized === "clock" && (
        <>
          <circle cx="12" cy="12" r="9" {...common} />
          <polyline points="12,7 12,12 16,14.5" {...common} />
        </>
      )}
      {normalized === "code" && (
        <>
          <polyline points="8,7 3,12 8,17" {...common} />
          <polyline points="16,7 21,12 16,17" {...common} />
          <line x1="13.5" y1="5" x2="10.5" y2="19" {...common} />
        </>
      )}
      {/* Processor square with symmetrical pin leads */}
      {normalized === "cpu" && (
        <>
          <rect x="6" y="6" width="12" height="12" rx="2" {...common} />
          <rect x="9.5" y="9.5" width="5" height="5" {...common} />
          <line x1="9" y1="2" x2="9" y2="6" {...common} />
          <line x1="15" y1="2" x2="15" y2="6" {...common} />
          <line x1="9" y1="18" x2="9" y2="22" {...common} />
          <line x1="15" y1="18" x2="15" y2="22" {...common} />
          <line x1="2" y1="9" x2="6" y2="9" {...common} />
          <line x1="2" y1="15" x2="6" y2="15" {...common} />
          <line x1="18" y1="9" x2="22" y2="9" {...common} />
          <line x1="18" y1="15" x2="22" y2="15" {...common} />
        </>
      )}
      {normalized === "database" && (
        <>
          <ellipse cx="12" cy="6" rx="7.5" ry="2.8" {...common} />
          <path d="M4.5,6 L4.5,18 C4.5,19.6 7.8,20.8 12,20.8 C16.2,20.8 19.5,19.6 19.5,18 L19.5,6" {...common} />
          <path d="M4.5,12 C4.5,13.6 7.8,14.8 12,14.8 C16.2,14.8 19.5,13.6 19.5,12" {...common} />
        </>
      )}
      {normalized === "layers" && (
        <>
          <rect x="4" y="4" width="16" height="4.2" rx="1.2" {...common} />
          <rect x="4" y="9.9" width="16" height="4.2" rx="1.2" {...common} />
          <rect x="4" y="15.8" width="16" height="4.2" rx="1.2" {...common} />
        </>
      )}
    </svg>
  );
};
