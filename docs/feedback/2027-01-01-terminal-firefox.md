# Terminal closed at once in Firefox (2027-01-01)

Reported: opening an assistant showed "The terminal closed (1006)." Reproduced with Playwright's Firefox; Chromium worked, which is what every earlier browser check used. The server answered the WebSocket upgrade with `HTTP/1.0`; it now answers `HTTP/1.1` (RFC 6455 4.2.2). Deferred: browser checks cover Chromium only unless Firefox is added to them.
