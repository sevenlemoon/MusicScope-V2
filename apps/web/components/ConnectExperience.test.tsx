import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { ConnectExperience } from "./ConnectExperience";

function response(payload: object) {
  return Promise.resolve({ ok: true, json: async () => payload });
}

describe("ConnectExperience", () => {
  beforeEach(() => { global.fetch = jest.fn(); });
  afterEach(() => { jest.useRealTimers(); jest.restoreAllMocks(); });

  it("renders a real QR challenge and waiting state", async () => {
    const fetchMock = (global.fetch as jest.Mock)
      .mockImplementationOnce(() => response({ items: [] }) as never)
      .mockImplementationOnce(() => response({
        challenge_id: "challenge-1",
        status: "WAITING_SCAN",
        qr_url: "https://music.163.com/login?codekey=public",
        qr_image_data_url: "data:image/png;base64,c2FmZQ==",
        expires_at: "2026-09-14T12:00:00Z",
      }) as never);

    render(<ConnectExperience />);
    await waitFor(() => expect(screen.getByRole("button", { name: "Generate QR" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Generate QR" }));

    expect(await screen.findByText("Waiting for scan")).toBeInTheDocument();
    expect(screen.getByRole("img", { name: "NetEase Cloud Music login QR code" })).toBeInTheDocument();
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  });

  it("restores a connected account after page reload", async () => {
    (global.fetch as jest.Mock).mockImplementationOnce(() => response({ items: [{
      id: "connection-1",
      provider: "netease",
      status: "CONNECTED",
      nickname: "Real listener",
    }] }) as never);
    render(<ConnectExperience />);
    expect(await screen.findByText(/Signed in as/)).toHaveTextContent("Real listener");
    expect(screen.getByRole("button", { name: "Synchronize library" })).toBeInTheDocument();
  });
});

const connectedAccount = { id: "connection-1", provider: "netease", status: "CONNECTED", nickname: "Real listener" };
const completedSync = { status: "COMPLETED", tracks: 8, playlists: 2, partial_failures: 0, timings_ms: { total: 1000 } };

it("retains the account and offers another sync after a sync failure", async () => {
  global.fetch = jest.fn((input, init) => {
    if (String(input).endsWith("/music-connections")) return response({ items: [connectedAccount] });
    if (init?.method === "POST") return Promise.reject(new Error("network down"));
    return response({ status: "SYNCING", processed_items: 0 });
  }) as jest.Mock;
  render(<ConnectExperience />);
  fireEvent.click(await screen.findByRole("button", { name: "Synchronize library" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Sync could not finish");
  expect(screen.getByText("Connected")).toBeInTheDocument();
  expect(screen.queryByText("Connection failed")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Synchronize library" })).toBeEnabled();
  expect(screen.queryByText("Generate a QR code")).not.toBeInTheDocument();
});

it("shows progress failures without disconnecting and clears them on recovery", async () => {
  jest.useFakeTimers();
  let finishSync!: (value: unknown) => void;
  let polls = 0;
  global.fetch = jest.fn((input, init) => {
    if (String(input).endsWith("/music-connections")) return response({ items: [connectedAccount] });
    if (init?.method === "POST") return new Promise(resolve => { finishSync = resolve; });
    if (++polls === 1) return Promise.reject(new Error("lost progress"));
    return response({ status: "SYNCING", processed_items: 4, total_items: 8, checkpoint: { stage: "song_details" } });
  }) as jest.Mock;
  render(<ConnectExperience />);
  await act(async () => {});
  fireEvent.click(screen.getByRole("button", { name: "Synchronize library" }));
  await act(async () => {});
  expect(screen.getByText("Connected")).toBeInTheDocument();
  expect(screen.getByText(/Progress updates are temporarily unavailable/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Disconnect" })).toBeDisabled();
  await act(async () => { jest.advanceTimersByTime(900); });
  expect(screen.queryByText(/Progress updates are temporarily unavailable/)).not.toBeInTheDocument();
  expect(screen.getByText(/Tracks 4 \/ 8/)).toBeInTheDocument();
  await act(async () => { finishSync({ ok: true, json: async () => completedSync }); });
  expect(screen.getByText("Updated 8 tracks across 2 playlists.")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Synchronize library" })).toBeEnabled();
  jest.useRealTimers();
});

it("keeps the connection after a failed disconnect and supports retry", async () => {
  let deletes = 0;
  global.fetch = jest.fn((_input, init) => {
    if (init?.method !== "DELETE") return response({ items: [connectedAccount] });
    if (++deletes === 1) return Promise.reject(new Error("offline"));
    return response({ status: "DISCONNECTED" });
  }) as jest.Mock;
  render(<ConnectExperience />);
  fireEvent.click(await screen.findByRole("button", { name: "Disconnect" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not disconnect");
  expect(screen.getByText("Connected")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Disconnect" }));
  expect(await screen.findByRole("button", { name: "Generate QR" })).toBeEnabled();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("does not treat a failed initial connection lookup as a disconnected account", async () => {
  global.fetch = jest.fn().mockRejectedValueOnce(new Error("service down"))
    .mockImplementationOnce(() => response({ items: [connectedAccount] }));
  render(<ConnectExperience />);
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not read your connection");
  expect(screen.getByRole("button", { name: "Generate QR" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("Connected")).toBeInTheDocument();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("explains partial sync results without reporting the account as disconnected", async () => {
  global.fetch = jest.fn((input, init) => {
    if (String(input).endsWith("/music-connections")) return response({ items: [connectedAccount] });
    if (init?.method === "POST") return response({ ...completedSync, partial_failures: 2, status: "PARTIAL" });
    return response({ status: "SYNCING", processed_items: 0 });
  }) as jest.Mock;
  render(<ConnectExperience />);
  fireEvent.click(await screen.findByRole("button", { name: "Synchronize library" }));
  expect(await screen.findByText(/Some items could not be updated/)).toBeInTheDocument();
  expect(screen.getByText("Connected")).toBeInTheDocument();
});
