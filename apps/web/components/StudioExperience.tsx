"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { ChangeEvent, DragEvent, useCallback, useEffect, useRef, useState } from "react";

import { ApiRequestError, apiRequest } from "@/lib/api-client";
import { formatDuration, mixerSourcesKey, normalizeStudioJob, type SourceTrack, type StudioAsset, type StudioJob, type JobStatus, type JobResponse, type JobList } from "@/lib/studio";
import { StemMixer } from "./StudioMixer";
import { useLocale } from "./LocaleProvider";
import { Artwork } from "./Artwork";
import styles from "./StudioWorkbench.module.css";
import entry from "./StudioEntry.module.css";
export { StemMixer } from "./StudioMixer";

type SourceMode = "account" | "file";
const PAGE_SIZE = 20;
const ACTIVE = new Set<JobStatus>(["QUEUED", "PREPARING", "RUNNING"]);

function useStudioText() {
  const { locale, provided } = useLocale();
  const zh = !provided || locale === "zh";
  return useCallback((english: string, chinese: string) => zh ? chinese : english, [zh]);
}

export function StudioExperience({ initialJobId, sourceTrackId }: { initialJobId?: string; sourceTrackId?: string }) {
  const { locale, provided } = useLocale();
  const zh = !provided || locale === "zh";
  const t = useStudioText();
  const router = useRouter();
  const [jobs, setJobs] = useState<StudioJob[]>([]);
  const [job, setJob] = useState<StudioJob | null>(null);
  const [selected, setSelected] = useState<File | null>(null);
  const [retainFiles, setRetainFiles] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState<string | null>(null);
  const [sourceMode, setSourceMode] = useState<SourceMode>(sourceTrackId ? "account" : "file");
  const [sourceTrack, setSourceTrack] = useState<SourceTrack | null>(null);
  const [sourceTrackError, setSourceTrackError] = useState(false);
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [offset, setOffset] = useState(0);
  const [total, setTotal] = useState(0);
  const [revision, setRevision] = useState(0);
  const [loadedKey, setLoadedKey] = useState("");
  const [loadFailure, setLoadFailure] = useState<"missing" | "unavailable" | null>(null);
  const [pollFailed, setPollFailed] = useState(false);
  const loadKey = `${initialJobId ?? "list"}:${offset}:${revision}`;
  const currentLoaded = loadedKey === loadKey;
  const [error, setError] = useState<string | null>(null);
  const submitLock = useRef(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const viewSession = useRef<{ live: boolean } | null>(null);
  const effectiveTrackId = sourceTrackId || job?.source_track_ids?.[0];

  useEffect(() => {
    if (!effectiveTrackId || !/^[0-9a-f-]{36}$/i.test(effectiveTrackId)) return;
    let live = true;
    apiRequest<SourceTrack>(`/api/v1/tracks/${effectiveTrackId}`)
      .then((track) => { if (live) { setSourceTrack(track); setSourceTrackError(false); } })
      .catch(() => { if (live) { setSourceTrack(null); setSourceTrackError(true); } });
    return () => { live = false; };
  }, [effectiveTrackId]);

  useEffect(() => {
    const scope = { live: true };
    viewSession.current = scope;
    const request = initialJobId
      ? apiRequest<JobResponse>(`/api/v1/studio/jobs/${initialJobId}`).then((item) => {
        if (scope.live) { const next = normalizeStudioJob(item); setJob(next); setJobs([next]); }
      })
      : apiRequest<JobList>(`/api/v1/studio/jobs?limit=${PAGE_SIZE}&offset=${offset}`).then((page) => {
        if (scope.live) { setJobs((page.items ?? []).map(normalizeStudioJob)); setTotal(page.total ?? page.items?.length ?? 0); setJob(null); }
      });
    request.then(() => { if (scope.live) setLoadFailure(null); }).catch((reason: unknown) => {
      if (scope.live) setLoadFailure(initialJobId && reason instanceof ApiRequestError && reason.status === 404 ? "missing" : "unavailable");
    }).finally(() => { if (scope.live) { setLoading(false); setLoadedKey(loadKey); } });
    return () => { scope.live = false; };
  }, [initialJobId, offset, loadKey]);

  const pollJobId = job?.id;
  const pollStatus = job?.status;
  useEffect(() => {
    if (!pollJobId || !pollStatus || (initialJobId && pollJobId !== initialJobId) || !ACTIVE.has(pollStatus)) return;
    let live = true;
    let timer: number | undefined;
    const poll = async () => {
      try {
        const next = await apiRequest<JobResponse>(`/api/v1/studio/jobs/${pollJobId}`);
        if (live) { setJob(normalizeStudioJob(next)); setPollFailed(false); }
      } catch { if (live) setPollFailed(true); }
      finally { if (live) timer = window.setTimeout(() => void poll(), 1500); }
    };
    timer = window.setTimeout(() => void poll(), 1500);
    return () => { live = false; window.clearTimeout(timer); };
  }, [pollJobId, pollStatus, initialJobId]);

  const choose = (file?: File) => {
    if (!file) return;
    setSelected(file);
    setError(null);
  };

  const submitFile = async () => {
    if (submitLock.current) return;
    if (!selected) { inputRef.current?.click(); return; }
    submitLock.current = true;
    const scope = viewSession.current;
    setBusy(true);
    setError(null);
    try {
      const form = new FormData();
      form.append("file", selected);
      const asset = await apiRequest<StudioAsset>(`/api/v1/studio/assets?retain_files=${retainFiles}`, { method: "POST", body: form });
      if (!scope?.live) return;
      const next = await apiRequest<JobResponse>(`/api/v1/studio/assets/${asset.id}/jobs?model=htdemucs_6s&retain_files=${retainFiles}`, { method: "POST" });
      if (!scope?.live) return;
      setJob(normalizeStudioJob(next));
      router.push(`/studio/jobs/${next.id}`);
    } catch (reason) {
      if (scope?.live) setError(reason instanceof ApiRequestError ? reason.message : t("Upload or job creation failed.", "上传或创建任务失败。"));
    } finally {
      submitLock.current = false;
      if (scope?.live) setBusy(false);
    }
  };

  const submitAccount = async () => {
    if (!sourceTrack || submitLock.current) return;
    submitLock.current = true;
    const scope = viewSession.current;
    setBusy(true);
    setError(null);
    try {
      const next = await apiRequest<JobResponse>(`/api/v1/studio/tracks/${sourceTrack.id}/jobs?model=htdemucs_6s&retain_files=${retainFiles}`, { method: "POST" });
      if (!scope?.live) return;
      setJob(normalizeStudioJob(next));
      router.push(`/studio/jobs/${next.id}?track=${sourceTrack.id}`);
    } catch (reason) {
      if (scope?.live) setError(reason instanceof ApiRequestError ? reason.message : t("This account song could not be separated. Check playback availability and try again.", "这首账号歌曲暂时无法分轨，请确认当前账号可以播放后重试。"));
    } finally {
      submitLock.current = false;
      if (scope?.live) setBusy(false);
    }
  };

  const updateJob = async (action: "cancel" | "retry") => {
    if (!job || submitLock.current) return;
    const scope = viewSession.current;
    submitLock.current = true; setBusy(true); setError(null);
    try {
      const next = await apiRequest<JobResponse>(`/api/v1/studio/jobs/${job.id}/${action}`, { method: "POST" });
      if (scope?.live) setJob(normalizeStudioJob(next));
    } catch (reason) {
      if (scope?.live) setError(reason instanceof ApiRequestError ? reason.message : t("The job could not be updated. Try again.", "任务操作失败，请重试。"));
    } finally {
      submitLock.current = false;
      if (scope?.live) setBusy(false);
    }
  };

  const result = currentLoaded && !loadFailure && job?.status === "SUCCEEDED" && (!initialJobId || job.id === initialJobId);
  const resultTrack = sourceTrack && job?.source_track_ids.includes(sourceTrack.id) ? sourceTrack : null;

  const removeJob = async () => {
    if (!job || submitLock.current) return;
    const scope = viewSession.current;
    submitLock.current = true; setBusy(true); setError(null);
    try {
      await apiRequest<void>(`/api/v1/studio/jobs/${job.id}`, { method: "DELETE" });
      if (scope?.live) {
        setJob(null); setConfirmDelete(null);
        setJobs((items) => items.filter((item) => item.id !== job.id));
        router.push("/studio");
      }
    } catch (reason) {
      if (scope?.live) setError(reason instanceof ApiRequestError ? reason.message : t("Cleanup failed. Try again.", "清理失败，请重试。"));
    } finally {
      submitLock.current = false;
      if (scope?.live) setBusy(false);
    }
  };

  return <div className={`studio-page ${result ? styles.resultPage : ""}`}>
    {result ? <header className={styles.pageHeading}><div><span>STUDIO</span><h1>{t("Stem workbench", "分轨工作台")}</h1></div><Link href="/studio">{t("New project", "新建任务")} <span aria-hidden="true">↗</span></Link></header> : <header className={entry.heading}><p className="eyebrow">STEM STUDIO</p><h1>{initialJobId ? t("Stem separation", "音轨分离") : t("Make room for every part.", "听见每一个声部。")}</h1><p>{t("Vocals, drums, bass, guitar, piano and other sounds · Six stems", "人声、鼓组、贝斯、吉他、钢琴与其他声音 · 六轨分离")}</p></header>}
    {!result && initialJobId && sourceTrack && <div className={entry.selectedTrack}><Artwork src={sourceTrack.artwork_url} alt="" sizes="64px" /><div><h2>{sourceTrack.title}</h2><p>{sourceTrack.artists?.map((artist) => artist.name).join(" / ")}</p></div></div>}
    {!initialJobId && <section className={entry.importArea} onDragOver={(event) => event.preventDefault()} onDrop={(event: DragEvent) => { event.preventDefault(); if (!busy) { setSourceMode("file"); choose(event.dataTransfer.files[0]); } }}>
      {sourceMode === "account" && sourceTrack ? <div className={entry.selectedTrack}><Artwork src={sourceTrack.artwork_url} alt="" sizes="64px" /><div><h2>{sourceTrack.title}</h2><p>{sourceTrack.artists?.map((artist) => artist.name).join(" / ")}</p></div></div> : <div className={entry.fileInfo}><span className={entry.importIcon} aria-hidden="true">↥</span><h2>{selected?.name || t("Import a local audio file", "导入本地音频")}</h2><p>{selected ? formatBytes(selected.size) : t("Drop audio here, or choose a file", "拖放音频到这里，或选择文件")}</p></div>}
      <input className="sr-only" ref={inputRef} aria-label={zh ? "选择本地音频文件" : "Choose a local audio file"} type="file" disabled={busy} accept=".mp3,.wav,.flac,.m4a,.aac,audio/*" onChange={(event: ChangeEvent<HTMLInputElement>) => { setSourceMode("file"); choose(event.target.files?.[0]); }} />
      <div className={entry.retention}>
        <label><input type="checkbox" checked={retainFiles} disabled={busy} onChange={(event) => setRetainFiles(event.target.checked)} aria-describedby="studio-retention-hint" />{t("Keep source audio and stems long term", "长期保留本次原始音频和分轨结果")}</label>
        <p id="studio-retention-hint">{retainFiles ? t("Keep the imported copy, FLAC stems and waveforms until you manually delete the task.", "保留导入副本、FLAC 音轨和波形，直到你手动清理任务。") : t("Temporary files are cleaned 24 hours after the task ends, while the service is running or on its next start. You can also clean them manually. Downloads and your original file are kept.", "任务结束 24 小时后自动清理临时文件；后台停止时顺延到下次启动。也可提前手动清理。手动下载的文件和电脑中的原文件不受影响。")}</p>
      </div>
      <div className={entry.actions}><button className="button button-quiet" type="button" disabled={busy} onClick={() => { if (sourceMode === "account") setSourceMode("file"); inputRef.current?.click(); }}>{selected ? t("Replace file", "替换文件") : sourceMode === "account" ? t("Import a local file", "独立导入文件") : t("Choose audio", "选择音频")}</button><Link className="text-link" href="/library">{t("Choose from library", "从资料库选歌")} ↗</Link>
      {(sourceMode === "file" && selected || sourceMode === "account" && sourceTrack) && <button className="button button-primary" type="button" disabled={busy} onClick={() => void (sourceMode === "account" ? submitAccount() : submitFile())}>{busy ? t("Creating separation…", "正在创建分轨…") : sourceMode === "account" ? t("Separate this song into six stems", "直接分离这首歌（六轨）") : t("Start six-stem separation", "开始六轨分离")}</button>}</div>
      <p className={entry.hint}>{t("MP3, WAV, FLAC, M4A/AAC · Up to 200 MiB / 15 min", "MP3、WAV、FLAC、M4A/AAC · 最大 200 MiB / 15 分钟")}</p>
      {sourceTrackError && <p className="studio-error" role="alert">{t("The selected track could not be loaded. Choose it again from your library.", "所选歌曲无法读取，请返回资料库重新选择。")}</p>}
    </section>}
    {error && <p className="studio-error" role="alert">{error}</p>}
    {pollFailed && job && <p className="studio-error" role="status">{t("Status updates are temporarily unavailable. Retrying automatically…", "暂时无法更新处理状态，正在自动重试…")}</p>}
    {loading || !currentLoaded ? <div className="studio-loading" role="status">{t("Loading Studio…", "正在读取 Studio…")}</div> : loadFailure === "unavailable" ? <div className={entry.loadError} role="alert"><p>{t("Studio is temporarily unavailable. Check the local service and retry.", "Studio 暂时无法读取，请检查本地服务后重试。")}</p><button className="button button-quiet" type="button" onClick={() => setRevision((value) => value + 1)}>{t("Retry loading", "重新读取")}</button></div> : loadFailure === "missing" ? <div className="studio-empty"><h2>{t("This job was not found", "没有找到这个任务")}</h2><Link className="button button-quiet" href="/studio">{t("Back to Studio", "返回 Studio")}</Link></div> : job && (!initialJobId || job.id === initialJobId) ? <JobPanel job={job} sourceTrack={resultTrack} actionPending={busy} onCancel={() => void updateJob("cancel")} onRetry={() => void updateJob("retry")} /> : initialJobId ? <div className="studio-empty"><h2>{t("This job was not found", "没有找到这个任务")}</h2><Link className="button button-quiet" href="/studio">{t("Back to Studio", "返回 Studio")}</Link></div> : <StudioHistory jobs={jobs} offset={offset} total={total} onPage={setOffset} />}
    {job && !loadFailure && currentLoaded && (!initialJobId || job.id === initialJobId) && <section className={entry.storageNotice} aria-label={t("Task storage", "任务文件保存")}>
      <p>{job.retain_files !== false ? t("Saved: source audio and stems stay until you manually clean this task.", "长期保留：导入的音频副本和分轨结果会一直保存，直到手动清理。") : job.expires_at ? t(`Temporary: automatic cleanup after ${new Date(job.expires_at).toLocaleString("en-US")}, while the service is running.`, `临时保存：将在 ${new Date(job.expires_at).toLocaleString("zh-CN")} 后由后台自动清理。`) : t("Temporary: automatic cleanup 24 hours after the task ends.", "临时保存：任务结束 24 小时后自动清理。")}</p>
      {!ACTIVE.has(job.status) && <details><summary>{t("Manage task files", "管理任务文件")}</summary>{(confirmDelete === job.id ? <div className={entry.actions}>
        <p>{t("Remove this task and its audio files? Shared source audio and manually downloaded files are kept.", "清理本任务及其音频文件？其他任务仍在使用的原始音频和手动下载的文件会保留。")}</p>
        <button type="button" className="button button-quiet" disabled={busy} onClick={() => setConfirmDelete(null)}>{t("Keep task", "暂不清理")}</button>
        <button type="button" className="button button-primary" disabled={busy} onClick={() => void removeJob()}>{t("Confirm cleanup", "确认清理")}</button>
      </div> : <button type="button" className="button button-quiet" disabled={busy} onClick={() => setConfirmDelete(job.id)}>{t("Clean task files now", "立即清理任务文件")}</button>)}</details>}
    </section>}
  </div>;
}

function StudioHistory({ jobs, offset, total, onPage }: { jobs: StudioJob[]; offset: number; total: number; onPage: (offset: number) => void }) {
  const t = useStudioText();
  if (!jobs.length && offset === 0) return null;
  return <section className={entry.recent} aria-label={t("Task history", "历史任务")}>
    <div className={entry.historyHeading}><h2>{t("Your tasks", "我的任务")}</h2><span>{total} {t("tasks", "个任务")}</span></div>
    {jobs.map((item) => <Link key={item.id} href={`/studio/jobs/${item.id}`}><strong>{item.asset.original_filename}</strong><span>{item.model_name === "htdemucs_6s" ? t("Six stems", "六轨") : t("Four stems", "四轨")} · {stageLabel(item.status === "SUCCEEDED" ? "COMPLETE" : item.stage, t("en", "zh"), item.model_name === "htdemucs_6s" ? 6 : 4)}</span></Link>)}
    {total > PAGE_SIZE || offset > 0 ? <nav className="pagination-controls" aria-label={t("Task pages", "任务分页")}>
      <button type="button" className="button button-quiet" disabled={offset === 0} onClick={() => onPage(Math.max(0, offset - PAGE_SIZE))}>{t("Previous", "上一页")}</button>
      <span>{jobs.length ? offset + 1 : 0}–{offset + jobs.length} / {total}</span>
      <button type="button" className="button button-quiet" disabled={offset + jobs.length >= total} onClick={() => onPage(offset + PAGE_SIZE)}>{t("Next", "下一页")}</button>
    </nav> : null}
  </section>;
}

function JobPanel({ job, sourceTrack, onCancel, onRetry, actionPending }: { job: StudioJob; sourceTrack: SourceTrack | null; actionPending: boolean; onCancel: () => void; onRetry: () => void }) {
  const t = useStudioText();
  if (job.status === "SUCCEEDED") return <StemMixer key={JSON.stringify([job.id, job.model_name, job.asset.id, job.asset.duration_ms, mixerSourcesKey(job)])} job={job} sourceTrack={sourceTrack} />;
  const stage = stageLabel(job.stage, t("en", "zh"), job.model_name === "htdemucs_6s" ? 6 : 4);
  return <section className={`studio-job studio-job-${job.status.toLowerCase()}`} aria-live="polite">
    <div><p className="eyebrow">JOB / {job.status}</p><h2>{job.asset.original_filename}</h2><p>{job.status === "FAILED" || job.status === "CANCELLED" ? job.safe_error_message : stage}</p></div>
    <div className="studio-stage"><span>{job.status}</span><strong>{stage}</strong><small>{t("Attempt", "尝试")} {job.attempt_count} · {formatDuration(job.asset.duration_ms / 1000)}</small></div>
    {job.cancellable && <button className="button button-quiet" type="button" disabled={actionPending} onClick={onCancel}>{t("Cancel job", "取消任务")}</button>}
    {job.retryable && <button className="button button-primary" type="button" disabled={actionPending} onClick={onRetry}>{t("Retry job", "重试任务")}</button>}
    <p className="studio-first-run">{t("The first run may download the separation model. You can leave this page while processing continues.", "首次处理可能需要下载分离模型。处理期间可以离开此页，稍后从任务列表返回。")}</p>
  </section>;
}

function formatBytes(value: number) { return `${(value / 1024 / 1024).toFixed(value > 10 * 1024 * 1024 ? 1 : 2)} MiB`; }
function stageLabel(stage: string, locale: string, count: number) { const zh = ({ FAILED: "处理失败", CANCELLED: "已取消", QUEUED: "等待处理", PROBING: "验证音频", TRANSCODING: "准备音频", LOADING_MODEL: "准备分离模型", SEPARATING: `正在分离${count === 4 ? "四" : "六"}个声部`, VALIDATING: "验证音轨", GENERATING_WAVEFORM: "生成波形", FINALIZING: "保存结果", COMPLETE: "处理完成" } as Record<string, string>)[stage]; const en = ({ FAILED: "Failed", CANCELLED: "Cancelled", QUEUED: "Waiting", PROBING: "Validating audio", TRANSCODING: "Preparing audio", LOADING_MODEL: "Preparing separation model", SEPARATING: `Separating ${count} stems`, VALIDATING: "Validating stems", GENERATING_WAVEFORM: "Generating waveform", FINALIZING: "Saving result", COMPLETE: "Complete" } as Record<string, string>)[stage]; return (locale === "zh" ? zh : en) || stage.replaceAll("_", " "); }
