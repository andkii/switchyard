// The page's shared state: the one object several panels read and write (the last state the server sent, the token, the project filter, which drawer shows what), and the two small selectors on it (`now`, `show`). State that only one module uses lives in that module.
import {FILTER_KEY} from "./constants.js";

/**
 * @type {{clockOffset: number, drawerSeq: number, filter: string, flowOpen: {id: string, sig?: string} | null, snapshot: Snapshot | null,
 *         runDetail: {id: string, sig?: string} | null, setupShown: boolean, token: string | null, topZ: number}}
 */
export const state = {
  clockOffset: 0,
  drawerSeq: 0,
  filter: sessionStorage.getItem(FILTER_KEY) || "",
  flowOpen: null,
  snapshot: null,
  runDetail: null,
  setupShown: false,
  token: null,
  topZ: 10,
};

/** @returns {number} the server's clock, in seconds */
export const now = () => Date.now() / 1000 + state.clockOffset;

/** @param {string} project */
export const show = project => !state.filter || project === state.filter;

/** The project name that prefixes a work entry; empty while the filter is on that project, since every entry is then its own.
 *  @param {string} project */
export const projectPrefix = project => state.filter ? "" : project + " ";
