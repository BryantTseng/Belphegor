---
name: kb-diagram
description: >-
  Always consider a diagram when it clarifies architecture, flow, sequence, or
  a data model; pick the smallest useful type and emit one self-contained
  inline SVG block with short labels.
---

# KB Diagram

A diagram is a communication tool, not decoration. Reach for one whenever a
reader would otherwise have to hold several relationships in their head.

## When to use one

Consider a diagram for:

- Architecture or module boundaries.
- Request, event, or data flow across components.
- Sequence of interactions between services or actors.
- State machines and lifecycle transitions.
- Data models, schemas, and relationships.
- Any explanation where "A calls B, B writes C" is the core point.

Skip the diagram when the content is a short list, a single function, or a
linear set of steps that prose already handles cleanly. A diagram that adds
no information is noise.

## Choose the smallest useful type

Pick the least complex layout that answers the question. Every type below is
plain SVG drawn by hand.

| Need | SVG layout |
| --- | --- |
| Components and connections | boxes in a row or column, arrows between them |
| Ordered interactions over time | vertical lifelines, horizontal labelled arrows |
| States and transitions | rounded boxes, one arrow per transition |
| Tables and relations | table cards with a header row and a key column |
| A few boxes and arrows | the same, using only the nodes you need |

Prefer fewer nodes; if a diagram needs a legend and a paragraph to explain it,
split it or drop it.

## Output format

Emit exactly one fenced `svg` block. The body must be a complete `<svg>`
element with an `xmlns`, a `viewBox`, and explicit `width`/`height`.

- Short labels; `text-anchor="middle"` for centred text.
- Inherit `font-family="sans-serif"` from `<svg>`; no external fonts or CSS.
- Inline `fill` and `stroke` only: dark fills, light text, mid-grey arrows.
- Escape `&` and `<` inside text. Keep the markup well-formed XML.
- No scripts, no event handlers, no images, no external assets.

The `svg` fence is the only accepted form. Do not emit any other fenced
diagram language: the older DSL fences are legacy and the bridge no longer
asks for them. If a diagram cannot be expressed this way, use prose.

## Templates

Copy the closest template and edit the labels. Stay near the palette shown:
`#1f2937` boxes, `#58a6ff`/`#7ee787`/`#d2a8ff` borders, `#8b949e` arrows,
`#e6edf3` text.

### Components and flow

```svg
<svg xmlns="http://www.w3.org/2000/svg" width="520" height="170" viewBox="0 0 520 170" font-family="sans-serif" font-size="13">
  <rect x="16" y="55" width="130" height="60" rx="8" fill="#1f2937" stroke="#58a6ff"/>
  <text x="81" y="90" text-anchor="middle" fill="#e6edf3">client</text>
  <rect x="198" y="55" width="130" height="60" rx="8" fill="#1f2937" stroke="#7ee787"/>
  <text x="263" y="90" text-anchor="middle" fill="#e6edf3">api</text>
  <rect x="380" y="55" width="124" height="60" rx="8" fill="#1f2937" stroke="#d2a8ff"/>
  <text x="442" y="90" text-anchor="middle" fill="#e6edf3">store</text>
  <line x1="146" y1="85" x2="194" y2="85" stroke="#8b949e" stroke-width="2"/>
  <polygon points="198,85 188,80 188,90" fill="#8b949e"/>
  <text x="170" y="75" text-anchor="middle" fill="#8b949e">query</text>
  <line x1="328" y1="85" x2="376" y2="85" stroke="#8b949e" stroke-width="2"/>
  <polygon points="380,85 370,80 370,90" fill="#8b949e"/>
  <text x="354" y="75" text-anchor="middle" fill="#8b949e">write</text>
</svg>
```

### Sequence

```svg
<svg xmlns="http://www.w3.org/2000/svg" width="520" height="240" viewBox="0 0 520 240" font-family="sans-serif" font-size="13">
  <rect x="36" y="16" width="100" height="34" rx="6" fill="#1f2937" stroke="#58a6ff"/>
  <text x="86" y="38" text-anchor="middle" fill="#e6edf3">client</text>
  <rect x="210" y="16" width="100" height="34" rx="6" fill="#1f2937" stroke="#7ee787"/>
  <text x="260" y="38" text-anchor="middle" fill="#e6edf3">api</text>
  <rect x="384" y="16" width="100" height="34" rx="6" fill="#1f2937" stroke="#d2a8ff"/>
  <text x="434" y="38" text-anchor="middle" fill="#e6edf3">store</text>
  <line x1="86" y1="50" x2="86" y2="224" stroke="#30363d" stroke-dasharray="4 4"/>
  <line x1="260" y1="50" x2="260" y2="224" stroke="#30363d" stroke-dasharray="4 4"/>
  <line x1="434" y1="50" x2="434" y2="224" stroke="#30363d" stroke-dasharray="4 4"/>
  <line x1="86" y1="80" x2="256" y2="80" stroke="#8b949e" stroke-width="2"/>
  <polygon points="260,80 250,75 250,85" fill="#8b949e"/>
  <text x="170" y="72" text-anchor="middle" fill="#8b949e">request</text>
  <line x1="260" y1="120" x2="430" y2="120" stroke="#8b949e" stroke-width="2"/>
  <polygon points="434,120 424,115 424,125" fill="#8b949e"/>
  <text x="347" y="112" text-anchor="middle" fill="#8b949e">read</text>
  <line x1="434" y1="160" x2="264" y2="160" stroke="#8b949e" stroke-width="2" stroke-dasharray="5 4"/>
  <polygon points="260,160 270,155 270,165" fill="#8b949e"/>
  <text x="347" y="152" text-anchor="middle" fill="#8b949e">rows</text>
  <line x1="260" y1="200" x2="90" y2="200" stroke="#8b949e" stroke-width="2" stroke-dasharray="5 4"/>
  <polygon points="86,200 96,195 96,205" fill="#8b949e"/>
  <text x="170" y="192" text-anchor="middle" fill="#8b949e">response</text>
</svg>
```

