// Markdown to DOM nodes, for transcripts. Nodes are built with createElement and text nodes, never innerHTML,
// so text in a transcript (which can quote web pages and files) cannot add markup or script. It covers what
// agents write: headings, paragraphs, lists (nested by indent), fenced code, block quotes, tables, rules;
// inside a line, code spans, bold, italic, strikethrough, http(s) links and bare http(s) URLs. Anything else stays plain text.
"use strict";

const markdown = (() => {
  const h = (tag, cls, kids) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (kids) n.append(...kids);
    return n;
  };

  // --- inside a line ---
  // Each pattern: the element it makes from its match. The earliest match wins; at the same place, the first
  // pattern listed. A span's content cannot hold its own marker character, so a search from an opener with no
  // closer stops at the next marker instead of scanning to the end: rendering stays linear in the text.
  // (A code span holds no backtick, link text no bracket, and bold no italic of the same character.)
  const SPANS = [
    {re: /(`+)([^`]+)\1(?!`)/g, make: m => h("code", null, [m[2].trim() || m[2]])},
    {re: /\[([^[\]\n]+)\]\(([^()\s]+)\)/g, make: m => link(m[2], linkText(m[1]), m[0])},
    // A bare URL. Punctuation that ends a sentence is not part of it; a bracket is, when the URL opened it
    // (https://en.wikipedia.org/wiki/Foo_(bar)). Inside a link's text it stays text: links do not nest.
    {re: /\bhttps?:\/\/(?:[^\s<>"'`()]|\([^\s<>"'`()]*\))*(?:[^\s<>"'`.,;:!?()\]]|\([^\s<>"'`()]*\))/g,
     make: m => inLink ? document.createTextNode(m[0]) : link(m[0], [m[0]], m[0])},
    {re: /(?<!\*)\*\*([^*\s](?:[^*]*[^*\s])?)\*\*(?!\*)/g, make: m => h("strong", null, inline(m[1]))},
    {re: /(?<![\w_])__([^_\s](?:[^_]*[^_\s])?)__(?![\w_])/g, make: m => h("strong", null, inline(m[1]))},
    {re: /~~([^~\s](?:[^~]*[^~\s])?)~~/g, make: m => h("del", null, inline(m[1]))},
    {re: /(?<!\*)\*([^*\s](?:[^*]*[^*\s])?)\*(?!\*)/g, make: m => h("em", null, inline(m[1]))},
    {re: /(?<![\w_])_([^_\s](?:[^_]*[^_\s])?)_(?![\w_])/g, make: m => h("em", null, inline(m[1]))},
  ];

  let inLink = 0;
  function linkText(text) {
    inLink++;
    try { return inline(text); } finally { inLink--; }
  }

  // A link to http(s) only; any other target leaves the source text as it was.
  function link(href, kids, source) {
    if (!/^https?:\/\//i.test(href)) return document.createTextNode(source);
    const a = h("a", null, kids);
    a.href = href;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    return a;
  }

  // Each pattern searches the whole text from the current place, and keeps its next match until that is passed;
  // a pattern with no match ahead is not searched again.
  function inline(text) {
    const out = [], next = SPANS.map(() => undefined);
    let pos = 0;
    for (;;) {
      let best = -1;
      SPANS.forEach((s, k) => {
        if (next[k] === undefined || (next[k] && next[k].index < pos)) {
          s.re.lastIndex = pos;
          next[k] = s.re.exec(text);
        }
        if (next[k] && (best < 0 || next[k].index < next[best].index)) best = k;
      });
      if (best < 0) break;
      const m = next[best];
      if (m.index > pos) out.push(text.slice(pos, m.index));
      out.push(SPANS[best].make(m));
      pos = m.index + m[0].length;
    }
    if (pos < text.length) out.push(text.slice(pos));
    return out;
  }

  // --- blocks ---
  const FENCE = /^ {0,3}(`{3,}|~{3,})\s*([^`\s]*)[^`]*$/;   // backticks after the fence make it inline code
  const HEADING = /^ {0,3}(#{1,6})\s+(.*?)(?:\s+#+)?\s*$/;
  const RULE = /^ {0,3}([-*_])(?:\s*\1){2,}\s*$/;
  const QUOTE = /^ {0,3}> ?/;
  const ITEM = /^( *)([-*+]|\d{1,9}[.)])(?: +|$)(.*)$/;
  const TABLE_RULE = /^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$/;
  const blank = line => !line.trim();
  const tableStart = (lines, i) => lines[i].includes("|") && i + 1 < lines.length && lines[i + 1].includes("|") &&
    TABLE_RULE.test(lines[i + 1]);
  // Lines that end a paragraph. A numbered item does so only when it starts at 1, so "2024. We shipped" stays text.
  const interrupts = line => { const m = ITEM.exec(line); return m && (!/\d/.test(m[2]) || parseInt(m[2], 10) === 1); };
  const startsBlock = (lines, i) => FENCE.test(lines[i]) || HEADING.test(lines[i]) || RULE.test(lines[i]) ||
    QUOTE.test(lines[i]) || interrupts(lines[i]) || tableStart(lines, i);

  function cells(line) {
    return line.trim().replace(/^\|/, "").replace(/(?<!\\)\|$/, "").split(/(?<!\\)\|/).map(c => c.trim().replace(/\\\|/g, "|"));
  }

  function table(lines, i) {
    const head = cells(lines[i]);
    const align = cells(lines[i + 1]).map(c => c.endsWith(":") ? (c.startsWith(":") ? "center" : "right") : "");
    const row = (tag, cs) => h("tr", null, head.map((_, k) => h(tag, align[k] ? "al-" + align[k] : null, inline(cs[k] || ""))));
    const body = [];
    i += 2;
    while (i < lines.length && !blank(lines[i]) && lines[i].includes("|")) body.push(row("td", cells(lines[i++])));
    return [h("div", "md-table", [h("table", null, [h("thead", null, [row("th", head)]), h("tbody", null, body)])]), i];
  }

  // A list: items at one indent, of one kind (ordered or not). An item takes the lines indented past its marker,
  // and lines that carry on its text; it ends at a blank line followed by anything less indented.
  function list(lines, i) {
    const first = ITEM.exec(lines[i]);
    const indent = first[1].length, ordered = /\d/.test(first[2]);
    const node = h(ordered ? "ol" : "ul");
    if (ordered && parseInt(first[2], 10) !== 1) node.start = parseInt(first[2], 10);
    const items = [];
    let item = null, loose = false;
    while (i < lines.length) {
      const line = lines[i], m = ITEM.exec(line);
      if (m && m[1].length === indent && /\d/.test(m[2]) === ordered) {
        item = {lines: [m[3]], pad: indent + m[2].length + 1};
        items.push(item);
        i++;
        continue;
      }
      if (blank(line)) {
        let j = i + 1;
        while (j < lines.length && blank(lines[j])) j++;
        const next = lines[j];
        const nm = next === undefined ? null : ITEM.exec(next);
        const lead = next === undefined ? 0 : next.length - next.trimStart().length;
        if (next === undefined || (lead <= indent && !(nm && nm[1].length === indent && /\d/.test(nm[2]) === ordered))) break;
        loose = true;
        item.lines.push("");
        i++;
        continue;
      }
      const lead = line.length - line.trimStart().length;
      if (lead > indent) item.lines.push(line.slice(Math.min(lead, item.pad)));
      else if (!blank(lines[i - 1]) && !startsBlock(lines, i)) item.lines.push(line.trim());   // its text carries on
      else break;
      i++;
    }
    for (const it of items) {
      const kids = blocks(it.lines);
      // A tight item holds its text directly, not in a paragraph.
      const flat = !loose && kids[0] && kids[0].tagName === "P" ? [...kids[0].childNodes, ...kids.slice(1)] : kids;
      node.append(h("li", null, flat));
    }
    return [node, i];
  }

  function blocks(lines) {
    const out = [];
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      let m;
      if (blank(line)) { i++; continue; }
      if ((m = FENCE.exec(line))) {
        const close = new RegExp("^ {0,3}" + m[1][0] + "{" + m[1].length + ",}\\s*$");
        const body = [];
        for (i++; i < lines.length && !close.test(lines[i]); i++) body.push(lines[i]);
        i++;
        const code = h("code", null, [body.join("\n")]);
        if (m[2]) code.dataset.lang = m[2];
        out.push(h("pre", "md-code", [code]));
      } else if ((m = HEADING.exec(line))) {
        out.push(h("h" + m[1].length, "md-h", inline(m[2])));
        i++;
      } else if (RULE.test(line)) {
        out.push(h("hr"));
        i++;
      } else if (QUOTE.test(line)) {
        const body = [];
        while (i < lines.length && !blank(lines[i]) && (QUOTE.test(lines[i]) || !startsBlock(lines, i)))
          body.push(lines[i++].replace(QUOTE, ""));
        out.push(h("blockquote", null, blocks(body)));
      } else if (tableStart(lines, i)) {
        [m, i] = table(lines, i);
        out.push(m);
      } else if (ITEM.test(line)) {
        [m, i] = list(lines, i);
        out.push(m);
      } else {
        const body = [line.trim()];
        for (i++; i < lines.length && !blank(lines[i]) && !startsBlock(lines, i); i++) body.push(lines[i].trim());
        out.push(h("p", null, inline(body.join("\n"))));
      }
    }
    return out;
  }

  return text => blocks(String(text).replace(/\r\n?/g, "\n").replace(/\t/g, "    ").split("\n"));
})();
