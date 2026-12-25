"use strict";
/* The one display-formatting layer of the web UI (zero-bundler, strict CSP).
   Its output is UI text only: it is never written into an input, never sent to the API and never applied to a sealed file.

   Precision tiers:
     formatMetric  scientific / metabolic / hardware numbers: 4 decimals; scientific notation below 1e-3 and from 1e5.
                   {compact: true} is the same precision with trailing zeros trimmed (chips, prose, log summaries).
     formatError   residuals and parity deltas: an exact zero is "0" and tiny values are never rounded away.
     formatExact   values the user supplied or has to approve: up to 12 significant digits, float noise removed.
     formatTick    chart axis labels: only as many decimals as the tick spacing needs.
     formatUsd     spend: 4 decimals; caps: 2 decimals (4 when 2 would change the value).
     formatPercent 1 decimal.   formatDuration / formatClock: 5 ms, 1.42 s, 02:15. */
(function (root) {
  const DASH = "\u2014";
  const DECIMALS = 4;
  const SCI_BELOW = 1e-3;
  const SCI_FROM = 1e5;
  const NOISE = 1e-12; // solver / IEEE-754 residue around zero
  const NUMERIC_RE = /^[-+]?(\d+(\.\d*)?|\.\d+)(e[-+]?\d+)?$/i;

  function toNumber(v) {
    if (typeof v === "number") return v;
    if (typeof v === "string" && NUMERIC_RE.test(v.trim())) return Number(v);
    return NaN;
  }

  // The text of a value that has no finite number, else null.
  function special(x) {
    if (Number.isNaN(x)) return DASH;
    if (x === Infinity) return "\u221E";
    if (x === -Infinity) return "-\u221E";
    return null;
  }

  const trimZeros = (s) => (s.includes(".") ? s.replace(/0+$/, "").replace(/\.$/, "") : s);
  const unsignZero = (s) => (Number(s) === 0 ? s.replace(/^-/, "") : s);

  function scientific(x, compact) {
    const s = x.toExponential(2);
    return compact ? s.replace(/\.?0+e/, "e") : s;
  }

  function formatMetric(value, opts = {}) {
    let x = toNumber(value);
    const bad = special(x);
    if (bad !== null) return bad;
    const noise = opts.noise === undefined ? NOISE : opts.noise;
    if (x === 0 || Math.abs(x) < noise) x = 0; // also normalises -0
    const a = Math.abs(x);
    if (x !== 0 && (a < SCI_BELOW || Number(a.toFixed(DECIMALS)) >= SCI_FROM)) return scientific(x, opts.compact);
    const s = x.toFixed(DECIMALS);
    return opts.compact ? trimZeros(s) : s;
  }

  function formatError(value) {
    return toNumber(value) === 0 ? "0" : formatMetric(value, { noise: 0 });
  }

  function formatExact(value) {
    const x = toNumber(value);
    const bad = special(x);
    if (bad !== null) return bad;
    return x === 0 ? "0" : String(Number(x.toPrecision(12)));
  }

  function formatTick(value, step) {
    let x = toNumber(value);
    const bad = special(x);
    if (bad !== null) return bad;
    const s = Math.abs(toNumber(step));
    if (Math.abs(x) < (s > 0 ? Math.min(NOISE, s / 1e6) : NOISE)) x = 0;
    if (x === 0) return "0";
    const a = Math.abs(x);
    if (a >= SCI_FROM || a < SCI_BELOW) return scientific(x, true);
    const d = s > 0 && Number.isFinite(s) ? Math.min(6, Math.max(0, Math.ceil(-Math.log10(s)) + 1)) : DECIMALS;
    return unsignZero(trimZeros(x.toFixed(d)));
  }

  // opts.kind: "spend" (default, metered amounts) or "cap" (budgets and ceilings)
  function formatUsd(value, opts = {}) {
    let x = toNumber(value);
    const bad = special(x);
    if (bad !== null) return bad;
    if (x === 0 || Math.abs(x) < NOISE) x = 0;
    const sign = x < 0 ? "-" : "";
    const a = Math.abs(x);
    if (a !== 0 && a < 0.00005) return `${sign}<$0.0001`; // never show real spend as zero
    const cents = opts.kind === "cap" && Math.abs(a - Math.round(a * 100) / 100) < 1e-9;
    return `${sign}$${a.toFixed(cents ? 2 : 4)}`;
  }

  // value is a fraction: 0.945 -> "94.5%"
  function formatPercent(value) {
    const x = toNumber(value);
    const bad = special(x);
    if (bad !== null) return bad;
    return `${unsignZero((x * 100).toFixed(1))}%`;
  }

  function formatClock(seconds) {
    const x = toNumber(seconds);
    if (!Number.isFinite(x)) return DASH;
    const t = Math.max(0, Math.floor(x));
    const two = (n) => String(n).padStart(2, "0");
    const h = Math.floor(t / 3600);
    return `${h ? `${h}:` : ""}${two(Math.floor((t % 3600) / 60))}:${two(t % 60)}`;
  }

  // value in seconds
  function formatDuration(seconds) {
    const x = toNumber(seconds);
    if (!Number.isFinite(x) || x < 0) return DASH;
    if (x < 0.9995) return `${Math.round(x * 1000)} ms`;
    return x < 60 ? `${x.toFixed(2)} s` : formatClock(x);
  }

  // Pretty JSON for raw response views: the same structure, numbers at the shared metric precision (still valid JSON).
  function jsonNumber(v) {
    if (Number.isInteger(v) || !Number.isFinite(v)) return v;
    if (Math.abs(v) < NOISE) return 0;
    return Number(Math.abs(v) < SCI_BELOW ? v.toExponential(2) : v.toFixed(DECIMALS));
  }

  function formatJson(obj, indent = 2) {
    return JSON.stringify(obj, (_k, v) => (typeof v === "number" ? jsonNumber(v) : v), indent);
  }

  // Display-only tidy-up of server-written log lines: uniform USD amounts and scientific notation, no float noise, no "-0.00". Hashes and ids never match.
  function formatText(text) {
    return String(text ?? "")
      .replace(/\$(\d+(?:\.\d+)?(?:e[-+]?\d+)?)(?![\w$])/gi, (_m, n, offset, all) => {
        const cap = /\b(cap|ceiling|budget|of)\s*$/i.test(all.slice(0, offset));
        return formatUsd(Number(n), { kind: cap ? "cap" : "spend" });
      })
      .replace(/(?<![\w.$])-?\d+\.\d{10,}(?:e[-+]?\d+)?(?!\w|\.\d)/gi, (m) => formatMetric(Number(m), { compact: true }))
      .replace(/(?<![\w.$-])-?\d+(?:\.\d+)?e[-+]\d+(?![\w-]|\.\d)/gi, (m) => (Number(m) === 0 ? "0" : Number(m).toExponential(2)))
      .replace(/(?<![\w.-])-(0(?:\.0+)?)(?!\w|\.\d)/g, "$1");
  }

  const api = { formatMetric, formatError, formatExact, formatTick, formatUsd, formatPercent, formatClock, formatDuration, formatJson, formatText };
  root.BiofaxFormat = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
