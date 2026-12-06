"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { apiRequest, apiUrl } from "@/lib/api-client";
import { playbackCoordinator, type PlaybackParticipant, type PlaybackRequest } from "@/lib/playback-ownership";
import { SPECTRUM_FFT_SIZE } from "@/lib/spectrum";
import { formatDuration, mixerSourcesKey, type SourceTrack, type StudioArtifact, type StudioJob, type StemType } from "@/lib/studio";
import { StudioSpectrum, type StudioAnalysis } from "./StudioSpectrum";
import { useLocale } from "./LocaleProvider";
import { Artwork } from "./Artwork";
import styles from "./StudioWorkbench.module.css";

type WaveformStem = { bucket_count: number; peaks: [number, number][] };
type BeatGrid = { bpm: number; beats_ms: number[]; source: "drums"; method: string };
type Waveform = { version: string; duration_ms: number; stems: Record<StemType, WaveformStem>; beat_grid?: BeatGrid | null };
const STEMS: StemType[] = ["VOCALS", "DRUMS", "BASS", "OTHER"];
const SIX_STEMS: StemType[] = ["VOCALS", "DRUMS", "BASS", "GUITAR", "PIANO", "OTHER"];
const LABELS: Record<StemType, string> = { VOCALS: "人声", DRUMS: "鼓组", BASS: "贝斯", GUITAR: "吉他", PIANO: "钢琴", OTHER: "其他乐器/声音" };
function useStudioText() {
  const { locale, provided } = useLocale();
  const zh = !provided || locale === "zh";
  return useCallback((english: string, chinese: string) => zh ? chinese : english, [zh]);
}

type MixerSession = {
  media: Map<StemType, HTMLAudioElement>;
  context: AudioContext | null;
  nodes: Map<StemType, GainNode>;
  sources: Map<StemType, MediaElementAudioSourceNode>;
  master: GainNode | null;
  analyser: AnalyserNode | null;
  analysisAttempted: boolean;
  participant: PlaybackParticipant;
  request: PlaybackRequest | null;
  starting: boolean;
  running: boolean;
  disposed: boolean;
};

// Each play promise is guarded separately: Promise.all can reject while another
// track is still starting. Native play/playing events also enforce ownership.
async function playMixerMedia(session: MixerSession, request: PlaybackRequest) {
  await Promise.all(Array.from(session.media.values(), async (audio) => {
    if (!session.participant.isCurrent(request)) return;
    try { await audio.play(); }
    finally { if (!session.participant.isOwner()) audio.pause(); }
  }));
}

