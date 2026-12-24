/** What a dash is, beside the picture. */
export function FlowKey() {
  return (
    <span aria-hidden className="ml-auto flex items-center gap-4 text-text-secondary">
      <span className="flex items-center gap-1.5">
        <i className="h-1 w-4 bg-series-ice" />
        One event (longer when it stands for many)
      </span>
      <span className="flex items-center gap-1.5">
        <i className="h-1 w-1.5 bg-warn" />
        <i className="-ml-0.5 h-1 w-1.5 bg-warn" />
        Failed or denied
      </span>
    </span>
  );
}
