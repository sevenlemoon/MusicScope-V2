import type { components } from "./api-schema.generated";

export type JobResponse = components["schemas"]["StudioJobResponse"];
export type StudioAsset = components["schemas"]["StudioAssetResponse"];
export type StudioArtifact = components["schemas"]["StudioArtifactResponse"];
export type StemType = StudioArtifact["stem_type"];
export type JobStatus = JobResponse["status"];
export type SourceTrack = Pick<components["schemas"]["TrackDetail"], "id" | "title" | "artists" | "album" | "artwork_url">;
export type StudioJob = Omit<JobResponse, "artifacts" | "source_track_ids"> & {
  artifacts: StudioArtifact[];
  source_track_ids: string[];
};
export type JobList = components["schemas"]["StudioJobListResponse"];

export function normalizeStudioJob(job: JobResponse): StudioJob {
  return { ...job, artifacts: job.artifacts ?? [], source_track_ids: job.source_track_ids ?? [] };
}
export function mixerSourcesKey(job: StudioJob) {
  return JSON.stringify(job.artifacts.map(({ id, stem_type, stream_url }) => ({ id, stem_type, stream_url }))
    .sort((a, b) => a.stem_type.localeCompare(b.stem_type)));
}
export function formatDuration(value: number) {
  if (!Number.isFinite(value)) return "0:00";
  return `${Math.floor(value / 60)}:${Math.floor(value % 60).toString().padStart(2, "0")}`;
}
