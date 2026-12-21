export function ArtifactSkeleton({ label = 'Loading artifact' }: { label?: string }) {
  return <div className="trk-artifact-loading lt-skeleton" role="status" aria-label={label} />
}
