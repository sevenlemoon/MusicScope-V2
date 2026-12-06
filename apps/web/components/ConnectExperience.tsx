"use client";

import Image from "next/image";
import { useEffect, useRef, useState } from "react";

import { StatusPill } from "@/components/StatusPill";
import { apiRequest } from "@/lib/api-client";
import type { components } from "@/lib/api-schema.generated";
import { useText } from "./LocaleProvider";

type Connection = components["schemas"]["ConnectionSummary"];
type Challenge = components["schemas"]["QrChallengeResponse"];
type ChallengeStatus = components["schemas"]["QrStatusResponse"];
type SyncResult = components["schemas"]["SyncResponse"];
type SyncState = components["schemas"]["SyncStateResponse"];

const stateCopy: Record<string, string> = {
  CREATING_QR: "Generating QR code",
  WAITING_SCAN: "Waiting for scan",
  WAITING_CONFIRM: "Scanned — confirm in NetEase Cloud Music",
  CONNECTED: "Connected",
  EXPIRED: "QR expired",
  FAILED: "Connection failed",
};

export function ConnectExperience() {
  const t = useText();
  const [status, setStatus] = useState("IDLE");
  const [challenge, setChallenge] = useState<Challenge | null>(null);
  const [connection, setConnection] = useState<Connection | null>(null);
  const [syncResult, setSyncResult] = useState<SyncResult | null>(null);
  const [syncState, setSyncState] = useState<SyncState | null>(null);
  const [operation, setOperation] = useState<"idle" | "syncing" | "disconnecting">("idle");
  const [error, setError] = useState<"load" | "sync" | "disconnect" | null>(null);
  const [progressUnavailable, setProgressUnavailable] = useState(false);
  const [loading, setLoading] = useState(true);
  const [revision, setRevision] = useState(0);
  const actionLock = useRef(false);
  const mounted = useRef(false);

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  useEffect(() => {
    let live = true;
    apiRequest<components["schemas"]["ConnectionList"]>("/api/v1/music-connections")
      .then((result) => {
        if (!live) return;
        const connected = (result.items ?? []).find((item) => item.status === "CONNECTED");
        setConnection(connected ?? null);
        setStatus(connected ? "CONNECTED" : "IDLE");
        setError(null);
      })
      .catch(() => { if (live) setError("load"); })
      .finally(() => { if (live) setLoading(false); });
    return () => { live = false; };
  }, [revision]);

  useEffect(() => {
    if (!challenge || !["WAITING_SCAN", "WAITING_CONFIRM"].includes(status)) return;
    let cancelled = false;
    let timer: number | undefined;
    const poll = async () => {
      try {
        const result = await apiRequest<ChallengeStatus>(
          `/api/v1/music-connections/netease/qr/${challenge.challenge_id}`,
        );
        if (cancelled) return;
        setStatus(result.status);
        if (result.connection) setConnection(result.connection);
        if (result.connection) window.dispatchEvent(new Event("musicscope:connection-changed"));
        if (["WAITING_SCAN", "WAITING_CONFIRM"].includes(result.status)) {
          timer = window.setTimeout(() => void poll(), 1800);
        }
      } catch {
        if (!cancelled) setStatus("FAILED");
      }
    };
    timer = window.setTimeout(() => void poll(), 1800);
    return () => {
      cancelled = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [challenge, status]);

  useEffect(() => {
    if (!connection || operation !== "syncing") return;
    let cancelled = false;
    let timer: number | undefined;
    const poll = async () => {
      try {
        const result = await apiRequest<SyncState>(
          `/api/v1/music-connections/${connection.id}/sync`,
        );
        if (!cancelled) { setSyncState(result); setProgressUnavailable(false); }
      } catch {
        if (!cancelled) setProgressUnavailable(true);
      } finally {
        if (!cancelled) timer = window.setTimeout(() => void poll(), 900);
      }
    };
    void poll();
    return () => {
      cancelled = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [connection, operation]);

  const createQr = async () => {
    if (loading || actionLock.current) return;
    actionLock.current = true;
    setStatus("CREATING_QR");
    setChallenge(null);
    setSyncResult(null);
    try {
      const result = await apiRequest<Challenge>("/api/v1/music-connections/netease/qr", {
        method: "POST",
      });
      if (!mounted.current) return;
      setChallenge(result);
      setStatus(result.status);
    } catch {
      if (mounted.current) setStatus("FAILED");
    } finally { actionLock.current = false; }
  };

  const synchronize = async () => {
    if (!connection || actionLock.current) return;
    actionLock.current = true;
    setOperation("syncing");
    setError(null);
    setSyncResult(null);
    setSyncState(null);
    setProgressUnavailable(false);
    try {
      const result = await apiRequest<SyncResult>(
        `/api/v1/music-connections/${connection.id}/sync`, { method: "POST" },
      );
      if (mounted.current) setSyncResult(result);
    } catch {
      if (mounted.current) setError("sync");
    } finally {
      actionLock.current = false;
      if (mounted.current) { setOperation("idle"); setProgressUnavailable(false); }
    }
  };

  const disconnect = async () => {
    if (!connection || actionLock.current) return;
    actionLock.current = true;
    setOperation("disconnecting");
    setError(null);
    try {
      await apiRequest(`/api/v1/music-connections/${connection.id}`, { method: "DELETE" });
      window.dispatchEvent(new Event("musicscope:connection-changed"));
      if (!mounted.current) return;
      setConnection(null);
      setChallenge(null);
      setSyncResult(null);
      setSyncState(null);
      setStatus("DISCONNECTED");
    } catch {
      if (mounted.current) setError("disconnect");
    } finally {
      actionLock.current = false;
      if (mounted.current) setOperation("idle");
    }
  };

  const tone = connection ? "ready" : status === "FAILED" ? "warning" : "neutral";
  return <section className={`connect-layout${connection ? " connect-layout-connected" : ""}`}>
    <article className="provider-card provider-card-live">
      <div className="provider-mark">N</div>
      <div className="provider-copy">
        <div><p className="eyebrow">{t("PRIMARY PROVIDER", "主要音乐来源")}</p><StatusPill tone={tone}>{loading ? t("Checking connection…", "正在读取连接…") : connection ? t("Connected", "已连接") : t(stateCopy[status] || "Not connected", STATE_ZH[status] || "未连接")}</StatusPill></div>
        <h2>{t("NetEase Cloud Music", "网易云音乐")}</h2>
        {connection ? <p>{t("Signed in as", "已登录：")} <strong>{connection.nickname || t("NetEase listener", "网易云音乐用户")}</strong>{t(". Your sign-in session is encrypted and saved on this computer.", "。登录信息加密保存在本机。")}</p> : <p>{t("Use the official NetEase Cloud Music mobile app to scan and confirm. MusicScope never asks for your password.", "请使用网易云音乐官方手机应用扫码并确认。MusicScope 不会索要你的密码。")}</p>}
        <div className="action-row">
          {!connection && <button className="button button-primary" onClick={() => void createQr()} disabled={loading || error === "load" || status === "CREATING_QR"} type="button">{challenge ? t("Refresh QR", "刷新二维码") : t("Generate QR", "生成二维码")}</button>}
          {connection && <button className="button button-primary" onClick={() => void synchronize()} disabled={operation !== "idle"} type="button">{operation === "syncing" ? t("Synchronizing…", "正在同步…") : t("Synchronize library", "同步资料库")}</button>}
          {connection && <button className="button button-quiet" onClick={() => void disconnect()} disabled={operation !== "idle"} type="button">{operation === "disconnecting" ? t("Disconnecting…", "正在断开…") : t("Disconnect", "断开连接")}</button>}
        </div>
        {operation === "syncing" && syncState && <p className="sync-result" role="status">{formatSyncProgress(syncState, t("en", "zh"))}</p>}
        {progressUnavailable && <p className="connection-feedback" role="status">{t("Progress updates are temporarily unavailable. Retrying automatically…", "暂时无法读取同步进度，正在自动重连…")}</p>}
        {syncResult && <p className="sync-result" role="status">{t(`Updated ${syncResult.tracks} tracks across ${syncResult.playlists} playlists.`, `已更新 ${syncResult.tracks} 首曲目、${syncResult.playlists} 个歌单。`)}{syncResult.partial_failures > 0 && <> {t("Some items could not be updated. Previous data was kept; sync again to retry.", "部分内容未能更新，已保留原有资料，可再次同步重试。")}</>}</p>}
        {error && <div className="connection-feedback" role="alert"><p>{error === "load" ? t("Could not read your connection. Check that local services are running and retry.", "无法读取账号连接，请确认本地服务已启动后重试。") : error === "sync" ? t("Sync could not finish. Check your network and try again; reconnect if your session has expired.", "同步未能完成，请检查网络后重试；如登录已过期，请断开后重新连接。") : t("Could not disconnect. Your connection has been kept; try again.", "断开失败，已保留当前连接，请重试。")}</p>{error === "load" && <button className="button button-quiet" type="button" disabled={loading} onClick={() => { setLoading(true); setRevision(value => value + 1); }}>{t("Retry", "重试")}</button>}</div>}
        {connection && <p className="connection-note">{t("Disconnecting removes your sign-in session. Previously synced library data stays on this computer.", "断开连接会移除登录信息，已同步的资料库仍保留在本机。")}</p>}
      </div>
      {challenge?.qr_image_data_url && !connection && <div className="qr-panel"><Image src={challenge.qr_image_data_url} width={220} height={220} unoptimized alt={t("NetEase Cloud Music login QR code", "网易云音乐登录二维码")} priority /><small>{t("Scan with the official app", "请使用官方应用扫码")}</small></div>}
    </article>
    {!connection && <aside className="connection-sequence">
      <p className="eyebrow">{t("SECURE FLOW", "安全连接流程")}</p>
      <ol>{[t("Generate a QR code", "生成二维码"), t("Scan in the official app", "在官方应用中扫码"), t("Confirm on your phone", "在手机上确认"), t("Synchronize read-only library data", "以只读方式同步资料库")].map((step, index) => <li key={step}><span>0{index + 1}</span><p>{step}</p></li>)}</ol>
      <p className="privacy-note">{t("Disconnect removes credential material but preserves your synced library.", "断开连接会移除凭证材料，但会保留已同步的资料库。")}</p>
    </aside>}
  </section>;
}

const STATE_ZH: Record<string, string> = { CREATING_QR: "正在生成二维码", WAITING_SCAN: "等待扫码", WAITING_CONFIRM: "已扫码，请在网易云音乐中确认", CONNECTED: "已连接", EXPIRED: "二维码已过期", FAILED: "连接失败" };

function formatSyncProgress(state: SyncState, locale: string) {
  const checkpoint = state.checkpoint ?? {};
  const stage = typeof checkpoint.stage === "string" ? checkpoint.stage : "starting";
  if (stage === "track_ids") {
    return locale === "zh" ? `歌单 ${checkpoint.playlists_processed ?? 0} / ${checkpoint.playlists_total ?? "?"} · 已找到 ${checkpoint.track_memberships_found ?? 0} 首歌曲` : `Playlists ${checkpoint.playlists_processed ?? 0} / ${checkpoint.playlists_total ?? "?"} · ${checkpoint.track_memberships_found ?? 0} playlist entries found`;
  }
  if (stage === "song_details") {
    return locale === "zh" ? `曲目 ${state.processed_items} / ${state.total_items ?? "?"} · 正在读取曲目信息` : `Tracks ${state.processed_items} / ${state.total_items ?? "?"} · reading track information`;
  }
  if (stage === "database_reconciliation") {
    return locale === "zh" ? `曲目 ${checkpoint.tracks_processed ?? 0} / ${checkpoint.tracks_total ?? "?"} · 正在更新本地资料库` : `Tracks ${checkpoint.tracks_processed ?? 0} / ${checkpoint.tracks_total ?? "?"} · updating your local library`;
  }
  return locale === "zh" ? "正在读取可访问的歌单…" : "Retrieving all accessible playlists…";
}

export function ConnectHeading() {
  const t = useText();
  return <header className="page-heading">
    <div>
      <p className="eyebrow">{t("CONNECTION / MUSIC SOURCE", "连接 / 音乐来源")}</p>
      <h1>{t("Connect your music", "连接你的音乐")}</h1>
      <p className="page-lede">{t("Connect an account to choose songs from your library. Local audio works without an account.", "连接账号后，可以从资料库选歌。导入本地音频无需登录。")}</p>
    </div>
  </header>;
}