export function StemMixer({ job, sourceTrack }: { job: StudioJob; sourceTrack?: SourceTrack | null }) {
  const t = useStudioText();
  const stems = job.model_name === "htdemucs_6s" ? SIX_STEMS : STEMS;
  const [waveform, setWaveform] = useState<Waveform | null>(null);
  const [playing, setPlaying] = useState(false);
  const [playbackError, setPlaybackError] = useState<"start" | "stream" | "buffer" | null>(null);
  const [starting, setStarting] = useState(false);
  const [position, setPosition] = useState(0);
  const [master, setMaster] = useState(0.85);
  const [speed, setSpeed] = useState(1);
  const [loopStart, setLoopStart] = useState<number | null>(null);
  const [loopEnd, setLoopEnd] = useState<number | null>(null);
  const [gains, setGains] = useState<Record<StemType, number>>({ VOCALS: 1, DRUMS: 1, BASS: 1, GUITAR: 1, PIANO: 1, OTHER: 1 });
  const [muted, setMuted] = useState<Set<StemType>>(new Set());
  const [soloed, setSoloed] = useState<Set<StemType>>(new Set());
  const [analysis, setAnalysis] = useState<StudioAnalysis>(null);
  const sessionRef = useRef<MixerSession | null>(null);
  const sourcesKey = mixerSourcesKey(job);
  const playbackSources = useMemo(() => JSON.parse(sourcesKey) as Pick<StudioArtifact, "id" | "stem_type" | "stream_url">[], [sourcesKey]);
  const duration = job.asset.duration_ms / 1000;
  const beatGrid = waveform?.beat_grid;

  useEffect(() => {
    if (!job.waveform_url) return;
    let live = true;
    const abort = new AbortController();
    apiRequest<Waveform>(job.waveform_url, { signal: abort.signal })
      .then((next) => { if (live) setWaveform(next); })
      .catch(() => { if (live) setWaveform(null); });
    return () => { live = false; abort.abort(); };
  }, [job.waveform_url]);

  useEffect(() => {
    const next = new Map<StemType, HTMLAudioElement>();
    const participant = playbackCoordinator.register("studio", () => {
      session.request = null;
      session.starting = false;
      session.running = false;
      next.forEach((audio) => audio.pause());
      if (!session.disposed) { setPlaying(false); setStarting(false); }
    });
    const session: MixerSession = { media: next, participant, context: null, nodes: new Map(), sources: new Map(), master: null, analyser: null, analysisAttempted: false, request: null, starting: false, running: false, disposed: false };
    const guard = (event: Event) => {
      if (!participant.isCurrent(session.request)) (event.currentTarget as HTMLAudioElement).pause();
    };
    const interrupted = (event: Event) => {
      if (session.disposed || !participant.isCurrent(session.request)) return;
      // Initial buffering is expected; after playback begins no voice may continue alone.
      if (event.type !== "error" && !session.running) return;
      // A stalled background download is harmless while enough audio is buffered.
      if (event.type === "stalled" && (event.currentTarget as HTMLAudioElement).readyState >= 3) return;
      const primary = next.get("VOCALS") || next.values().next().value;
      const at = primary?.currentTime ?? 0;
      participant.pause();
      setPosition(at);
      setPlaybackError(event.type === "error" ? "stream" : "buffer");
    };
    playbackSources.forEach((artifact) => {
      const audio = new Audio();
      audio.crossOrigin = "anonymous";
      audio.preload = "metadata";
      audio.src = apiUrl(artifact.stream_url);
      audio.addEventListener("play", guard);
      audio.addEventListener("playing", guard);
      for (const name of ["error", "waiting", "stalled"]) audio.addEventListener(name, interrupted);
      next.set(artifact.stem_type, audio);
    });
    sessionRef.current = session;
    return () => {
      session.disposed = true;
      participant.dispose();
      next.forEach((audio) => {
        audio.removeEventListener("play", guard);
        audio.removeEventListener("playing", guard);
        for (const name of ["error", "waiting", "stalled"]) audio.removeEventListener(name, interrupted);
        audio.removeAttribute("src"); audio.load();
      });
      session.sources.forEach((node) => node.disconnect());
      session.nodes.forEach((node) => node.disconnect());
      session.master?.disconnect();
      session.analyser?.disconnect();
      if (session.context && session.context.state !== "closed") void session.context.close().catch(() => {});
      session.sources.clear(); session.nodes.clear(); next.clear();
      session.context = null; session.master = null; session.analyser = null;
      if (sessionRef.current === session) sessionRef.current = null;
    };
  }, [playbackSources]);

  const ensureAudioGraph = useCallback(async (session: MixerSession) => {
    // Save each allocation immediately, including a partially built graph.
    const audioContext = session.context ?? (session.context = new AudioContext());
    const output = session.master ?? (session.master = audioContext.createGain());
    output.gain.value = master;
    session.media.forEach((audio, stem) => {
      let source = session.sources.get(stem);
      if (!source) { source = audioContext.createMediaElementSource(audio); session.sources.set(stem, source); }
      let gain = session.nodes.get(stem);
      if (!gain) { gain = audioContext.createGain(); session.nodes.set(stem, gain); }
      gain.gain.value = !muted.has(stem) && (soloed.size === 0 || soloed.has(stem)) ? gains[stem] : 0;
      // Reconnecting the same nodes is idempotent in Web Audio.
      source.connect(gain).connect(output);
    });
    if (!session.analysisAttempted) {
      session.analysisAttempted = true;
      try {
        const analyser = audioContext.createAnalyser();
        session.analyser = analyser;
        analyser.fftSize = SPECTRUM_FFT_SIZE;
        analyser.smoothingTimeConstant = 0; // One time-based visual smoother, not two cascaded smoothers.
        output.connect(analyser);
        analyser.connect(audioContext.destination); // The only audible route, after master gain.
        setAnalysis({ analyser, sampleRate: audioContext.sampleRate, isValid: () => !session.disposed });
      } catch {
        // Analysis is optional: detach any partially connected serial branch
        // before restoring the sole direct route to the destination.
        if (session.analyser) {
          try { output.disconnect(session.analyser); } catch { /* The branch may not have connected. */ }
          try { session.analyser.disconnect(); } catch { /* Already disconnected. */ }
        }
        session.analyser = null;
        setAnalysis("unavailable");
      }
    }
    if (!session.analyser) output.connect(audioContext.destination);
    await audioContext.resume();
  }, [master, gains, muted, soloed]);

  const startPlayback = useCallback(async (at: number) => {
    const session = sessionRef.current;
    if (!session) return;
    const { participant } = session;
    const request = participant.claim();
    if (!request) return;
    session.request = request;
    session.starting = true;
    setStarting(true);
    setPlaybackError(null);
    try {
      await ensureAudioGraph(session);
      if (!participant.isCurrent(request)) return;
      session.media.forEach((audio) => { if (audio.error) audio.load(); audio.currentTime = at; });
      setPosition(at);
      await playMixerMedia(session, request);
      if (!participant.isCurrent(request)) return;
      session.running = true;
      setPlaying(true);
    } catch {
      if (!participant.isCurrent(request)) return;
      participant.pause(request);
      setPlaybackError("start");
    } finally {
      if (participant.isCurrent(request)) { session.starting = false; setStarting(false); }
    }
  }, [ensureAudioGraph]);

  useEffect(() => { if (sessionRef.current?.master) sessionRef.current.master.gain.value = master; }, [master]);
  useEffect(() => { sessionRef.current?.media.forEach((audio) => { audio.playbackRate = speed; }); }, [speed, playbackSources]);
  useEffect(() => {
    const anySolo = soloed.size > 0;
    stems.forEach((stem) => {
      const audible = !muted.has(stem) && (!anySolo || soloed.has(stem));
      const node = sessionRef.current?.nodes.get(stem);
      if (node) node.gain.value = audible ? gains[stem] : 0;
    });
  }, [gains, muted, soloed, stems]);

  useEffect(() => {
    const session = sessionRef.current;
    if (!session) return;
    const primary = session.media.get("VOCALS") || session.media.values().next().value;
    if (!primary) return;
    const ended = () => {
      if (!session.running || session.starting || !session.participant.isCurrent(session.request) || primary.ended === false) return;
      if (loopStart !== null && loopEnd !== null) {
        void startPlayback(loopStart);
      } else {
        session.participant.pause();
        setPosition(duration);
      }
    };
    primary.addEventListener("ended", ended);
    return () => primary.removeEventListener("ended", ended);
  }, [playbackSources, duration, loopStart, loopEnd, startPlayback]);

  useEffect(() => {
    const timer = window.setInterval(() => {
      const session = sessionRef.current;
      if (!session || !session.running || !session.participant.isCurrent(session.request)) return;
      const primary = session.media.get("VOCALS") || session.media.values().next().value;
      if (!primary || primary.paused) return;
      if (loopStart !== null && loopEnd !== null && primary.currentTime >= loopEnd) {
        session.media.forEach((audio) => { audio.currentTime = loopStart; });
        setPosition(loopStart);
        return;
      }
      setPosition(primary.currentTime);
      session.media.forEach((audio) => { if (Math.abs(audio.currentTime - primary.currentTime) > 0.08) audio.currentTime = primary.currentTime; });
    }, 250);
    return () => window.clearInterval(timer);
  }, [loopStart, loopEnd]);

  const togglePlay = async () => {
    const session = sessionRef.current;
    if (!session) return;
    if (session.starting || session.running) {
      session.participant.pause();
      return;
    }
    await startPlayback(position >= duration ? (loopStart ?? 0) : position);
  };

  const seek = (value: number) => {
    const bounded = Math.min(duration, Math.max(0, value));
    sessionRef.current?.media.forEach((audio) => { audio.currentTime = bounded; });
    setPosition(bounded);
  };

  const title = sourceTrack?.title || job.asset.original_filename;
  const librarySource = job.source_track_ids.length > 0;

  return <section data-studio-mixer className={styles.workbench} aria-label={t("Studio mixer", "Studio 混音器")}>
    <div className={styles.stage}>
      <header className={styles.identity}>
        <Artwork key={sourceTrack?.artwork_url || "placeholder"} className={styles.cover} src={sourceTrack?.artwork_url} alt={t("Track artwork", "曲目封面")} sizes="(max-width: 600px) 84px, 128px" />
        <div className={styles.trackInfo}>
          <p className={styles.trackStatus}><span />{t("COMPLETE", "已完成")} · {stems.length} {t("STEMS", "音轨")}</p>
          <h2 title={title}>{title}</h2>
          {sourceTrack?.artists?.length ? <p className={styles.artists}>{sourceTrack.artists?.map((artist) => artist.name).join(" / ")}</p> : null}
          {sourceTrack?.album && <p className={styles.album}>{sourceTrack.album.name}</p>}
          <p className={styles.source}>{librarySource ? t("Library source", "资料库来源") : t("Local audio file", "本地音频文件")}</p>
        </div>
      </header>
      <StudioSpectrum source={analysis} playing={playing} />
    </div>

    <section className={styles.transport} aria-label={t("Playback controls", "主播放控制")}>
      <div className={styles.playControl}>
        <button data-studio-play type="button" className={styles.play} aria-busy={starting} aria-pressed={playing} aria-label={playing || starting ? t(`Pause ${stems.length} stems`, `暂停${stems.length === 4 ? "四" : "六"}个声部`) : t(`Play ${stems.length} stems`, `播放${stems.length === 4 ? "四" : "六"}个声部`)} onClick={() => void togglePlay()}>
          <svg viewBox="0 0 24 24" aria-hidden="true">{playing || starting ? <path d="M7 5h3v14H7zm7 0h3v14h-3z" /> : <path d="m8 4 12 8-12 8z" />}</svg>
        </button>
        <span className={styles.playState} role="status">{starting ? t("Starting… press to cancel", "正在启动…可再次点击取消") : playing ? t("Playing", "播放中") : t("Paused", "已暂停")}</span>
      </div>
      <div className={styles.timeline}>
        <span>{formatDuration(position)}</span>
        <div className={styles.timelineTrack}><BeatTicks grid={beatGrid} durationMs={job.asset.duration_ms} /><input data-studio-position aria-label={t("Playback position", "播放位置")} type="range" min={0} max={duration || 1} step={0.01} value={position} onChange={(event) => seek(Number(event.target.value))} /></div>
        <span>{formatDuration(duration)}</span>
      </div>
      <label className={styles.master}>{t("Master volume", "主音量")}<input aria-label={t("Master volume", "主音量")} type="range" min={0} max={1} step={0.01} value={master} onChange={(event) => setMaster(Number(event.target.value))} /><output>{Math.round(master * 100)}%</output></label>
    </section>
    {playbackError && <div className={styles.playbackError} role="alert"><p>{playbackError === "start" ? t("Playback could not start. Check your audio output and try again.", "播放未能启动，请检查音频输出后重试。") : playbackError === "buffer" ? t("A stem is buffering. All stems are paused at the same position; retry when the connection is ready.", "有声部正在缓冲，全部声部已暂停并保留位置。连接恢复后可重试。") : t("A stem could not be read. All stems are paused; check the local service and retry.", "有声部读取失败，全部声部已暂停。请检查本地服务后重试。")}</p><button type="button" className="button button-quiet" onClick={() => void startPlayback(position)}>{t("Retry playback", "重试播放")}</button></div>}

    <section className={styles.practice} aria-label={t("Practice controls", "练习控制")}>
      <div className={styles.practiceControls}>
        <label className={styles.speed}>{t("Playback speed", "播放速度")} <select aria-label={t("Playback speed", "播放速度")} value={speed} onChange={(event) => setSpeed(Number(event.target.value))}><option value="0.75">0.75×</option><option value="1">1×</option><option value="1.25">1.25×</option></select></label>
        <div className={styles.loop} role="group" aria-label={t("AB loop", "AB 循环")}>
          <button type="button" onClick={() => { setLoopStart(position); setLoopEnd(null); }}>{t("Set loop start", "设为循环起点")}</button>
          <button type="button" disabled={loopStart === null || position <= loopStart + 0.25} onClick={() => setLoopEnd(position)}>{t("Set loop end", "设为循环终点")}</button>
          <button type="button" disabled={loopStart === null} onClick={() => { setLoopStart(null); setLoopEnd(null); }}>{t("Clear loop", "清除循环")}</button>
        </div>
        <span className={styles.loopState} role="status">{loopStart === null ? t("No loop", "未设置循环") : loopEnd === null ? `A ${formatDuration(loopStart)} · ${t("Choose an end point", "待设置终点")}` : `${formatDuration(loopStart)} → ${formatDuration(loopEnd)}`}</span>
      </div>
      <div className={styles.beatSummary}><span>{t("BEAT GRID", "节拍刻度")}</span>{beatGrid ? <><strong>{beatGrid.bpm} BPM</strong><small>{t("Estimated from drums · beat positions are approximate, not a time signature.", "根据鼓组估算 · 节拍位置仅供参考，不代表拍号。")}</small></> : <small>{waveform?.beat_grid === null ? t("No steady beat detected in the drums.", "鼓组中未检测到稳定节拍。") : t("Beat analysis is unavailable for this project.", "此任务暂无节拍分析数据。")}</small>}</div>
    </section>

    <section className={styles.stems} aria-label={t("Stem workspace", "分轨工作区")}>
      <header className={styles.stemsHeading}><div><h3>{t("Stem mix", "分轨混音")}</h3><span>{stems.length} {t("stems", "音轨")} · FLAC</span></div><p>{t("Time waveforms · click to seek", "时间波形 · 点击定位")}</p></header>
      {stems.map((stem) => {
        const data = waveform?.stems[stem];
        const artifact = job.artifacts.find((item) => item.stem_type === stem);
        return <article className={`${styles.stem} ${muted.has(stem) || (soloed.size > 0 && !soloed.has(stem)) ? styles.muted : ""}`} data-stem={stem} key={stem}>
          <div className={styles.stemTitle}><span>{t(titleCase(stem), LABELS[stem])}</span><small>{t(LABELS[stem], titleCase(stem))}</small></div>
          <button className={styles.waveform} type="button" aria-label={t(`Seek in ${titleCase(stem)} waveform`, `在${LABELS[stem]}波形中定位`)} onKeyDown={(event) => { if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) { event.preventDefault(); seek(event.key === "Home" ? 0 : event.key === "End" ? duration : position + (event.key === "ArrowRight" ? 5 : -5)); } }} onClick={(event) => { if (event.detail === 0) { seek(position); return; } const box = event.currentTarget.getBoundingClientRect(); seek(((event.clientX - box.left) / box.width) * duration); }}><WaveformPath data={data} />{!data?.peaks.length && <span>{t("Waveform unavailable · seek still available", "波形暂不可用 · 仍可定位")}</span>}<i style={{ left: `${duration ? (position / duration) * 100 : 0}%` }} /></button>
          <label className={styles.gain}>{t("Gain", "增益")} <input aria-label={t(`${titleCase(stem)} gain`, `${LABELS[stem]}增益`)} type="range" min={0} max={1.5} step={0.01} value={gains[stem]} onChange={(event) => setGains((current) => ({ ...current, [stem]: Number(event.target.value) }))} /><output>{Math.round(gains[stem] * 100)}%</output></label>
          <button className={styles.mixToggle} type="button" aria-label={t(`Mute ${titleCase(stem)}`, `${LABELS[stem]}静音`)} title={t(`Mute ${titleCase(stem)}`, `${LABELS[stem]}静音`)} aria-pressed={muted.has(stem)} onClick={() => setMuted(toggleSet(muted, stem))}>M</button>
          <button className={styles.mixToggle} type="button" aria-label={t(`Solo ${titleCase(stem)}`, `${LABELS[stem]}独奏`)} title={t(`Solo ${titleCase(stem)}`, `${LABELS[stem]}独奏`)} aria-pressed={soloed.has(stem)} onClick={() => setSoloed(toggleSet(soloed, stem))}>S</button>
          {artifact && <a data-studio-export className={styles.download} href={apiUrl(`${artifact.stream_url}?download=true`)} aria-label={t(`Download original ${titleCase(stem)} FLAC`, `下载${LABELS[stem]}原始声部 FLAC`)}><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v12m-4-4 4 4 4-4M5 16v4h14v-4" /></svg><span>{t("FLAC", "原始 FLAC")}</span></a>}
        </article>;
      })}
    </section>
    <footer className={styles.footer}><p>{job.retain_files === false ? t("FLAC stems are temporary. Download any stems you want to keep before cleanup.", "FLAC 音轨为临时文件，请在清理前下载需要保留的音轨。") : t("FLAC stems are saved locally until you manually clean the task.", "FLAC 音轨已长期保存在本机，可通过清理任务释放空间。")}</p><span>{t("Downloads contain the original stems; playback adjustments are not applied.", "下载为原始声部，不包含音量、静音或变速等试听调整。")}</span></footer>
  </section>;
}

