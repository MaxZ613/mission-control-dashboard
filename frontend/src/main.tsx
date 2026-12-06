import * as Tooltip from "@radix-ui/react-tooltip";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "@/App";
import { AppDataProvider, createAppData } from "@/api/AppData";
import { BackendGate } from "@/api/BackendGate";
import { createQueryClient } from "@/api/DataProvider";
import { SettingsThemeProvider } from "@/settings";
import { AppErrorBoundary, WindowFrame } from "@/shell";
import "@/index.css";

const queryClient = createQueryClient();
let appData: ReturnType<typeof createAppData> | undefined;
/** The app's one stream, opened after the base is known (a render may run twice, so it is created at most once). */
function data() {
  appData ??= createAppData(queryClient);
  return appData;
}

function Ready() {
  return (
    <AppDataProvider data={data()}>
      <App />
    </AppDataProvider>
  );
}

const root = document.getElementById("root");
if (root === null) throw new Error("#root is missing from index.html");
// Our boundaries log one line with the error's name; React's own default would log the whole error object (message, stack).
const errorName = (error: unknown) => (error instanceof Error ? error.name : "Error");
createRoot(root, {
  onCaughtError: () => undefined,
  onUncaughtError: (error) => {
    console.error(`Uncaught error: ${errorName(error)}`);
  },
}).render(
  <StrictMode>
    <AppErrorBoundary>
      <SettingsThemeProvider>
        <Tooltip.Provider>
          <WindowFrame>
            <BackendGate>
              <Ready />
            </BackendGate>
          </WindowFrame>
        </Tooltip.Provider>
      </SettingsThemeProvider>
    </AppErrorBoundary>
  </StrictMode>,
);
