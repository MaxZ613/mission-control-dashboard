import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { restartBackend } from "@/api/backend";
import { apiBase } from "@/api/base";
import { FakeEventSource } from "@/test/fake-event-source";
import { server } from "@/test/server";
import { BackendBanner } from "./BackendBanner";
import { BASE, healthBody, mockApi, renderApp, resetStores } from "./test-utils";

vi.mock("@/api/backend", () => ({ restartBackend: vi.fn() }));

const NEW = "http://127.0.0.1:50999";
const setTauri = (value: boolean) => {
  Object.defineProperty(globalThis, "isTauri", { value, configurable: true, writable: true });
};

/** Health fails and the stream gives up: the backend is `down`. */
async function takeDown(view: ReturnType<typeof renderApp>) {
  server.use(http.get(`${BASE}/api/health`, () => HttpResponse.error()));
  act(() => {
    view.source().fail({ closed: true });
  });
  return screen.findByRole("alert");
}

beforeEach(() => {
  resetStores();
  mockApi();
  vi.mocked(restartBackend).mockReset();
});
afterEach(() => {
  setTauri(false);
});

describe("the backend banner", () => {
  it("is absent while the backend is up", async () => {
    renderApp(<BackendBanner />);
    await act(() => Promise.resolve());
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("in a browser it says Backend unreachable and how to start the server, with no Restart button", async () => {
    const view = renderApp(<BackendBanner />);
    const banner = await takeDown(view);
    expect(banner).toHaveTextContent("Backend unreachable");
    expect(banner).toHaveTextContent("Start the server");
    expect(screen.queryByRole("button", { name: "Restart" })).not.toBeInTheDocument();
  });

  it("goes away by itself when the backend comes back", async () => {
    const view = renderApp(<BackendBanner />);
    await takeDown(view);
    server.use(http.get(`${BASE}/api/health`, () => HttpResponse.json(healthBody("ok"))));
    act(() => {
      view.source().open();
    });
    await waitFor(() => {
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    });
  });

  it("forgets a restart error once the backend has been back, so the next outage starts clean", async () => {
    setTauri(true);
    const user = userEvent.setup();
    vi.mocked(restartBackend).mockRejectedValueOnce("old failure");
    const view = renderApp(<BackendBanner />);
    await takeDown(view);
    await user.click(screen.getByRole("button", { name: "Restart" }));
    expect(await screen.findByText("old failure")).toBeInTheDocument();
    server.use(http.get(`${BASE}/api/health`, () => HttpResponse.json(healthBody("ok"))));
    act(() => {
      view.source().open();
    });
    await waitFor(() => {
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    });
    await takeDown(view);
    expect(screen.queryByText("old failure")).not.toBeInTheDocument();
  });

  describe("in the Tauri app", () => {
    beforeEach(() => {
      setTauri(true);
    });

    it("offers Restart, which restarts the sidecar and moves the app to its new URL with rebase", async () => {
      const user = userEvent.setup();
      let finish: (url: string) => void = () => undefined;
      vi.mocked(restartBackend).mockReturnValue(
        new Promise<string>((resolve) => {
          finish = resolve;
        }),
      );
      const view = renderApp(<BackendBanner />);
      server.use(http.get(`${NEW}/api/health`, () => HttpResponse.json(healthBody("ok")))); // the refetch after rebase
      const banner = await takeDown(view);
      expect(banner).not.toHaveTextContent("Start the server");

      await user.click(screen.getByRole("button", { name: "Restart" }));
      expect(screen.getByRole("button", { name: "Restart" })).toBeDisabled(); // while it runs
      expect(restartBackend).toHaveBeenCalledTimes(1);
      const before = FakeEventSource.instances.length;

      await act(async () => {
        finish(NEW);
        await Promise.resolve();
      });
      expect(apiBase()).toBe(NEW);
      expect(FakeEventSource.instances.length).toBe(before + 1);
      expect(FakeEventSource.latest.url).toBe(`${NEW}/api/stream`);
      // The new backend answers health, so the banner is gone (the next test drives that part).
      await waitFor(() => {
        expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      });
    });

    it("the banner leaves once the new backend answers", async () => {
      const user = userEvent.setup();
      vi.mocked(restartBackend).mockResolvedValue(NEW);
      server.use(http.get(`${NEW}/api/health`, () => HttpResponse.json(healthBody("ok"))));
      const view = renderApp(<BackendBanner />);
      await takeDown(view);
      await user.click(screen.getByRole("button", { name: "Restart" }));
      act(() => {
        view.source().open(); // the new stream
      });
      await waitFor(() => {
        expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      });
    });

    it("shows why when the restart fails (a string from the Tauri command, or an Error), and can be tried again", async () => {
      const user = userEvent.setup();
      vi.mocked(restartBackend).mockRejectedValueOnce("python exited with code 1");
      const view = renderApp(<BackendBanner />);
      const banner = await takeDown(view);
      await user.click(screen.getByRole("button", { name: "Restart" }));
      expect(await screen.findByText("python exited with code 1")).toBeInTheDocument();
      expect(banner).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Restart" })).toBeEnabled();

      vi.mocked(restartBackend).mockRejectedValueOnce(new Error("boom"));
      await user.click(screen.getByRole("button", { name: "Restart" }));
      expect(await screen.findByText("The backend could not be restarted.")).toBeInTheDocument();
      expect(screen.queryByText("python exited with code 1")).not.toBeInTheDocument(); // cleared by the new attempt
    });

    it("refuses a restart URL that is not loopback, shows it, and changes nothing", async () => {
      const user = userEvent.setup();
      vi.mocked(restartBackend).mockResolvedValue("http://evil.example.com:9999");
      const view = renderApp(<BackendBanner />);
      await takeDown(view);
      const streams = FakeEventSource.instances.length;
      await user.click(screen.getByRole("button", { name: "Restart" }));
      expect(await screen.findByText(/Refused API base/)).toBeInTheDocument();
      expect(apiBase()).toBe(BASE);
      expect(FakeEventSource.instances.length).toBe(streams);
    });
  });
});
