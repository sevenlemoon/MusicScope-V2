import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { createRequire } from "node:module";

import { StudioExperience } from "./StudioExperience";

const { studioReady } = createRequire(`${process.cwd()}/package.json`)("../desktop/studio-smoke.cjs") as {
  studioReady: (document: Document, hasJob: boolean) => boolean;
};

const pushMock = jest.fn();
jest.mock("next/navigation", () => ({ useRouter: () => ({ push: pushMock }) }));

const asset = {
  id: "asset-1", original_filename: "owned-track.wav", size_bytes: 4096,
  duration_ms: 180000, media_type: "audio/wav", reused: false,
};

function job(status: string, overrides: Record<string, unknown> = {}) {
  return {
    id: "job-1", status, stage: status === "SUCCEEDED" ? "COMPLETE" : status,
    model_name: "htdemucs", model_version: "htdemucs-demucs-4.1.0", demucs_version: "4.1.0",
    device: "mps", attempt_count: 1, safe_error_code: null, safe_error_message: null,
    asset, artifacts: [], source_track_ids: [], waveform_url: null, cancellable: ["QUEUED", "PREPARING", "RUNNING"].includes(status),
    retryable: ["FAILED", "CANCELLED"].includes(status), reused: false,
    created_at: "2026-09-22T00:00:00Z", completed_at: null, ...overrides,
  };
}

function response(payload: object, status = 200) {
  return Promise.resolve({ ok: status < 400, status, json: async () => payload });
}

const peaks = Object.fromEntries(["VOCALS", "DRUMS", "BASS", "OTHER"].map((stem) => [
  stem, { bucket_count: 2, peaks: [[-0.4, 0.5], [-0.2, 0.3]] },
]));

class Gain {
  gain = { value: 1 };
  connections = new Set<Gain>();
  connect(target: Gain) { this.connections.add(target); return target; }
  disconnect() {}
}

class AudioContextMock {
  static instance: AudioContextMock;
  bindings = new Map<HTMLAudioElement, Gain>();
  constructor() { AudioContextMock.instance = this; }
  destination = new Gain();
  createGain() { return new Gain(); }
  createMediaElementSource(audio: HTMLAudioElement) { const node = new Gain(); this.bindings.set(audio, node); return node; }
  async resume() {}
  async close() {}
}

