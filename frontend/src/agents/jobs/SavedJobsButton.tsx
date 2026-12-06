import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { LAUNCHES_KEY } from "@/api/agents";
import { Button } from "@/ui";
import { JobsDialog } from "./JobsDialog";

/** C1b: the Launched card's "Saved jobs" button and its dialog (a started job shows up in the list at once). */
export function SavedJobsButton({ repos, presence }: { repos: readonly string[]; presence: boolean }) {
  const client = useQueryClient();
  const [open, setOpen] = useState(false);
  return (
    <>
      <Button
        onClick={() => {
          setOpen(true);
        }}
      >
        Saved jobs
      </Button>
      {open && (
        <JobsDialog
          repos={repos}
          presence={presence}
          onClose={() => {
            setOpen(false);
          }}
          onStarted={() => {
            setOpen(false);
            void client.invalidateQueries({ queryKey: [LAUNCHES_KEY] });
          }}
        />
      )}
    </>
  );
}
