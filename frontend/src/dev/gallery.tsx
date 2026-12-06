import { StrictMode } from "react";
import * as Tooltip from "@radix-ui/react-tooltip";
import { createRoot } from "react-dom/client";
import "@/index.css";
import { Gallery } from "./GalleryPage";

const root = document.getElementById("root");
if (root === null) throw new Error("#root is missing from gallery.html");
createRoot(root).render(
  <StrictMode>
    <Tooltip.Provider>
      <Gallery />
    </Tooltip.Provider>
  </StrictMode>,
);
