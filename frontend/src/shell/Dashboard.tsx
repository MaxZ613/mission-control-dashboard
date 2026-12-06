import type { ReactNode } from "react";
import { LayoutGrid, type Layout } from "@/layout";
import { useSettings } from "@/settings";
import { CardContext } from "@/widgets/card";
import { getWidget } from "@/widgets/registry";
import { Panel, UnknownWidgetPanel } from "@/widgets/Panel";
import { Header } from "./Header";
import styles from "./shell.module.css";

/** A layout's header and its grid of panels. An id with no widget folder gets the placeholder panel. `extra`: a control
 * of the header's own (HC-app: the Agents grid's "Agents page"). */
export function Dashboard({ layout, extra }: { layout: Layout; extra?: ReactNode }) {
  const privacy = useSettings((s) => s.privacy);
  return (
    <>
      <Header name={layout.name} hint={layout.hint} extra={extra} />
      <div className={styles["grid-wrap"]}>
        <LayoutGrid
          items={layout.items}
          renderItem={(item) => {
            const definition = getWidget(item.widget);
            if (definition === undefined) return <UnknownWidgetPanel id={item.widget} />;
            return (
              <CardContext value={{ layoutId: layout.id, item }}>
                <Panel definition={definition} privacy={privacy} size={{ w: item.w, h: item.h }} />
              </CardContext>
            );
          }}
        />
      </div>
    </>
  );
}