describe("StudioExperience", () => {
  beforeEach(() => {
    pushMock.mockReset();
    global.AudioContext = AudioContextMock as unknown as typeof AudioContext;
  });

  afterEach(() => jest.restoreAllMocks());

  test("pages through the full task history and returns to the first page", async () => {
    const history = Array.from({ length: 27 }, (_, index) => job("SUCCEEDED", {
      id: `history-${index}`, asset: { ...asset, original_filename: `song-${index}.wav` },
    }));
    global.fetch = jest.fn((input) => {
      const url = new URL(String(input));
      const offset = Number(url.searchParams.get("offset"));
      expect(url.searchParams.get("limit")).toBe("20");
      return response({ items: history.slice(offset, offset + 20), total: 27, offset, limit: 20 }) as never;
    });
    render(<StudioExperience />);
    expect(await screen.findByText("song-19.wav")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "上一页" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    expect(await screen.findByText("song-26.wav")).toBeInTheDocument();
    expect(screen.queryByText("song-0.wav")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "下一页" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "上一页" }));
    expect(await screen.findByText("song-0.wav")).toBeInTheDocument();
  });

  test("a failed load can recover without being mistaken for a missing job", async () => {
    global.fetch = jest.fn()
      .mockRejectedValueOnce(new TypeError("offline"))
      .mockImplementation(() => response(job("SUCCEEDED")));
    render(<StudioExperience initialJobId="job-1" />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Studio 暂时无法读取");
    expect(screen.queryByText("没有找到这个任务")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "重新读取" }));
    expect(await screen.findByRole("button", { name: "播放四个声部" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  test("a missing job offers a return path instead of a service retry", async () => {
    global.fetch = jest.fn(() => response({ detail: "Not found" }, 404) as never);
    render(<StudioExperience initialJobId="missing" />);
    expect(await screen.findByText("没有找到这个任务")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "返回 Studio" })).toHaveAttribute("href", "/studio");
    expect(screen.queryByRole("button", { name: "重新读取" })).not.toBeInTheDocument();
  });

  test.each(["error", "waiting", "stalled"])("%s pauses every stem and retry resumes from the saved position", async (eventName) => {
    const media: HTMLAudioElement[] = [];
    const OriginalAudio = global.Audio;
    jest.spyOn(global, "Audio").mockImplementation(() => {
      const audio = new OriginalAudio();
      media.push(audio);
      return audio;
    });
    global.fetch = jest.fn(() => response(job("SUCCEEDED", {
      artifacts: ["VOCALS", "DRUMS", "BASS", "OTHER"].map((stem) => ({
        id: stem, stem_type: stem, stream_url: `/stream/${stem}`, duration_ms: 180000,
      })),
    })) as never);
    render(<StudioExperience initialJobId="job-1" />);
    fireEvent.click(await screen.findByRole("button", { name: "播放四个声部" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "暂停四个声部" })).toHaveAttribute("aria-pressed", "true"));
    act(() => {
      media.forEach((audio) => { audio.currentTime = 42; });
      media[1].dispatchEvent(new Event(eventName));
    });
    expect(media.every((audio) => audio.paused)).toBe(true);
    expect(screen.getByLabelText("播放位置")).toHaveValue("42");
    expect(screen.getByRole("alert")).toHaveTextContent("全部声部已暂停");
    // A late media event cannot restart an interrupted voice on its own.
    await act(async () => { await media[1].play(); });
    expect(media[1].paused).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "重试播放" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "暂停四个声部" })).toHaveAttribute("aria-pressed", "true"));
    expect(media.every((audio) => !audio.paused && audio.currentTime === 42)).toBe(true);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  test("uploads a local file, creates a temporary job, and navigates to it", async () => {
    global.fetch = jest.fn((input, init) => {
      const url = String(input);
      if (url.includes("/studio/jobs?limit=") && !init?.method) return response({ items: [] }) as never;
      if (url.endsWith("/studio/assets?retain_files=false")) {
        expect(init?.body).toBeInstanceOf(FormData);
        expect(new Headers(init?.headers).has("content-type")).toBe(false);
        return response(asset, 201) as never;
      }
      if (url.endsWith("/studio/assets/asset-1/jobs?model=htdemucs_6s&retain_files=false")) return response(job("QUEUED", { model_name: "htdemucs_6s" }), 201) as never;
      throw new Error(`Unexpected request ${url}`);
    });
    render(<StudioExperience />);
    await screen.findByText("导入本地音频");
    expect(studioReady(document, false)).toBe(true);
    expect(studioReady(document, true)).toBe(false);
    fireEvent.change(screen.getByLabelText("选择本地音频文件"), {
      target: { files: [new File(["audio"], "owned.wav", { type: "audio/wav" })] },
    });
    expect(screen.queryByLabelText(/四轨/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "开始六轨分离" }));
    await waitFor(() => expect(pushMock).toHaveBeenCalledWith("/studio/jobs/job-1"));
    expect(screen.getAllByText("等待处理")).toHaveLength(2);
  });

  test("selected account song starts six-stem separation without a file", async () => {
    global.fetch = jest.fn((input, init) => {
      const url = String(input);
      if (url.includes("/studio/jobs?limit=")) return response({ items: [] }) as never;
      if (url.endsWith("/tracks/12345678-1234-1234-1234-123456789abc")) return response({
        id: "12345678-1234-1234-1234-123456789abc", title: "Practice song",
        artists: [{ id: "artist-1", name: "The Band" }], album: null,
      }) as never;
      if (url.endsWith("/studio/tracks/12345678-1234-1234-1234-123456789abc/jobs?model=htdemucs_6s&retain_files=false")) {
        expect(init?.method).toBe("POST");
        expect(init?.body).toBeUndefined();
        return response(job("QUEUED", { model_name: "htdemucs_6s", source_track_ids: ["12345678-1234-1234-1234-123456789abc"] }), 201) as never;
      }
      throw new Error(`Unexpected request ${url}`);
    });
    render(<StudioExperience sourceTrackId="12345678-1234-1234-1234-123456789abc" />);
    expect(await screen.findByText("Practice song")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "直接分离这首歌（六轨）" }));
    await waitFor(() => expect(pushMock).toHaveBeenCalledWith("/studio/jobs/job-1?track=12345678-1234-1234-1234-123456789abc"));
  });

  test("switching to independent file mode never binds the selected account song", async () => {
    const trackId = "12345678-1234-1234-1234-123456789abc";
    global.fetch = jest.fn((input) => {
      const url = String(input);
      if (url.includes("/studio/jobs?limit=")) return response({ items: [] }) as never;
      if (url.endsWith(`/tracks/${trackId}`)) return response({ id: trackId, title: "Account song", artists: [], album: null }) as never;
      if (url.endsWith("/studio/assets?retain_files=false")) return response(asset, 201) as never;
      if (url.endsWith("/studio/assets/asset-1/jobs?model=htdemucs_6s&retain_files=false")) return response(job("QUEUED", { model_name: "htdemucs_6s" }), 201) as never;
      throw new Error(`Unexpected request ${url}`);
    });
    render(<StudioExperience sourceTrackId={trackId} />);
    expect(await screen.findByText("Account song")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "独立导入文件" }));
    fireEvent.change(screen.getByLabelText("选择本地音频文件"), {
      target: { files: [new File(["audio"], "local.wav", { type: "audio/wav" })] },
    });
    fireEvent.click(screen.getByRole("button", { name: "开始六轨分离" }));
    await waitFor(() => expect(pushMock).toHaveBeenCalledWith("/studio/jobs/job-1"));
  });

  test("a failed cancellation remains retryable in place", async () => {
    let attempts = 0;
    global.fetch = jest.fn((input) => {
      if (String(input).endsWith("/cancel")) return ++attempts === 1
        ? response({ detail: "Try cancellation again" }, 503) as never : response(job("CANCELLED")) as never;
      return response(job("QUEUED")) as never;
    });
    render(<StudioExperience initialJobId="job-1" />);
    fireEvent.click(await screen.findByRole("button", { name: "取消任务" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Try cancellation again");
    fireEvent.click(screen.getByRole("button", { name: "取消任务" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "取消任务" })).not.toBeInTheDocument());
  });

  test("polls active work and exposes cancellation", async () => {
    jest.useFakeTimers();
    const queued = job("QUEUED");
    const running = job("RUNNING", { stage: "SEPARATING" });
    global.fetch = jest.fn((input, init) => {
      const url = String(input);
      if (url.endsWith("/cancel")) return response(job("CANCELLED", { stage: "CANCELLED", safe_error_message: "Separation was cancelled." })) as never;
      if (url.endsWith("/studio/jobs/job-1")) return response(init ? running : queued) as never;
      return response(running) as never;
    });
    render(<StudioExperience initialJobId="job-1" />);
    expect(await screen.findByRole("button", { name: "取消任务" })).toBeInTheDocument();
    await act(async () => { jest.advanceTimersByTime(1600); });
    await waitFor(() => expect(global.fetch).toHaveBeenCalledTimes(2));
    fireEvent.click(screen.getByRole("button", { name: "取消任务" }));
    expect(await screen.findByText("Separation was cancelled.")).toBeInTheDocument();
    jest.useRealTimers();
  });

  test("reopens a completed job and coordinates mixer gain, mute, solo, master, seek, and play", async () => {
    const artifacts = ["VOCALS", "DRUMS", "BASS", "OTHER"].map((stem) => ({
      id: `artifact-${stem}`, stem_type: stem, stream_url: `/stream/${stem}`,
      size_bytes: 1024, duration_ms: 180000,
    }));
    const completed = job("SUCCEEDED", { artifacts, waveform_url: "/waveform", completed_at: "2026-09-22T00:01:00Z" });
    global.fetch = jest.fn((input) => String(input).endsWith("/waveform")
      ? response({ version: "peaks-json-v1", duration_ms: 180000, stems: peaks }) as never
      : response(completed) as never);
    render(<StudioExperience initialJobId="job-1" />);
    expect(await screen.findByText("FLAC 音轨已长期保存在本机，可通过清理任务释放空间。")).toBeInTheDocument();
    expect(await screen.findByText("此任务暂无节拍分析数据。")).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: /波形中定位/ })).toHaveLength(4);
    fireEvent.change(screen.getByLabelText("人声增益"), { target: { value: "0.42" } });
    fireEvent.click(screen.getByRole("button", { name: "人声静音" }));
    expect(screen.getByRole("button", { name: "人声静音" })).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(screen.getByRole("button", { name: "鼓组独奏" }));
    expect(screen.getByRole("button", { name: "鼓组独奏" })).toHaveAttribute("aria-pressed", "true");
    fireEvent.change(screen.getByLabelText("主音量"), { target: { value: "0.5" } });
    fireEvent.change(screen.getByLabelText("播放位置"), { target: { value: "60" } });
    fireEvent.change(screen.getByLabelText("播放速度"), { target: { value: "0.75" } });
    fireEvent.click(screen.getByRole("button", { name: "设为循环起点" }));
    fireEvent.change(screen.getByLabelText("播放位置"), { target: { value: "75" } });
    fireEvent.click(screen.getByRole("button", { name: "设为循环终点" }));
    expect(screen.getByText("1:00 → 1:15")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "下载人声原始声部 FLAC" })).toHaveAttribute("href", "http://localhost:8100/stream/VOCALS?download=true");
    fireEvent.click(screen.getByRole("button", { name: "播放四个声部" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "暂停四个声部" })).toBeInTheDocument());
    const context = AudioContextMock.instance;
    const master = [...context.bindings.values()][0].connections.values().next().value!.connections.values().next().value!;
    expect(master.gain.value).toBe(0.5);
    expect(master.connections.has(context.destination)).toBe(true); // Analysis unavailable in this mock.
    for (const [audio, source] of context.bindings) {
      const gain = [...source.connections][0];
      expect(gain.gain.value).toBe(audio.src.endsWith("DRUMS") ? 1 : 0);
      expect(gain.connections.has(master)).toBe(true);
    }
  });

  test("playback end resets the transport and a new play starts from zero", async () => {
    const media: HTMLAudioElement[] = [];
    const originalAudio = global.Audio;
    jest.spyOn(global, "Audio").mockImplementation(() => {
      const audio = new originalAudio();
      media.push(audio);
      return audio;
    });
    global.fetch = jest.fn(() => response(job("SUCCEEDED", {
      artifacts: [{ id: "v", stem_type: "VOCALS", stream_url: "/stream/v", duration_ms: 180000 }],
    })) as never);
    render(<StudioExperience initialJobId="job-1" />);
    fireEvent.click(await screen.findByRole("button", { name: "播放四个声部" }));
    await screen.findByRole("button", { name: "暂停四个声部" });
    act(() => { media[0].dispatchEvent(new Event("ended")); });
    expect(screen.getByLabelText("播放位置")).toHaveValue("180");
    expect(screen.getByRole("button", { name: "播放四个声部" })).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(screen.getByRole("button", { name: "播放四个声部" }));
    await screen.findByRole("button", { name: "暂停四个声部" });
    expect(media[0].currentTime).toBe(0);
  });

  test("a rejected audio play promise shows a recoverable error", async () => {
    jest.spyOn(global.Audio.prototype, "play").mockRejectedValueOnce(new Error("device unavailable"));
    global.fetch = jest.fn(() => response(job("SUCCEEDED", {
      artifacts: [{ id: "v", stem_type: "VOCALS", stream_url: "/stream/v", duration_ms: 180000 }],
    })) as never);
    render(<StudioExperience initialJobId="job-1" />);
    fireEvent.click(await screen.findByRole("button", { name: "播放四个声部" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("播放未能启动");
    expect(screen.getByRole("button", { name: "播放四个声部" })).toBeEnabled();
  });

  test("six-stem results expose guitar and piano mixer rows", async () => {
    const artifacts = ["VOCALS", "DRUMS", "BASS", "GUITAR", "PIANO", "OTHER"].map((stem) => ({
      id: `artifact-${stem}`, stem_type: stem, stream_url: `/stream/${stem}`,
      size_bytes: 1024, duration_ms: 180000,
    }));
    global.fetch = jest.fn((input) => String(input).endsWith("/waveform")
      ? response({ version: "peaks-json-v1", duration_ms: 180000, stems: peaks, beat_grid: {
        bpm: 120, beats_ms: [250, 750, 1250], source: "drums", method: "onset-autocorrelation-v1",
      } }) as never
      : response(job("SUCCEEDED", { model_name: "htdemucs_6s", artifacts, waveform_url: "/waveform" })) as never);
    render(<StudioExperience initialJobId="job-1" />);
    expect(await screen.findByText("FLAC 音轨已长期保存在本机，可通过清理任务释放空间。")).toBeInTheDocument();
    expect(studioReady(document, true)).toBe(true);
    expect(await screen.findByText("120 BPM")).toBeInTheDocument();
    expect(screen.getByLabelText("估算节拍位置").querySelector("path")).toHaveAttribute("d", expect.stringContaining("M1.39"));
    expect(screen.getAllByRole("button", { name: /波形中定位/ })).toHaveLength(6);
    expect(screen.getByRole("button", { name: "吉他独奏" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "下载钢琴原始声部 FLAC" })).toBeInTheDocument();
  });

  test("does not claim a tempo when the drums have no stable beat", async () => {
    global.fetch = jest.fn((input) => String(input).endsWith("/waveform")
      ? response({ version: "peaks-json-v1", duration_ms: 180000, stems: peaks, beat_grid: null }) as never
      : response(job("SUCCEEDED", { waveform_url: "/waveform" })) as never);
    render(<StudioExperience initialJobId="job-1" />);
    expect(await screen.findByText("鼓组中未检测到稳定节拍。")).toBeInTheDocument();
    expect(screen.queryByText(/BPM/)).not.toBeInTheDocument();
  });

  test("reopened projects recover their library track from the saved association", async () => {
    const trackId = "12345678-1234-1234-1234-123456789abc";
    global.fetch = jest.fn((input) => String(input).endsWith(`/tracks/${trackId}`)
      ? response({ id: trackId, title: "Saved library song", artists: [], album: null }) as never
      : response(job("FAILED", { source_track_ids: [trackId], safe_error_message: "Processing failed." })) as never);
    render(<StudioExperience initialJobId="job-1" />);
    expect(await screen.findByText("Saved library song")).toBeInTheDocument();
  });

  test("renders safe failure and API errors without fake progress", async () => {
    global.fetch = jest.fn(() => response(job("FAILED", {
      stage: "FAILED", safe_error_code: "OUT_OF_MEMORY", safe_error_message: "Audio separation ran out of memory.",
    })) as never);
    const { unmount } = render(<StudioExperience initialJobId="job-1" />);
    expect(await screen.findByText("Audio separation ran out of memory.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "重试任务" })).toBeInTheDocument();
    expect(screen.queryByText(/%/)).not.toBeInTheDocument();
    unmount();
    global.fetch = jest.fn(() => response({ detail: { code: "STUDIO_DOWN", message: "Studio unavailable." } }, 503)) as never;
    render(<StudioExperience />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Studio 暂时无法读取");
  });
});

it("offers temporary storage by default and sends the explicit keep choice for both upload and job", async () => {
  pushMock.mockReset();
  global.fetch = jest.fn((input, init) => {
    const url = String(input);
    if (url.includes("/studio/jobs?limit=")) return response({ items: [] }) as never;
    if (url.endsWith("/studio/assets?retain_files=true")) return response(asset, 201) as never;
    if (url.endsWith("/studio/assets/asset-1/jobs?model=htdemucs_6s&retain_files=true")) {
      expect(init?.method).toBe("POST");
      return response(job("QUEUED", { retain_files: true }), 201) as never;
    }
    throw new Error(`Unexpected request ${url}`);
  });
  render(<StudioExperience />);
  const keep = await screen.findByRole("checkbox", { name: "长期保留本次原始音频和分轨结果" });
  expect(keep).not.toBeChecked();
  expect(screen.getByText(/任务结束 24 小时后自动清理临时文件/)).toBeInTheDocument();
  fireEvent.click(keep);
  fireEvent.change(screen.getByLabelText("选择本地音频文件"), {
    target: { files: [new File(["audio"], "local.wav", { type: "audio/wav" })] },
  });
  fireEvent.click(screen.getByRole("button", { name: "开始六轨分离" }));
  await waitFor(() => expect(pushMock).toHaveBeenCalledWith("/studio/jobs/job-1"));
});

it("confirms manual cleanup, keeps the task on failure, then handles an empty 204 response", async () => {
  pushMock.mockReset();
  let attempts = 0;
  global.fetch = jest.fn((_input, init) => {
    if (init?.method === "DELETE") {
      attempts += 1;
      return attempts === 1 ? response({ detail: "Cleanup failed" }, 503) as never
        : Promise.resolve({ ok: true, status: 204, json: () => { throw new Error("204 has no JSON"); } }) as never;
    }
    return response(job("CANCELLED", { retain_files: false, expires_at: "2026-11-14T08:00:00Z" })) as never;
  });
  render(<StudioExperience initialJobId="job-1" />);
  fireEvent.click(await screen.findByText("管理任务文件"));
  fireEvent.click(screen.getByRole("button", { name: "立即清理任务文件" }));
  expect(attempts).toBe(0);
  fireEvent.click(screen.getByRole("button", { name: "确认清理" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Cleanup failed");
  expect(pushMock).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "确认清理" }));
  await waitFor(() => expect(pushMock).toHaveBeenCalledWith("/studio"));
  expect(screen.queryByRole("button", { name: "立即清理任务文件" })).not.toBeInTheDocument();
});
