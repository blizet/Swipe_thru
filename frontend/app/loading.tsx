export default function Loading() {
  return (
    <div className="flex min-h-0 flex-1 items-center justify-center bg-[var(--bg)]" role="status">
      <span className="text-sm text-muted-foreground">Loading page…</span>
    </div>
  );
}