function BeatTicks({ grid, durationMs }: { grid?: BeatGrid | null; durationMs: number }) {
  const t = useStudioText();
  const path = useMemo(() => grid && durationMs > 0
    ? grid.beats_ms.filter((value) => Number.isFinite(value) && value >= 0 && value <= durationMs)
      .map((value) => `M${((value / durationMs) * 1000).toFixed(2)} 0V10`).join("")
    : "", [grid, durationMs]);
  return path ? <svg className={styles.beatTicks} viewBox="0 0 1000 10" preserveAspectRatio="none" aria-label={t("Estimated beat positions", "估算节拍位置")}><path d={path} /></svg> : null;
}

function WaveformPath({ data }: { data?: WaveformStem }) {
  const path = useMemo(() => {
    if (!data?.peaks.length) return "";
    return data.peaks.map(([minimum, maximum], index) => { const x = (index / Math.max(1, data.peaks.length - 1)) * 1000; return `M${x.toFixed(2)} ${(50 - maximum * 45).toFixed(2)}V${(50 - minimum * 45).toFixed(2)}`; }).join("");
  }, [data]);
  return <svg viewBox="0 0 1000 100" preserveAspectRatio="none" aria-hidden="true">{path ? <path d={path} /> : <line x1="0" y1="50" x2="1000" y2="50" />}</svg>;
}

function toggleSet<T>(source: Set<T>, value: T) { const next = new Set(source); if (next.has(value)) next.delete(value); else next.add(value); return next; }
function titleCase(value: string) { return value.charAt(0) + value.slice(1).toLowerCase(); }
