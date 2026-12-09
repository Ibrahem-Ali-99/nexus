/** Shown while a page's admin API reads are in flight (server components stream after this). */
export default function Loading() {
  return (
    <div role="status" aria-live="polite" className="py-10">
      <span className="sr-only">Loading</span>
      <div aria-hidden="true" className="space-y-4">
        <div className="h-7 w-56 animate-pulse rounded bg-rule motion-reduce:animate-none" />
        <div className="h-4 w-96 max-w-full animate-pulse rounded bg-rule motion-reduce:animate-none" />
        <div className="grid gap-4 lg:grid-cols-2">
          <div className="h-48 animate-pulse rounded-lg bg-rule motion-reduce:animate-none" />
          <div className="h-48 animate-pulse rounded-lg bg-rule motion-reduce:animate-none" />
        </div>
      </div>
    </div>
  );
}
