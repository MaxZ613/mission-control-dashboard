import { setupServer } from "msw/node";
import { loopsHandlers } from "@/loops/testing";
import { timelineHandlers } from "@/timeline/testing";
import { agentsHandlers } from "./agents";

/**
 * One MSW server for every test (plan §10: no network in unit and component tests). Add handlers per test with
 * `server.use`. The agents routes answer an empty store by default (signed with the demo key): the sidebar's Agents
 * badge and Settings read them in every shell test.
 */
export const server = setupServer(...agentsHandlers(), ...loopsHandlers(), ...timelineHandlers()); // stage 5.1 C6: no loops by default; 5.2 U3: an empty timeline
