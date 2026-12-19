// Names and numbers the page agrees on: storage keys, the token header, timings, the states a session or run can end in.

export const TOKEN_KEY = "switchyard-token";   // localStorage: the token is stable across restarts (design 9.2)

export const FILTER_KEY = "switchyard-project";

export const TOKEN_HEADER = "X-Switchyard-Token";

export const RETRY_MS = 5000;

export const SILENCE_MS = 45000;          // the server sends at least a keepalive every 15 s

export const ENDED = new Set(["done", "stopped", "failed"]);

export const WINDOW_LABEL = {five_hour: "5h", seven_day: "7d"};

export const OTHER = "other";             // sessions outside every configured project

export const TRANSCRIPT_MS = 3000;        // how often an open transcript asks for new lines
