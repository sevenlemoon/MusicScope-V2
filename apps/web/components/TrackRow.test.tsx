import { fireEvent, render, screen } from "@testing-library/react";
import { TrackRow } from "./TrackRow";
import { PlayerProvider } from "./PlayerProvider";
const pushMock = jest.fn();
jest.mock("next/navigation", () => ({ useRouter: () => ({ push: pushMock }) }));
const track = { id: "one", title: "A song", artists: ["Artist"], sort_group: "A", artist_items: [] };
it("displays zero-based playlist positions as human-readable song numbers", () => {
  const view = render(<PlayerProvider><TrackRow track={{ ...track, playlist_position: 0 }} index={1} /></PlayerProvider>);
  expect(view.container.querySelector(".track-number")).toHaveTextContent("1");
  view.rerender(<PlayerProvider><TrackRow track={{ ...track, playlist_position: 60 }} index={1} /></PlayerProvider>);
  expect(view.container.querySelector(".track-number")).toHaveTextContent("61");
});
it("opens Studio storage options once without creating or importing audio", () => {
  pushMock.mockClear();
  global.fetch = jest.fn();
  render(<PlayerProvider><TrackRow track={track} /></PlayerProvider>);
  const button = screen.getByRole("button", { name: "Separate stems for A song" });
  fireEvent.click(button); fireEvent.click(button);
  expect(global.fetch).not.toHaveBeenCalled();
  expect(pushMock).toHaveBeenCalledTimes(1);
  expect(pushMock).toHaveBeenCalledWith("/studio?track=one");
  expect(button).toBeDisabled();
});

it("title and cover use the same player without reloading, and more actions do not start playback", async () => {
  HTMLDialogElement.prototype.showModal = function () { this.setAttribute("open", ""); };
  HTMLDialogElement.prototype.close = function () { this.removeAttribute("open"); };
  jest.spyOn(window, "scrollTo").mockImplementation(() => {});
  global.fetch = jest.fn(async (input) => ({ ok: true, json: async () => String(input).endsWith("/playback-source") ? { url: "https://temporary.invalid/song" } : { status: "none", lines: [] } })) as jest.Mock;
  render(<PlayerProvider><TrackRow track={track} /></PlayerProvider>);
  fireEvent.click(screen.getByLabelText("More actions for A song"));
  expect(fetch).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "A song" }));
  await screen.findByRole("dialog");
  fireEvent.click(screen.getByRole("button", { name: "Collapse player" }));
  fireEvent.click(screen.getByRole("button", { name: "Play and open A song" }));
  expect(screen.getByRole("dialog")).toHaveAccessibleName("A song");
  expect(jest.mocked(fetch).mock.calls.filter(([url]) => String(url).includes("playback-source"))).toHaveLength(1);
  jest.restoreAllMocks();
});
