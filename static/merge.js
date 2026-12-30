/*
 * mergeText(base, mine, theirs): combine two edits of the same text.
 * Changes in different places are both kept. Where both changed the same text, mine wins.
 */
const mergeText = (() => {
  // The one stretch of `base` that differs in `text`, and what replaced it.
  function change(base, text) {
    const max = Math.min(base.length, text.length);
    let head = 0;
    while (head < max && base[head] === text[head]) head++;
    let tail = 0;
    while (tail < max - head && base[base.length - 1 - tail] === text[text.length - 1 - tail]) tail++;
    return { from: head, to: base.length - tail, text: text.slice(head, text.length - tail) };
  }

  // Works when each side changed one stretch and they do not overlap; otherwise null.
  function mergeStretch(base, mine, theirs) {
    const m = change(base, mine);
    const t = change(base, theirs);
    if (m.from === t.from && m.to === t.to) {
      if (m.text.startsWith(t.text)) return mine;
      if (t.text.startsWith(m.text)) return theirs;
      if (m.from < m.to) return null;
      return base.slice(0, m.from) + t.text + m.text + base.slice(m.to); // both typed at one spot
    }
    const [a, b] = m.to <= t.from ? [m, t] : [t, m];
    if (a.to > b.from) return null;
    return base.slice(0, a.from) + a.text + base.slice(a.to, b.from) + b.text + base.slice(b.to);
  }

  // For long texts: match only lines that occur once on each side, in the longest shared order.
  function matchUnique(a, b, map, head, endA, endB) {
    const places = (lines, end) => {
      const at = new Map();
      for (let i = head; i < end; i++) at.set(lines[i], at.has(lines[i]) ? -1 : i);
      return at;
    };
    const inA = places(a, endA);
    const inB = places(b, endB);
    const piles = []; // piles[k]: the best end of an increasing run of length k + 1
    for (const [line, i] of inA) {
      const j = inB.get(line) ?? -1;
      if (i < 0 || j < 0) continue;
      let low = 0;
      let high = piles.length;
      while (low < high) {
        const mid = (low + high) >> 1;
        if (piles[mid].j < j) low = mid + 1;
        else high = mid;
      }
      piles[low] = { i, j, before: piles[low - 1] };
    }
    for (let p = piles[piles.length - 1]; p; p = p.before) map[p.i] = p.j;
    return map;
  }

  // For every line of `a`, the index of the matching line in `b`, or -1.
  function matchLines(a, b) {
    const map = new Array(a.length).fill(-1);
    let head = 0;
    while (head < a.length && head < b.length && a[head] === b[head]) map[head] = head++;
    let endA = a.length;
    let endB = b.length;
    while (endA > head && endB > head && a[endA - 1] === b[endB - 1]) map[--endA] = --endB;
    const n = endA - head;
    const m = endB - head;
    if (!n || !m) return map;
    if (n * m > 4e6) return matchUnique(a, b, map, head, endA, endB);
    const width = m + 1;
    const best = new Uint32Array((n + 1) * width); // longest common subsequence
    for (let i = n - 1; i >= 0; i--) {
      for (let j = m - 1; j >= 0; j--) {
        best[i * width + j] = a[head + i] === b[head + j]
          ? best[(i + 1) * width + j + 1] + 1
          : Math.max(best[(i + 1) * width + j], best[i * width + j + 1]);
      }
    }
    for (let i = 0, j = 0; i < n && j < m; ) {
      if (a[head + i] === b[head + j]) map[head + i++] = head + j++;
      else if (best[(i + 1) * width + j] >= best[i * width + j + 1]) i++;
      else j++;
    }
    return map;
  }

  function mergeLines(base, mine, theirs) {
    const [b, m, t] = [base, mine, theirs].map((s) => s.split("\n"));
    const inMine = matchLines(b, m);
    const inTheirs = matchLines(b, t);
    const same = (x, y) => x.length === y.length && x.every((line, i) => line === y[i]);
    const out = [];
    const add = (lines) => lines.forEach((line) => out.push(line));
    let i = 0, j = 0, k = 0;
    for (;;) {
      let next = i; // the next line all three still share
      while (next < b.length && (inMine[next] < 0 || inTheirs[next] < 0)) next++;
      const last = next === b.length;
      const B = b.slice(i, next);
      const M = m.slice(j, last ? m.length : inMine[next]);
      const T = t.slice(k, last ? t.length : inTheirs[next]);
      if (same(M, T) || same(B, T)) add(M);
      else if (same(B, M)) add(T);
      else if (!T.length) add(M);
      else if (!M.length) add(T);
      else if (!B.length) add(T), add(M);
      else {
        const joined = mergeStretch(B.join("\n"), M.join("\n"), T.join("\n"));
        add(joined === null ? M : joined.split("\n"));
      }
      if (last) return out.join("\n");
      out.push(b[next]);
      i = next + 1;
      j = inMine[next] + 1;
      k = inTheirs[next] + 1;
    }
  }

  return (base, mine, theirs) => {
    if (mine === theirs || theirs === base) return mine;
    if (mine === base) return theirs;
    return mergeStretch(base, mine, theirs) ?? mergeLines(base, mine, theirs);
  };
})();

if (typeof module !== "undefined") module.exports = mergeText;
