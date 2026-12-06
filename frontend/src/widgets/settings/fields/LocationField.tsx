import { useQuery } from "@tanstack/react-query";
import { useEffect, useId, useState, type KeyboardEvent } from "react";
import { ApiError, getJson } from "@/api/client";
import { geocodeSchema, type GeocodePlace } from "@/api/schemas";
import { Private } from "../../privacy";
import type { FieldSpec } from "../../types";
import styles from "../settings.module.css";
import { asLocation } from "../values";
import type { FieldProps } from "./types";

type LocationSpec = Extract<FieldSpec, { kind: "location" }>;

export const SEARCH_DEBOUNCE_MS = 300;
export const MIN_QUERY = 2;
const MAX_NAME = 80;

/** "Paris, Île-de-France, France": the name, the region and the country that exist, as the saved name (at most 80). */
export function placeLabel(place: GeocodePlace): string {
  return [place.name, place.admin1, place.country]
    .filter((part): part is string => part !== null && part !== "")
    .join(", ")
    .slice(0, MAX_NAME);
}

/** The text as it is searched: trimmed, inner spaces collapsed. */
const normalize = (text: string): string => text.trim().split(/\s+/).join(" ");

function useDebounced(value: string, ms: number): string {
  const [debounced, setDebounced] = useState(value);
  useEffect(() => {
    const timer = setTimeout(() => {
      setDebounced(value);
    }, ms);
    return () => {
      clearTimeout(timer);
    };
  }, [value, ms]);
  return debounced;
}

/**
 * A place search (WAI-ARIA combobox with a listbox): typing waits 300 ms, then asks `GET /api/geocode` once there are at
 * least two characters; ArrowUp / ArrowDown move through the results, Enter picks, Esc closes the list (and only then
 * reaches the dialog). The picked place becomes the value `{ name, latitude, longitude }`; the backend finds the weather
 * station. The current location is shown above, through `<Private>`.
 */
export function LocationField({ spec, value, onChange }: FieldProps<LocationSpec>) {
  const current = asLocation(value);
  const inputId = useId();
  const listId = useId();
  const statusId = useId();
  const [text, setText] = useState("");
  const [focused, setFocused] = useState(false);
  const [closed, setClosed] = useState(false); // Esc or a pick closed the list; typing opens it again
  const [active, setActive] = useState(-1);
  const debounced = useDebounced(text, SEARCH_DEBOUNCE_MS);
  const term = normalize(debounced);
  const searching = term.length >= MIN_QUERY;
  const query = useQuery({
    queryKey: ["geocode", term],
    queryFn: ({ signal }) => getJson(`/api/geocode?q=${encodeURIComponent(term)}`, geocodeSchema, { signal }),
    enabled: searching,
    staleTime: 5 * 60_000,
  });
  const typed = normalize(text);
  const waiting = typed !== term; // typed since the last search: the results are for older text
  const results = searching && !waiting ? (query.data ?? []) : [];
  const listOpen = focused && !closed && results.length > 0;
  const activeId =
    listOpen && active >= 0 && active < results.length ? `${listId}-${String(active)}` : undefined;

  const pick = (place: GeocodePlace): void => {
    onChange({
      name: placeLabel(place),
      latitude: place.latitude,
      longitude: place.longitude,
      station: null,
    });
    setText("");
    setActive(-1);
    setClosed(true);
  };

  const onKeyDown = (event: KeyboardEvent<HTMLInputElement>): void => {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      if (results.length === 0) return;
      event.preventDefault();
      setClosed(false);
      const step = event.key === "ArrowDown" ? 1 : -1;
      setActive((at) =>
        at < 0 ? (step === 1 ? 0 : results.length - 1) : (at + step + results.length) % results.length,
      );
    } else if (event.key === "Enter") {
      event.preventDefault(); // never submits the dialog
      const place = results[active];
      if (listOpen && place !== undefined) pick(place);
    } else if (event.key === "Escape" && listOpen) {
      event.stopPropagation(); // the list closes first; a second Esc reaches the dialog
      setClosed(true);
      setActive(-1);
    }
  };

  let message: string | null = null;
  if (typed.length >= MIN_QUERY && (waiting || query.isFetching)) message = "Searching…";
  else if (searching && query.isError)
    message =
      query.error instanceof ApiError && query.error.status === 503
        ? "Place search is unavailable right now."
        : "Couldn't search for places.";
  else if (searching && query.data?.length === 0) message = "No places found.";
  else if (searching && results.length > 0)
    message = `${String(results.length)} place${results.length === 1 ? "" : "s"} found. Use the arrow keys.`;

  return (
    <div className={styles["field"]}>
      <label htmlFor={inputId} className={styles["legend"]}>
        {spec.label}
      </label>
      <p className={styles["current"]}>
        <span className={styles["currentLabel"]}>Current location: </span>
        {current === null ? "none" : <Private level="names">{current.name}</Private>}
      </p>
      <div className={styles["comboWrap"]}>
        <input
          id={inputId}
          className={styles["input"]}
          role="combobox"
          aria-expanded={listOpen}
          aria-controls={listId}
          aria-autocomplete="list"
          aria-activedescendant={activeId}
          aria-describedby={statusId}
          autoComplete="off"
          spellCheck={false}
          placeholder="Search for a city"
          value={text}
          onChange={(event) => {
            setText(event.target.value);
            setClosed(false);
            setActive(-1);
          }}
          onFocus={() => {
            setFocused(true);
          }}
          onBlur={() => {
            setFocused(false);
          }}
          onKeyDown={onKeyDown}
        />
        <ul
          id={listId}
          role="listbox"
          aria-label={`${spec.label} results`}
          className={styles["results"]}
          hidden={!listOpen}
        >
          {listOpen &&
            results.map((place, index) => (
              // The options are reached by the combobox's arrow keys (aria-activedescendant); a click is the pointer way.
              <li
                tabIndex={-1}
                key={`${place.name}-${String(place.latitude)}-${String(place.longitude)}`}
                id={`${listId}-${String(index)}`}
                role="option"
                aria-selected={index === active}
                className={styles["option"]}
                onMouseDown={(event) => {
                  event.preventDefault(); // keep the focus in the input
                }}
                onMouseEnter={() => {
                  setActive(index);
                }}
                onClick={() => {
                  pick(place);
                }}
                onKeyDown={(event) => {
                  if (event.key === "Enter" || event.key === " ") pick(place);
                }}
              >
                {placeLabel(place)}
              </li>
            ))}
        </ul>
      </div>
      <p id={statusId} className={styles["hint"]} role="status">
        {message}
      </p>
    </div>
  );
}
