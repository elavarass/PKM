/* ==========================================================================
   Synapse PKM — Safe Markdown Renderer & Outline Extractor
   Supports: headings, bold/italic/strike/highlight, inline code, fenced code
   blocks with copy button, tables, callouts, blockquotes, nested lists,
   interactive task checkboxes (- [ ] / - [x]), [[wikilinks]], and #tags.
   ========================================================================== */

window.PKMMarkdown = (function () {
  "use strict";

  function escapeHtml(str) {
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function safeUrl(url) {
    const trimmed = String(url || "").trim();
    if (/^(https?:|mailto:|tel:|#|\/)/i.test(trimmed)) {
      return escapeHtml(trimmed);
    }
    return "#";
  }

  function renderInline(raw, noteTitleSet) {
    // Extract code spans first so contents are never formatted
    const codes = [];
    let text = String(raw || "").replace(/`([^`\r\n]+)`/g, (_, code) => {
      codes.push(`<code>${escapeHtml(code)}</code>`);
      return `\u0000C${codes.length - 1}\u0000`;
    });

    text = escapeHtml(text);

    // Wikilinks: [[Target#Heading|Alias]] or [[Target]]
    text = text.replace(/\[\[([^\]\|\r\n#]+)(?:#([^\]\|\r\n]+))?(?:\|([^\]\r\n]+))?\]\]/g, (_, target, heading, alias) => {
      const cleanTarget = target.trim();
      const label = (alias || (heading ? `${cleanTarget} › ${heading.trim()}` : cleanTarget)).trim();
      const exists = noteTitleSet ? noteTitleSet.has(cleanTarget.toLowerCase()) : true;
      const cls = exists ? "wikilink" : "wikilink missing";
      return `<a class="${cls}" data-wikilink="${escapeHtml(cleanTarget)}" title="${exists ? "Open note" : "Create missing note"}">${escapeHtml(label)}</a>`;
    });

    // Images ![alt](url)
    text = text.replace(/!\[([^\]]*)\]\(([^)\s]+)\)/g, (_, alt, url) => {
      return `<img src="${safeUrl(url)}" alt="${escapeHtml(alt)}" loading="lazy" />`;
    });

    // Links [text](url)
    text = text.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, label, url) => {
      const href = safeUrl(url);
      const ext = /^https?:/i.test(url) ? ' target="_blank" rel="noopener noreferrer"' : "";
      return `<a href="${href}"${ext}>${label}</a>`;
    });

    // Bold, italic, strikethrough, highlight
    text = text.replace(/\*\*\*([^\*]+)\*\*\*/g, "<strong><em>$1</em></strong>");
    text = text.replace(/\*\*([^\*]+)\*\*/g, "<strong>$1</strong>");
    text = text.replace(/__([^_]+)__/g, "<strong>$1</strong>");
    text = text.replace(/(?<!\w)\*([^\*\r\n]+)\*(?!\w)/g, "<em>$1</em>");
    text = text.replace(/(?<!\w)_([^_\r\n]+)_(?!\w)/g, "<em>$1</em>");
    text = text.replace(/~~([^~]+)~~/g, "<del>$1</del>");
    text = text.replace(/==([^=\r\n]+)==/g, "<mark>$1</mark>");

    // Inline #tags (avoid HTML entities like &#39; or URLs already in attributes)
    text = text.replace(/(^|[\s(])#([A-Za-z][A-Za-z0-9_/-]{0,48})(?=$|[\s.,;:!?)])/g, (_, pre, tag) => {
      const clean = tag.replace(/\/+$/, "");
      return `${pre}<a class="inline-tag" data-tag="${escapeHtml(clean.toLowerCase())}">#${escapeHtml(clean)}</a>`;
    });

    // Restore inline code
    text = text.replace(/\u0000C(\d+)\u0000/g, (_, idx) => codes[Number(idx)] || "");
    return text;
  }

  function extractOutline(markdown) {
    const headings = [];
    const lines = String(markdown || "").split(/\r?\n/);
    let inCode = false;
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      if (line.trim().startsWith("```")) {
        inCode = !inCode;
        continue;
      }
      if (inCode) continue;
      const m = line.match(/^(#{1,6})\s+(.+?)\s*$/);
      if (m) {
        headings.push({
          level: m[1].length,
          text: m[2].replace(/\[\[([^\]|]+)\|([^\]]+)\]\]/g, "$2").replace(/\[\[([^\]]+)\]\]/g, "$1"),
          line: i,
          id: `h-${i}-${m[2].toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "")}`,
        });
      }
    }
    return headings;
  }

  function stats(markdown) {
    const text = String(markdown || "");
    const chars = text.length;
    const cleaned = text.replace(/```[\s\S]*?```/g, " ").replace(/[#*_`>\[\]()|~\-]+/g, " ");
    const words = cleaned.trim() ? cleaned.trim().split(/\s+/).length : 0;
    const minutes = Math.max(1, Math.round(words / 220));
    return { words, chars, minutes: words === 0 ? 0 : minutes };
  }

  function render(markdown, options = {}) {
    const lines = String(markdown || "").split(/\r?\n/);
    const knownTitles = options.knownTitles || null;
    const noteTitleSet = knownTitles instanceof Set
      ? knownTitles
      : Array.isArray(knownTitles)
        ? new Set(knownTitles.map((t) => String(t).toLowerCase()))
        : null;

    const out = [];
    let i = 0;

    while (i < lines.length) {
      const line = lines[i];
      const trimmed = line.trim();

      // Blank line
      if (!trimmed) {
        i++;
        continue;
      }

      // Fenced code block
      if (trimmed.startsWith("```")) {
        const lang = trimmed.slice(3).trim() || "text";
        const codeLines = [];
        i++;
        while (i < lines.length && !lines[i].trim().startsWith("```")) {
          codeLines.push(lines[i]);
          i++;
        }
        i++; // skip closing ```
        const codeEsc = escapeHtml(codeLines.join("\n"));
        out.push(
          `<div class="code-block-wrap">` +
            `<div class="code-block-header"><span>${escapeHtml(lang)}</span><button type="button" class="code-copy-btn" data-copy-code="1">Copy</button></div>` +
            `<pre><code>${codeEsc}</code></pre>` +
          `</div>`
        );
        continue;
      }

      // Heading
      const hm = line.match(/^(#{1,6})\s+(.+?)\s*$/);
      if (hm) {
        const lvl = hm[1].length;
        const id = `h-${i}-${hm[2].toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "")}`;
        out.push(`<h${lvl} id="${escapeHtml(id)}">${renderInline(hm[2], noteTitleSet)}</h${lvl}>`);
        i++;
        continue;
      }

      // Horizontal rule
      if (/^(\*{3,}|-{3,}|_{3,})$/.test(trimmed)) {
        out.push("<hr />");
        i++;
        continue;
      }

      // Blockquote / Obsidian Callout
      if (trimmed.startsWith(">")) {
        const bqLines = [];
        while (i < lines.length && lines[i].trim().startsWith(">")) {
          bqLines.push(lines[i].trim().replace(/^>\s?/, ""));
          i++;
        }
        const calloutMatch = bqLines[0].match(/^\[!(NOTE|TIP|WARNING|IMPORTANT|CAUTION|INFO)\]\s*(.*)$/i);
        if (calloutMatch) {
          const kind = calloutMatch[1].toLowerCase();
          const title = calloutMatch[2].trim() || kind.charAt(0).toUpperCase() + kind.slice(1);
          const bodyHtml = bqLines.slice(1).filter(Boolean).map((l) => `<p>${renderInline(l, noteTitleSet)}</p>`).join("");
          out.push(`<div class="callout ${kind}"><div class="callout-title">${escapeHtml(title)}</div>${bodyHtml}</div>`);
        } else {
          const bodyHtml = bqLines.filter(Boolean).map((l) => `<p>${renderInline(l, noteTitleSet)}</p>`).join("");
          out.push(`<blockquote>${bodyHtml}</blockquote>`);
        }
        continue;
      }

      // GFM Table
      if (trimmed.includes("|") && i + 1 < lines.length && /^\s*\|?\s*[:\-]+\s*(\|\s*[:\-]+\s*)+\|?\s*$/.test(lines[i + 1])) {
        const parseRow = (r) => r.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
        const headers = parseRow(line);
        i += 2; // skip header + delimiter
        const rows = [];
        while (i < lines.length && lines[i].trim().includes("|") && lines[i].trim() !== "") {
          rows.push(parseRow(lines[i]));
          i++;
        }
        let tbl = "<table><thead><tr>" + headers.map((h) => `<th>${renderInline(h, noteTitleSet)}</th>`).join("") + "</tr></thead><tbody>";
        for (const r of rows) {
          tbl += "<tr>" + headers.map((_, ci) => `<td>${renderInline(r[ci] || "", noteTitleSet)}</td>`).join("") + "</tr>";
        }
        tbl += "</tbody></table>";
        out.push(tbl);
        continue;
      }

      // Unordered / task list
      if (/^\s*[-*+]\s+/.test(line)) {
        const items = [];
        let isTaskList = false;
        while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
          const curLine = lines[i];
          const taskM = curLine.match(/^\s*[-*+]\s+\[([ xX])\]\s+(.+)$/);
          if (taskM) {
            isTaskList = true;
            const checked = taskM[1].toLowerCase() === "x";
            items.push(
              `<li class="md-task-item${checked ? " done" : ""}">` +
                `<input type="checkbox" data-line-index="${i}" ${checked ? "checked" : ""} />` +
                `<span>${renderInline(taskM[2], noteTitleSet)}</span>` +
              `</li>`
            );
          } else {
            const text = curLine.replace(/^\s*[-*+]\s+/, "");
            items.push(`<li>${renderInline(text, noteTitleSet)}</li>`);
          }
          i++;
        }
        out.push(`<ul${isTaskList ? ' class="md-task-list"' : ""}>${items.join("")}</ul>`);
        continue;
      }

      // Ordered list
      if (/^\s*\d+\.\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
          const text = lines[i].replace(/^\s*\d+\.\s+/, "");
          items.push(`<li>${renderInline(text, noteTitleSet)}</li>`);
          i++;
        }
        out.push(`<ol>${items.join("")}</ol>`);
        continue;
      }

      // Paragraph (accumulate consecutive plain lines)
      const para = [];
      while (
        i < lines.length &&
        lines[i].trim() !== "" &&
        !lines[i].trim().startsWith("```") &&
        !lines[i].match(/^#{1,6}\s+/) &&
        !lines[i].trim().startsWith(">") &&
        !/^\s*[-*+]\s+/.test(lines[i]) &&
        !/^\s*\d+\.\s+/.test(lines[i]) &&
        !/^(\*{3,}|-{3,}|_{3,})$/.test(lines[i].trim())
      ) {
        para.push(lines[i]);
        i++;
      }
      if (para.length) {
        out.push(`<p>${para.map((p) => renderInline(p, noteTitleSet)).join("<br />")}</p>`);
      } else {
        i++;
      }
    }

    return out.join("\n");
  }

  return { render, renderInline, extractOutline, stats, escapeHtml };
})();
