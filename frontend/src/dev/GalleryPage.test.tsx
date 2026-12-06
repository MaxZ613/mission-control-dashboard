import * as Tooltip from "@radix-ui/react-tooltip";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { Gallery } from "./GalleryPage";

describe("Gallery", () => {
  it("renders every section, and its controls drive the theme, accent and density attributes", async () => {
    const user = userEvent.setup();
    render(
      <Tooltip.Provider>
        <Gallery />
      </Tooltip.Provider>,
    );
    expect(screen.getByRole("heading", { name: "Component gallery" })).toBeInTheDocument();
    for (const name of ["System", "Gauge", "Markets", "Controls", "Formatters", "Colour tokens"]) {
      expect(screen.getByRole("region", { name })).toBeInTheDocument();
    }
    expect(screen.getByRole("img", { name: /Rate history/ })).toBeInTheDocument();

    const root = document.documentElement;
    await user.click(screen.getByRole("radio", { name: "Light" }));
    expect(root.dataset["theme"]).toBe("light");
    await user.click(screen.getByRole("radio", { name: "Violet" }));
    expect(root.dataset["accent"]).toBe("violet");
    await user.click(screen.getByRole("radio", { name: "Compact" }));
    expect(root.dataset["density"]).toBe("compact");
    await user.click(screen.getByRole("switch", { name: "Reduce motion" }));
    expect(screen.getByRole("switch", { name: "Reduce motion" })).toBeChecked();
  });
});