### State machine

```svg
<svg xmlns="http://www.w3.org/2000/svg" width="520" height="230" viewBox="0 0 520 230" font-family="sans-serif" font-size="13">
  <circle cx="28" cy="98" r="9" fill="#1f2937" stroke="#8b949e"/>
  <rect x="62" y="70" width="104" height="56" rx="10" fill="#1f2937" stroke="#58a6ff"/>
  <text x="114" y="102" text-anchor="middle" fill="#e6edf3">queued</text>
  <line x1="37" y1="98" x2="58" y2="98" stroke="#8b949e" stroke-width="2"/>
  <polygon points="62,98 52,93 52,103" fill="#8b949e"/>
  <rect x="208" y="70" width="104" height="56" rx="10" fill="#1f2937" stroke="#7ee787"/>
  <text x="260" y="102" text-anchor="middle" fill="#e6edf3">running</text>
  <line x1="166" y1="98" x2="204" y2="98" stroke="#8b949e" stroke-width="2"/>
  <polygon points="208,98 198,93 198,103" fill="#8b949e"/>
  <text x="187" y="90" text-anchor="middle" fill="#8b949e">start</text>
  <rect x="380" y="70" width="110" height="56" rx="10" fill="#1f2937" stroke="#d2a8ff"/>
  <text x="435" y="102" text-anchor="middle" fill="#e6edf3">done</text>
  <line x1="312" y1="98" x2="376" y2="98" stroke="#8b949e" stroke-width="2"/>
  <polygon points="380,98 370,93 370,103" fill="#8b949e"/>
  <text x="345" y="90" text-anchor="middle" fill="#8b949e">finish</text>
  <rect x="208" y="160" width="104" height="52" rx="10" fill="#1f2937" stroke="#f85149"/>
  <text x="260" y="190" text-anchor="middle" fill="#e6edf3">failed</text>
  <line x1="246" y1="126" x2="246" y2="156" stroke="#8b949e" stroke-width="2"/>
  <polygon points="246,160 241,150 251,150" fill="#8b949e"/>
  <text x="236" y="146" text-anchor="end" fill="#8b949e">error</text>
  <line x1="276" y1="158" x2="276" y2="128" stroke="#8b949e" stroke-width="2" stroke-dasharray="5 4"/>
  <polygon points="276,126 271,136 281,136" fill="#8b949e"/>
  <text x="286" y="146" fill="#8b949e">retry</text>
</svg>
```

### ER / data model

```svg
<svg xmlns="http://www.w3.org/2000/svg" width="520" height="210" viewBox="0 0 520 210" font-family="sans-serif" font-size="13">
  <rect x="24" y="34" width="200" height="140" rx="8" fill="#111820" stroke="#58a6ff"/>
  <rect x="24" y="34" width="200" height="30" rx="8" fill="#1f2937" stroke="#58a6ff"/>
  <text x="124" y="54" text-anchor="middle" fill="#e6edf3">tasks</text>
  <line x1="24" y1="64" x2="224" y2="64" stroke="#58a6ff"/>
  <text x="36" y="86" fill="#e6edf3">id  PK</text>
  <text x="36" y="108" fill="#e6edf3">board_id  FK</text>
  <text x="36" y="130" fill="#e6edf3">state</text>
  <text x="36" y="152" fill="#e6edf3">title</text>
  <rect x="300" y="34" width="196" height="110" rx="8" fill="#111820" stroke="#d2a8ff"/>
  <rect x="300" y="34" width="196" height="30" rx="8" fill="#1f2937" stroke="#d2a8ff"/>
  <text x="398" y="54" text-anchor="middle" fill="#e6edf3">boards</text>
  <line x1="300" y1="64" x2="496" y2="64" stroke="#d2a8ff"/>
  <text x="312" y="86" fill="#e6edf3">id  PK</text>
  <text x="312" y="108" fill="#e6edf3">name</text>
  <text x="312" y="130" fill="#e6edf3">created_at</text>
  <line x1="224" y1="120" x2="300" y2="120" stroke="#8b949e" stroke-width="2"/>
  <text x="263" y="111" text-anchor="middle" fill="#8b949e">1 : N</text>
  <line x1="294" y1="120" x2="300" y2="112" stroke="#8b949e" stroke-width="2"/>
  <line x1="294" y1="120" x2="300" y2="128" stroke="#8b949e" stroke-width="2"/>
</svg>
```

## Keep labels short

- One to three words per node; consistent naming with the code.
- Verbs on edges only when the direction is not obvious.
- No paragraphs inside boxes — explain in the prose around it.
- Keep each diagram under about 25 elements; add a node only when it carries
  information.

Before shipping, confirm the diagram answers the question, renders in the
target viewer, and prose states the one takeaway to keep.
