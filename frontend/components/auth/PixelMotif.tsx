import type { CSSProperties } from "react";

const PIXELS: CSSProperties[] = [
  { right: 0, top: 0, width: 28, height: 28 },
  { right: 56, top: 0, width: 56, height: 28 },
  { right: 28, top: 28, width: 28, height: 28 },
  { right: 112, top: 28, width: 28, height: 28 },
  { right: 0, top: 56, width: 56, height: 28 },
  { right: 84, top: 56, width: 28, height: 28 },
  { right: 28, top: 84, width: 28, height: 28 },
  { right: 0, top: 112, width: 28, height: 28 },
  { right: 56, top: 112, width: 28, height: 28 },
  { right: 0, top: 168, width: 28, height: 28 },
  { right: 28, bottom: 0, width: 28, height: 28 },
  { right: 0, bottom: 28, width: 56, height: 28 },
  { right: 84, bottom: 28, width: 28, height: 28 },
  { right: 28, bottom: 56, width: 28, height: 28 },
  { right: 0, bottom: 84, width: 56, height: 28 },
  { right: 56, bottom: 84, width: 28, height: 28 },
  { right: 0, bottom: 140, width: 28, height: 28 },
];

export function PixelMotif({ className = "" }: { className?: string }) {
  return (
    <div className={`pointer-events-none absolute inset-0 ${className}`} aria-hidden="true">
      {PIXELS.map((style, index) => (
        <span key={index} className="absolute bg-[#48A8D0]" style={style} />
      ))}
    </div>
  );
}
