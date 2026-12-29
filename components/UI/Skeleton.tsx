/**
 * Skeleton.tsx
 * The shape of what is coming, while it is on its way.
 *
 * Sits under the "Loading…" line a panel already shows, which stays: it is what
 * a screen reader hears, and these bars are hidden from it. The pulse stops for
 * anyone who asked for less motion.
 */
const BAR = "animate-pulse rounded bg-current opacity-[0.09] motion-reduce:animate-none";

/** Lines of text, uneven as text is. */
export function SkeletonLines({ lines = 4, className = "mt-3" }: { lines?: number; className?: string }) {
  const widths = [92, 78, 86, 64, 81, 70];
  return (
    <div aria-hidden className={`space-y-3 ${className}`}>
      {Array.from({ length: lines }, (_, i) => (
        <div key={i} className={`h-3 ${BAR}`} style={{ width: `${widths[i % widths.length]}%` }} />
      ))}
    </div>
  );
}

/** The row of figures at the top of a panel. */
export function SkeletonTiles({ tiles = 4 }: { tiles?: number }) {
  return (
    <div aria-hidden className="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-4">
      {Array.from({ length: tiles }, (_, i) => (
        <div key={i} className={`h-[84px] ${BAR}`} />
      ))}
    </div>
  );
}
